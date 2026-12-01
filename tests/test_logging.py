import json
import logging

from dbilling.logging_setup import JsonFormatter


def _record(msg: str, **extra: object) -> logging.LogRecord:
    record = logging.LogRecord("dbilling.test", logging.INFO, __file__, 1, msg, None, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_json_formatter_basic_fields() -> None:
    data = json.loads(JsonFormatter().format(_record("Привіт")))
    assert data["level"] == "INFO"
    assert data["logger"] == "dbilling.test"
    assert data["msg"] == "Привіт"
    assert data["ts"].endswith("+00:00")


def test_json_formatter_ctx_fields_flattened_without_overriding_base() -> None:
    record = _record("подія", ctx={"actor": "ivan", "host_ip": "1.2.3.100", "msg": "підміна"})
    data = json.loads(JsonFormatter().format(record))
    assert data["actor"] == "ivan"
    assert data["host_ip"] == "1.2.3.100"
    assert data["msg"] == "подія"


def test_json_formatter_includes_exception() -> None:
    try:
        raise ValueError("бум")
    except ValueError:
        import sys

        record = logging.LogRecord(
            "dbilling.test", logging.ERROR, __file__, 1, "помилка", None, sys.exc_info()
        )
    data = json.loads(JsonFormatter().format(record))
    assert "ValueError: бум" in data["exc"]
