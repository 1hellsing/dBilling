"""Формати GELF 1.1 і Syslog RFC 5424.

Додаткові поля беруться з ``record.ctx`` (див. logging_setup) і передаються окремими
полями: у GELF — як ``_ключ``, у Syslog — як structured data ``[dbilling@32473 ...]``.
"""

import json
import logging
import os
import re
import zlib
from datetime import UTC, datetime
from typing import Any

# logging.levelno → syslog severity
_SEVERITY = {
    logging.CRITICAL: 2,
    logging.ERROR: 3,
    logging.WARNING: 4,
    logging.INFO: 6,
    logging.DEBUG: 7,
}
FACILITIES = {
    "user": 1, "daemon": 3, "auth": 4,
    "local0": 16, "local1": 17, "local2": 18, "local3": 19,
    "local4": 20, "local5": 21, "local6": 22, "local7": 23,
}  # fmt: skip

AUDIT_LOGGER = "dbilling.audit"
APP_NAME = "dbilling"
# SD-ID з приватним номером із документації RFC 5424 (32473) — внутрішнє використання.
SD_ID = "dbilling@32473"

GELF_CHUNK_SIZE = 8000
GELF_MAX_CHUNKS = 128
_GELF_MAGIC = b"\x1e\x0f"
_GELF_FIELD_RE = re.compile(r"[^\w.\-]")
_GELF_RESERVED = {"_id", "_version", "_host", "_short_message", "_full_message", "_timestamp",
                  "_level"}  # fmt: skip


def severity(levelno: int) -> int:
    for level in sorted(_SEVERITY, reverse=True):
        if levelno >= level:
            return _SEVERITY[level]
    return 7


def record_fields(record: logging.LogRecord, process: str) -> dict[str, Any]:
    fields: dict[str, Any] = {"logger": record.name, "process": process}
    if record.name == AUDIT_LOGGER:
        fields["kind"] = "audit"
    ctx = getattr(record, "ctx", None)
    if isinstance(ctx, dict):
        for key, value in ctx.items():
            if value is None:
                continue
            fields[str(key)] = value
    return fields


def _scalar(value: Any) -> str | int | float | bool:
    if isinstance(value, str | int | float | bool):
        return value
    return json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)


def _short_message(record: logging.LogRecord, fields: dict[str, Any]) -> str:
    msg = record.getMessage()
    if record.name == AUDIT_LOGGER:
        parts = [msg, str(fields.get("actor", ""))]
        if fields.get("object_label"):
            parts.append(str(fields["object_label"]))
        if fields.get("result") == "error":
            parts.append("ПОМИЛКА")
        return " ".join(p for p in parts if p)
    return msg


def _exception_text(record: logging.LogRecord) -> str | None:
    if record.exc_info:
        return logging.Formatter().formatException(record.exc_info)
    return record.exc_text or None


# --- GELF ---


def gelf_message(record: logging.LogRecord, source: str, process: str) -> bytes:
    fields = record_fields(record, process)
    payload: dict[str, Any] = {
        "version": "1.1",
        "host": source,
        "short_message": _short_message(record, fields)[:1000] or "(порожньо)",
        "timestamp": round(record.created, 3),
        "level": severity(record.levelno),
    }
    exc = _exception_text(record)
    if exc:
        payload["full_message"] = f"{record.getMessage()}\n{exc}"
    for key, value in fields.items():
        name = "_" + _GELF_FIELD_RE.sub("_", key)
        if name in _GELF_RESERVED:
            name = "_ctx" + name
        payload[name] = _scalar(value)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()


def gelf_udp_frames(message: bytes) -> list[bytes]:
    """Стиснення zlib і, якщо треба, розбиття на чанки GELF."""
    data = zlib.compress(message)
    if len(data) <= GELF_CHUNK_SIZE:
        return [data]
    chunks = [data[i : i + GELF_CHUNK_SIZE] for i in range(0, len(data), GELF_CHUNK_SIZE)]
    if len(chunks) > GELF_MAX_CHUNKS:
        raise ValueError("повідомлення GELF завелике навіть для чанків")
    msg_id = os.urandom(8)
    total = len(chunks)
    return [_GELF_MAGIC + msg_id + bytes([seq, total]) + chunk for seq, chunk in enumerate(chunks)]


def gelf_tcp_frames(message: bytes) -> list[bytes]:
    # TCP-input Graylog: повідомлення без стиснення, розділювач — нульовий байт.
    return [message + b"\x00"]


# --- Syslog RFC 5424 ---


def _sd_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("]", "\\]")


def _sd_name(key: str) -> str:
    cleaned = "".join(c for c in key if 33 <= ord(c) <= 126 and c not in '= ]"')
    return cleaned[:32] or "field"


def _one_line(text: str) -> str:
    return text.replace("\r", "").replace("\n", " | ")


def syslog_message(record: logging.LogRecord, *, source: str, facility: str, process: str) -> bytes:
    fields = record_fields(record, process)
    pri = FACILITIES.get(facility, 16) * 8 + severity(record.levelno)
    ts = datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds")
    ts = ts.replace("+00:00", "Z")
    msgid = "audit" if record.name == AUDIT_LOGGER else "app"
    params = " ".join(
        f'{_sd_name(k)}="{_sd_escape(_one_line(str(_scalar(v))))}"' for k, v in fields.items()
    )
    sd = f"[{SD_ID} {params}]" if params else "-"
    msg = _short_message(record, fields)
    exc = _exception_text(record)
    if exc:
        msg = f"{msg} | {exc}"
    header = f"<{pri}>1 {ts} {source} {APP_NAME} {process} {msgid} {sd}"
    return f"{header} {_one_line(msg)}".encode()


def syslog_frames(message: bytes, protocol: str) -> list[bytes]:
    # TCP: розділювач — новий рядок (non-transparent framing, RFC 6587).
    return [message + b"\n"] if protocol == "tcp" else [message]
