import os
from datetime import datetime

import pytest
from sqlalchemy import make_url

from dbilling.config import Settings

TEST_SECRET = "x" * 32


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"db_password": "test", "secret_key": TEST_SECRET}
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.fixture
def settings() -> Settings:
    return make_settings()


class StubProbe:
    def __init__(self, db_ok: bool = True, last_beat: datetime | None = None) -> None:
        self.db_ok = db_ok
        self.last_beat = last_beat

    def database_ok(self) -> bool:
        return self.db_ok

    def worker_last_beat(self) -> datetime | None:
        return self.last_beat


@pytest.fixture
def pg_url() -> str:
    """URL тестової PostgreSQL. БД буде очищено! Без змінної тест пропускається."""
    url = os.environ.get("DBL_TEST_DATABASE_URL")
    if not url:
        pytest.skip("DBL_TEST_DATABASE_URL не задано")
    database = make_url(url).database or ""
    assert "test" in database, "ім'я тестової БД має містити 'test'"
    return url
