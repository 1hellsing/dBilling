"""Тести на справжній PostgreSQL. Запуск: DBL_TEST_DATABASE_URL=postgresql+psycopg://.../dbilling_test"""

from datetime import UTC, datetime

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import text

from dbilling import migrate
from dbilling.db import make_engine, make_session_factory
from dbilling.health import DbHealthProbe
from dbilling.models import Base
from dbilling.worker.main import write_heartbeat

pytestmark = pytest.mark.postgres


def _reset(url: str) -> None:
    engine = make_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()


def test_migrations_match_models_and_roundtrip(pg_url: str) -> None:
    _reset(pg_url)
    migrate.upgrade(pg_url)

    engine = make_engine(pg_url)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    engine.dispose()
    assert diff == [], f"моделі і міграції розходяться: {diff}"

    migrate.downgrade(pg_url, "base")
    migrate.upgrade(pg_url)


def test_heartbeat_upsert_and_probe(pg_url: str) -> None:
    _reset(pg_url)
    migrate.upgrade(pg_url)
    factory = make_session_factory(make_engine(pg_url))
    started = datetime.now(UTC)

    write_heartbeat(factory, started)
    first = DbHealthProbe(factory).worker_last_beat()
    write_heartbeat(factory, started)
    second = DbHealthProbe(factory).worker_last_beat()

    assert first is not None
    assert second is not None
    assert second >= first
    assert DbHealthProbe(factory).database_ok()
