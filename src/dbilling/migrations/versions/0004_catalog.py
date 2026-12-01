"""Довідники: локації, профілі швидкості, додаткові поля, роутери, DHCP-сервери, ISP.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _id() -> sa.Column[int]:
    return sa.Column("id", sa.Integer(), sa.Identity(always=False), nullable=False)


def upgrade() -> None:
    op.create_table(
        "building",
        _id(),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("address", sa.String(length=255), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_building")),
        sa.UniqueConstraint("name", name=op.f("uq_building_name")),
    )
    op.create_table(
        "floor",
        _id(),
        sa.Column("building_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["building_id"],
            ["building.id"],
            name=op.f("fk_floor_building_id_building"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_floor")),
        sa.UniqueConstraint("building_id", "name", name=op.f("uq_floor_building_id")),
    )
    op.create_index(op.f("ix_floor_building_id"), "floor", ["building_id"])
    op.create_table(
        "room",
        _id(),
        sa.Column("floor_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["floor_id"], ["floor.id"], name=op.f("fk_room_floor_id_floor"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_room")),
        sa.UniqueConstraint("floor_id", "name", name=op.f("uq_room_floor_id")),
    )
    op.create_index(op.f("ix_room_floor_id"), "room", ["floor_id"])

    op.create_table(
        "tariff",
        _id(),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("rate_down", sa.BigInteger(), nullable=False),
        sa.Column("rate_up", sa.BigInteger(), nullable=False),
        sa.Column("limit_at_down", sa.BigInteger(), nullable=False),
        sa.Column("limit_at_up", sa.BigInteger(), nullable=False),
        sa.Column("burst_limit_down", sa.BigInteger(), nullable=False),
        sa.Column("burst_limit_up", sa.BigInteger(), nullable=False),
        sa.Column("burst_threshold_down", sa.BigInteger(), nullable=False),
        sa.Column("burst_threshold_up", sa.BigInteger(), nullable=False),
        sa.Column("burst_time_sec", sa.Integer(), nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("address_list_name", sa.String(length=63), nullable=False),
        sa.Column("total_limit_down", sa.BigInteger(), nullable=False),
        sa.Column("total_limit_up", sa.BigInteger(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.CheckConstraint("rate_down > 0 AND rate_up > 0", name=op.f("ck_tariff_rates_positive")),
        sa.CheckConstraint("priority BETWEEN 1 AND 8", name=op.f("ck_tariff_priority_range")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tariff")),
        sa.UniqueConstraint("name", name=op.f("uq_tariff_name")),
        sa.UniqueConstraint("address_list_name", name=op.f("uq_tariff_address_list_name")),
    )

    op.create_table(
        "custom_field",
        _id(),
        sa.Column("key", sa.String(length=32), nullable=False),
        sa.Column("label", sa.String(length=128), nullable=False),
        sa.Column("type", sa.String(length=16), nullable=False),
        sa.Column("options", postgresql.JSONB(), nullable=False),
        sa.Column("required", sa.Boolean(), nullable=False),
        sa.Column("searchable", sa.Boolean(), nullable=False),
        sa.Column("sort_order", sa.Integer(), nullable=False),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "type IN ('text', 'number', 'date', 'select', 'bool')",
            name=op.f("ck_custom_field_type_allowed"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_custom_field")),
        sa.UniqueConstraint("key", name=op.f("uq_custom_field_key")),
    )

    op.create_table(
        "router",
        _id(),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("rest_url", sa.String(length=255), nullable=False),
        sa.Column("username", sa.String(length=64), nullable=False),
        sa.Column("password_enc", sa.Text(), nullable=False),
        sa.Column("verify_tls", sa.Boolean(), nullable=False),
        sa.Column("ca_pem", sa.Text(), nullable=False),
        sa.Column("queue_mode", sa.String(length=16), nullable=False),
        sa.Column("allow_list_name", sa.String(length=63), nullable=False),
        sa.Column("internal_list_name", sa.String(length=63), nullable=False),
        sa.Column("mangle_anchor_comment", sa.String(length=128), nullable=False),
        sa.Column("sync_interval_sec", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("last_check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_check_ok", sa.Boolean(), nullable=True),
        sa.Column("last_check_info", postgresql.JSONB(), nullable=True),
        sa.CheckConstraint(
            "queue_mode IN ('simple', 'pcq')", name=op.f("ck_router_queue_mode_allowed")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_router")),
        sa.UniqueConstraint("name", name=op.f("uq_router_name")),
    )
    op.create_table(
        "dhcp_server",
        _id(),
        sa.Column("router_id", sa.Integer(), nullable=False),
        sa.Column("ros_name", sa.String(length=64), nullable=False),
        sa.Column("interface", sa.String(length=64), nullable=False),
        sa.Column("subnet", sa.String(length=64), nullable=False),
        sa.Column("gateway", sa.String(length=64), nullable=False),
        sa.Column("alloc_start", sa.String(length=64), nullable=False),
        sa.Column("alloc_end", sa.String(length=64), nullable=False),
        sa.Column("excluded", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["router_id"],
            ["router.id"],
            name=op.f("fk_dhcp_server_router_id_router"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_dhcp_server")),
        sa.UniqueConstraint("router_id", "ros_name", name=op.f("uq_dhcp_server_router_id")),
    )
    op.create_index(op.f("ix_dhcp_server_router_id"), "dhcp_server", ["router_id"])
    op.create_table(
        "isp",
        _id(),
        sa.Column("router_id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("routing_table", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(
            ["router_id"], ["router.id"], name=op.f("fk_isp_router_id_router"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_isp")),
        sa.UniqueConstraint("router_id", "name", name=op.f("uq_isp_router_id")),
    )
    op.create_index(op.f("ix_isp_router_id"), "isp", ["router_id"])


def downgrade() -> None:
    op.drop_table("isp")
    op.drop_table("dhcp_server")
    op.drop_table("router")
    op.drop_table("custom_field")
    op.drop_table("tariff")
    op.drop_table("room")
    op.drop_table("floor")
    op.drop_table("building")
