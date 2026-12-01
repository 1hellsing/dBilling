import json
import logging
import socket
import threading
import zlib
from collections.abc import Iterator

import pytest
from sqlalchemy.orm import Session, sessionmaker

from dbilling.logship import formats
from dbilling.logship.pipeline import ExternalLogging, send_test
from dbilling.settings_store import LoggingConfig, save_logging


def _record(
    name: str = "dbilling.audit",
    level: int = logging.INFO,
    msg: str = "auth.login",
    ctx: dict[str, object] | None = None,
) -> logging.LogRecord:
    record = logging.LogRecord(name, level, __file__, 1, msg, None, None)
    record.created = 1_764_583_200.123  # 2025-12-01T10:00:00.123Z
    if ctx is not None:
        record.__dict__["ctx"] = ctx
    return record


AUDIT_CTX = {
    "audit": True,
    "audit_id": 7,
    "actor": "ivan",
    "actor_ip": "10.0.0.5",
    "action": "auth.login",
    "result": "ok",
    "details": {"source": "ldap"},
}


# --- формати ---


def test_gelf_message_fields() -> None:
    data = json.loads(formats.gelf_message(_record(ctx=AUDIT_CTX), "dbilling", "web"))
    assert data["version"] == "1.1"
    assert data["host"] == "dbilling"
    assert data["short_message"] == "auth.login ivan"
    assert data["level"] == 6
    assert data["timestamp"] == pytest.approx(1_764_583_200.123)
    assert data["_actor"] == "ivan"
    assert data["_actor_ip"] == "10.0.0.5"
    assert data["_kind"] == "audit"
    assert data["_process"] == "web"
    assert json.loads(data["_details"]) == {"source": "ldap"}
    assert "_id" not in data


def test_gelf_reserved_and_invalid_field_names() -> None:
    data = json.loads(formats.gelf_message(_record(ctx={"id": 1, "weird key!": "x"}), "s", "web"))
    assert data["_ctx_id"] == 1
    assert data["_weird_key_"] == "x"


def test_gelf_udp_small_message_single_compressed_frame() -> None:
    frames = formats.gelf_udp_frames(b'{"a":1}')
    assert len(frames) == 1
    assert zlib.decompress(frames[0]) == b'{"a":1}'


def test_gelf_udp_chunking() -> None:
    big = json.dumps({"x": [str(i) * 50 for i in range(3000)], "r": list(range(20000))})
    payload = (big + bytes(range(256)).hex() * 200).encode()
    frames = formats.gelf_udp_frames(payload)
    assert len(frames) > 1
    msg_id = frames[0][2:10]
    assert all(f[:2] == b"\x1e\x0f" and f[2:10] == msg_id for f in frames)
    assert [f[10] for f in frames] == list(range(len(frames)))
    assert all(f[11] == len(frames) for f in frames)
    assert zlib.decompress(b"".join(f[12:] for f in frames)) == payload


def test_gelf_tcp_null_terminated() -> None:
    assert formats.gelf_tcp_frames(b"{}") == [b"{}\x00"]


def test_syslog_rfc5424_format() -> None:
    raw = formats.syslog_message(
        _record(ctx=AUDIT_CTX), source="dbilling", facility="local0", process="web"
    ).decode()
    # local0 (16) * 8 + info (6) = 134
    assert raw.startswith(
        "<134>1 2025-12-01T10:00:00.123Z dbilling dbilling web audit [dbilling@32473 "
    )
    assert 'actor="ivan"' in raw
    assert 'details="{\\"source\\": \\"ldap\\"}"' in raw
    assert raw.endswith("] auth.login ivan")


def test_syslog_escapes_and_single_line() -> None:
    record = _record(
        name="dbilling.web", level=logging.ERROR, msg="рядок 1\nрядок 2", ctx={"x": 'a"b]c\\d'}
    )
    raw = formats.syslog_message(record, source="s", facility="user", process="worker").decode()
    assert raw.startswith("<11>1 ")  # user (1) * 8 + error (3)
    assert " app " in raw
    assert 'x="a\\"b\\]c\\\\d"' in raw
    assert "\n" not in raw
    assert raw.endswith("рядок 1 | рядок 2")


def test_syslog_tcp_framing() -> None:
    assert formats.syslog_frames(b"m", "tcp") == [b"m\n"]
    assert formats.syslog_frames(b"m", "udp") == [b"m"]


# --- справжні сокети ---


@pytest.fixture
def udp_server() -> Iterator[socket.socket]:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.settimeout(5)
    yield sock
    sock.close()


