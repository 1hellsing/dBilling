import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from dbilling.backup_status import human_size, read_backup_status
from dbilling.web.app import create_app
from tests.conftest import FakeDirectory, StubProbe, login_as, make_settings

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
DAY = timedelta(hours=26)


def _dump(root: Path, name: str, at: datetime, size: int = 2048) -> Path:
    path = root / name
    path.write_bytes(b"x" * size)
    os.utime(path, (at.timestamp(), at.timestamp()))
    return path


def _status(root: Path, result: str, at: datetime, message: str = "") -> None:
    (root / ".status").write_text(
        f"time={at:%Y-%m-%dT%H:%M:%SZ}\nresult={result}\nfile=\nmessage={message}\n",
        encoding="utf-8",
    )


def test_unavailable_and_empty(tmp_path: Path) -> None:
    assert read_backup_status(tmp_path / "missing", DAY, NOW).state == "unavailable"
    assert read_backup_status(tmp_path, DAY, NOW).state == "none"


def test_ok_picks_latest_and_ignores_other_files(tmp_path: Path) -> None:
    _dump(tmp_path, "dbilling-20261130-023000.dump", NOW - timedelta(days=2))
    _dump(tmp_path, "dbilling-20261202-023000.dump", NOW - timedelta(hours=9), size=4096)
    _dump(tmp_path, "pre-restore-20261202-110000.dump", NOW - timedelta(hours=1))
    (tmp_path / "dbilling-config-20261202-023000.tgz").write_bytes(b"x")
    st = read_backup_status(tmp_path, DAY, NOW)
    assert st.state == "ok"
    assert st.last_file == "dbilling-20261202-023000.dump"
    assert st.last_size == 4096
    assert st.count == 2


def test_stale(tmp_path: Path) -> None:
    _dump(tmp_path, "dbilling-20261130-023000.dump", NOW - timedelta(hours=27))
    assert read_backup_status(tmp_path, DAY, NOW).state == "stale"


def test_error_only_if_after_last_success(tmp_path: Path) -> None:
    _dump(tmp_path, "dbilling-20261202-023000.dump", NOW - timedelta(hours=9))
    _status(tmp_path, "error", NOW - timedelta(hours=10), "pg_dump завершився з помилкою")
    assert read_backup_status(tmp_path, DAY, NOW).state == "ok"  # стара помилка
    _status(tmp_path, "error", NOW - timedelta(hours=1), "дамп пошкоджений")
    st = read_backup_status(tmp_path, DAY, NOW)
    assert st.state == "error"
    assert st.message == "дамп пошкоджений"
    assert st.last_file == "dbilling-20261202-023000.dump"


def test_human_size() -> None:
    assert human_size(512) == "512 Б"
    assert human_size(2048) == "2.0 КБ"
    assert human_size(5 * 1024 * 1024) == "5.0 МБ"


def test_status_page_shows_backup(
    tmp_path: Path, db_factory: sessionmaker[Session], directory: FakeDirectory, db: Session
) -> None:
    _dump(tmp_path, "dbilling-20261202-023000.dump", datetime.now(UTC) - timedelta(hours=1))
    app = create_app(
        make_settings(backup_status_dir=str(tmp_path)),
        session_factory=db_factory,
        health_probe=StubProbe(last_beat=datetime.now(UTC)),
        directory=directory,
    )
    client = TestClient(app, base_url="https://testserver", follow_redirects=False)
    login_as(client, "olena", "olena-pass")
    page = client.get("/")
    assert "Резервні копії" in page.text
    assert "копій: 1" in page.text
    assert "2.0 КБ" in page.text
