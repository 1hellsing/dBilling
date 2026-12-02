"""Хости «без виходу в інтернет» і запланована зміна швидкості.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # server_default — лише щоб заповнити наявні рядки; далі значення задає застосунок.
    op.add_column(
        "host", sa.Column("no_internet", sa.Boolean(), nullable=False, server_default=sa.false())
    )
    op.alter_column("host", "no_internet", server_default=None)
    op.add_column(
        "router",
        sa.Column(
            "no_internet_list_name",
            sa.String(length=63),
            nullable=False,
            server_default="NO-INTERNET-ACCESS",
        ),
    )
    op.alter_column("router", "no_internet_list_name", server_default=None)

    op.add_column("scheduled_action", sa.Column("tariff_id", sa.Integer(), nullable=True))
    op.create_foreign_key(
        op.f("fk_scheduled_action_tariff_id_tariff"),
        "scheduled_action",
        "tariff",
        ["tariff_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(op.f("ix_scheduled_action_tariff_id"), "scheduled_action", ["tariff_id"])
    op.drop_constraint(
        op.f("ck_scheduled_action_action_allowed"), "scheduled_action", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_scheduled_action_action_allowed"),
        "scheduled_action",
        "action IN ('enable', 'disable', 'set_tariff')",
    )


def downgrade() -> None:
    # Дії зміни швидкості не мають сенсу у старій версії.
    op.execute("DELETE FROM scheduled_action WHERE action = 'set_tariff'")
    op.drop_constraint(
        op.f("ck_scheduled_action_action_allowed"), "scheduled_action", type_="check"
    )
    op.create_check_constraint(
        op.f("ck_scheduled_action_action_allowed"),
        "scheduled_action",
        "action IN ('enable', 'disable')",
    )
    op.drop_index(op.f("ix_scheduled_action_tariff_id"), table_name="scheduled_action")
    op.drop_constraint(
        op.f("fk_scheduled_action_tariff_id_tariff"), "scheduled_action", type_="foreignkey"
    )
    op.drop_column("scheduled_action", "tariff_id")
    op.drop_column("router", "no_internet_list_name")
    op.drop_column("host", "no_internet")
