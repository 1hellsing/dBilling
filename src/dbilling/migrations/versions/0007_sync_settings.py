"""Інтервал повної перевірки — спільне налаштування замість поля кожного роутера.

Значення переноситься в app_setting "sync" (найбільше з роутерів, щоб звернень
до роутерів не стало більше).

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-02
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DEFAULT_SEC = 300

app_setting = sa.table(
    "app_setting",
    sa.column("key", sa.String),
    sa.column("value", sa.JSON().with_variant(postgresql.JSONB(), "postgresql")),
    sa.column("updated_at", sa.DateTime(timezone=True)),
    sa.column("updated_by", sa.String),
)


def upgrade() -> None:
    conn = op.get_bind()
    interval = conn.scalar(sa.text("SELECT max(sync_interval_sec) FROM router"))
    exists = conn.scalar(sa.text("SELECT count(*) FROM app_setting WHERE key = 'sync'"))
    if interval and interval != _DEFAULT_SEC and not exists:
        op.bulk_insert(
            app_setting,
            [
                {
                    "key": "sync",
                    "value": {"full_check_sec": max(30, min(int(interval), 86400))},
                    "updated_at": datetime.now(UTC),
                    "updated_by": "migration",
                }
            ],
        )
    op.drop_column("router", "sync_interval_sec")


def downgrade() -> None:
    op.add_column(
        "router",
        sa.Column(
            "sync_interval_sec", sa.Integer(), nullable=False, server_default=str(_DEFAULT_SEC)
        ),
    )
    op.alter_column("router", "sync_interval_sec", server_default=None)
