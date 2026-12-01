from datetime import UTC, datetime, timedelta

from dbilling.health import check_health
from tests.conftest import StubProbe

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


def test_all_ok() -> None:
    report = check_health(StubProbe(last_beat=NOW - timedelta(seconds=10)), 60, now=NOW)
    assert report.status == "ok"
    assert report.worker == "ok"


def test_worker_stale_is_degraded() -> None:
    report = check_health(StubProbe(last_beat=NOW - timedelta(seconds=120)), 60, now=NOW)
    assert report.worker == "stale"
    assert report.status == "degraded"


def test_worker_unknown_without_heartbeat() -> None:
    report = check_health(StubProbe(last_beat=None), 60, now=NOW)
    assert report.worker == "unknown"
    assert report.status == "degraded"


def test_database_down_is_fail() -> None:
    report = check_health(StubProbe(db_ok=False, last_beat=NOW), 60, now=NOW)
    assert report.status == "fail"
    assert report.worker == "unknown"
