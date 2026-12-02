"""Синхронізація з MikroTik: черга, стан роутера, версія стану хоста.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "sync_job",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("router_id", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=16), nullable=False),
        sa.Column("host_id", sa.Integer(), nullable=True),
        sa.Column("tariff_id", sa.Integer(), nullable=True),
        sa.Column("requested_by", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("run_after", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["router_id"],
            ["router.id"],
            name=op.f("fk_sync_job_router_id_router"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sync_job")),
    )
    op.create_index(op.f("ix_sync_job_router_id"), "sync_job", ["router_id"])

    op.add_column("router", sa.Column("last_sync_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("router", sa.Column("last_sync_status", sa.String(length=16), nullable=True))
    op.add_column("router", sa.Column("last_sync_error", sa.Text(), nullable=True))
    op.add_column("host", sa.Column("sync_rev", sa.Integer(), nullable=False, server_default="0"))
    op.alter_column("host", "sync_rev", server_default=None)


def downgrade() -> None:
    op.drop_column("host", "sync_rev")
    op.drop_column("router", "last_sync_error")
    op.drop_column("router", "last_sync_status")
    op.drop_column("router", "last_sync_at")
    op.drop_table("sync_job")
