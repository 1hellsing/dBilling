"""Хости.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "host",
        sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False),
        sa.Column("hostname", sa.String(length=63), nullable=False),
        sa.Column("mac", sa.String(length=17), nullable=False),
        sa.Column("router_id", sa.Integer(), nullable=False),
        sa.Column("dhcp_server_id", sa.Integer(), nullable=False),
        sa.Column("ip", sa.String(length=15), nullable=False),
        sa.Column("ip_num", sa.BigInteger(), nullable=False),
        sa.Column("room_id", sa.Integer(), nullable=False),
        sa.Column("owner_name", sa.String(length=255), nullable=False),
        sa.Column("tariff_id", sa.Integer(), nullable=False),
        sa.Column("isp_id", sa.Integer(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("custom", postgresql.JSONB(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("binding_mode", sa.String(length=16), nullable=False),
        sa.Column("opt82_remote_id", sa.String(length=255), nullable=False),
        sa.Column("opt82_circuit_id", sa.String(length=255), nullable=False),
        sa.Column("sync_status", sa.String(length=16), nullable=False),
        sa.Column("sync_error", sa.Text(), nullable=True),
        sa.Column("synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("search_text", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_by", sa.String(length=255), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.String(length=255), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_by", sa.String(length=255), nullable=True),
        sa.CheckConstraint(
            "binding_mode IN ('mac', 'opt82', 'mac_opt82')",
            name=op.f("ck_host_binding_mode_allowed"),
        ),
        sa.CheckConstraint(
            "sync_status IN ('ok', 'pending', 'error')", name=op.f("ck_host_sync_status_allowed")
        ),
        sa.ForeignKeyConstraint(
            ["router_id"], ["router.id"], name=op.f("fk_host_router_id_router")
        ),
        sa.ForeignKeyConstraint(
            ["dhcp_server_id"], ["dhcp_server.id"], name=op.f("fk_host_dhcp_server_id_dhcp_server")
        ),
        sa.ForeignKeyConstraint(["room_id"], ["room.id"], name=op.f("fk_host_room_id_room")),
        sa.ForeignKeyConstraint(
            ["tariff_id"], ["tariff.id"], name=op.f("fk_host_tariff_id_tariff")
        ),
        sa.ForeignKeyConstraint(["isp_id"], ["isp.id"], name=op.f("fk_host_isp_id_isp")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_host")),
    )
    for column in ("router_id", "dhcp_server_id", "room_id", "tariff_id", "isp_id"):
        op.create_index(op.f(f"ix_host_{column}"), "host", [column])
    op.create_index(
        "uq_host_mac_active",
        "host",
        ["mac"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index(
        "uq_host_router_ip_active",
        "host",
        ["router_id", "ip"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    # pg_trgm створено в 0001.
    op.create_index(
        "ix_host_search_trgm",
        "host",
        ["search_text"],
        postgresql_using="gin",
        postgresql_ops={"search_text": "gin_trgm_ops"},
    )


def downgrade() -> None:
    op.drop_table("host")