class TcpCollector:
    def __init__(self) -> None:
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(1)
        self.server.settimeout(5)
        self.port = self.server.getsockname()[1]
        self.data = b""
        self.done = threading.Event()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        conn, _ = self.server.accept()
        conn.settimeout(5)
        while b"\n" not in self.data:
            chunk = conn.recv(65536)
            if not chunk:
                break
            self.data += chunk
        conn.close()
        self.done.set()


def test_pipeline_gelf_udp_end_to_end(udp_server: socket.socket) -> None:
    shipper = ExternalLogging("web")
    shipper.apply(
        LoggingConfig(
            gelf_enabled=True,
            gelf_host="127.0.0.1",
            gelf_port=udp_server.getsockname()[1],
            gelf_protocol="udp",
        )
    )
    try:
        shipper.queue_handler.handle(_record(ctx=AUDIT_CTX))
        data, _ = udp_server.recvfrom(65535)
    finally:
        shipper.shutdown()
    message = json.loads(zlib.decompress(data))
    assert message["_action"] == "auth.login"
    assert message["_process"] == "web"


def test_pipeline_syslog_tcp_end_to_end() -> None:
    collector = TcpCollector()
    shipper = ExternalLogging("worker")
    shipper.apply(
        LoggingConfig(
            syslog_enabled=True,
            syslog_host="127.0.0.1",
            syslog_port=collector.port,
            syslog_protocol="tcp",
        )
    )
    try:
        shipper.queue_handler.handle(_record(ctx=AUDIT_CTX))
        assert collector.done.wait(5)
    finally:
        shipper.shutdown()
    assert collector.data.endswith(b"auth.login ivan\n")
    assert b" worker audit " in collector.data


def test_filter_audit_always_app_by_level(udp_server: socket.socket) -> None:
    shipper = ExternalLogging("web")
    shipper.apply(
        LoggingConfig(
            gelf_enabled=True,
            gelf_host="127.0.0.1",
            gelf_port=udp_server.getsockname()[1],
            app_log_level="WARNING",
        )
    )
    try:
        shipper.queue_handler.handle(_record(name="dbilling.web", msg="info — пропустити"))
        shipper.queue_handler.handle(_record(name="dbilling.logship", level=logging.ERROR))
        shipper.queue_handler.handle(_record(name="dbilling.web", level=logging.WARNING, msg="w"))
        shipper.queue_handler.handle(_record(ctx=AUDIT_CTX))
        received = [json.loads(zlib.decompress(udp_server.recvfrom(65535)[0])) for _ in range(2)]
    finally:
        shipper.shutdown()
    assert [m["short_message"] for m in received] == ["w", "auth.login ivan"]


def test_disabled_shipping_does_not_queue() -> None:
    shipper = ExternalLogging("web")
    shipper.apply(LoggingConfig())
    shipper.queue_handler.handle(_record(ctx=AUDIT_CTX))
    assert shipper._queue.empty()


def test_unreachable_tcp_does_not_raise() -> None:
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()
    shipper = ExternalLogging("web")
    shipper.apply(LoggingConfig(gelf_enabled=True, gelf_host="127.0.0.1", gelf_port=port,
                                gelf_protocol="tcp"))  # fmt: skip
    try:
        for _ in range(3):
            shipper.queue_handler.handle(_record(ctx=AUDIT_CTX))
        shipper.flush()
    finally:
        shipper.shutdown()


def test_send_test_reports_per_target(udp_server: socket.socket) -> None:
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    tcp_port = closed.getsockname()[1]
    closed.close()
    cfg = LoggingConfig(
        gelf_enabled=True,
        gelf_host="127.0.0.1",
        gelf_port=udp_server.getsockname()[1],
        syslog_enabled=True,
        syslog_host="127.0.0.1",
        syslog_port=tcp_port,
        syslog_protocol="tcp",
    )
    results = {r.target: r for r in send_test(cfg, "web")}
    assert results["GELF"].ok
    assert "UDP" in results["GELF"].message
    assert not results["Syslog"].ok
    payload = json.loads(zlib.decompress(udp_server.recvfrom(65535)[0]))
    assert payload["_test"] is True


def test_refresh_applies_only_on_change(
    db_factory: sessionmaker[Session], udp_server: socket.socket
) -> None:
    shipper = ExternalLogging("worker")
    assert shipper.refresh(db_factory) is True  # перше застосування — типова конфігурація
    assert shipper.refresh(db_factory) is False
    with db_factory() as db:
        save_logging(
            db,
            LoggingConfig(
                gelf_enabled=True, gelf_host="127.0.0.1", gelf_port=udp_server.getsockname()[1]
            ),
            actor="ivan",
            actor_role="admin",
            actor_ip=None,
        )
    try:
        assert shipper.refresh(db_factory) is True
        assert shipper.config.gelf_enabled
    finally:
        shipper.shutdown()
