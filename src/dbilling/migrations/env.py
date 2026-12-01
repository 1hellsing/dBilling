from alembic import context
from sqlalchemy import Connection

from dbilling.config import get_settings
from dbilling.db import make_engine
from dbilling.models import Base

config = context.config
target_metadata = Base.metadata


def _run(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    # Підключення може передати код (dbilling migrate, тести); інакше беремо з оточення.
    connection = config.attributes.get("connection")
    if connection is not None:
        _run(connection)
        return
    engine = make_engine(get_settings().database_url)
    try:
        with engine.connect() as conn:
            _run(conn)
    finally:
        engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("Офлайн-режим міграцій не підтримується")
run_migrations_online()
