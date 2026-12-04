"""Кілька мереж одного DHCP-сервера RouterOS: унікальність за (роутер, сервер, підмережа).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-04
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint(op.f("uq_dhcp_server_router_id"), "dhcp_server", type_="unique")
    op.create_unique_constraint(
        "uq_dhcp_server_router_ros_name_subnet", "dhcp_server", ["router_id", "ros_name", "subnet"]
    )


def downgrade() -> None:
    # Не спрацює, якщо в якогось сервера вже кілька мереж: спершу приберіть зайві.
    op.drop_constraint("uq_dhcp_server_router_ros_name_subnet", "dhcp_server", type_="unique")
    op.create_unique_constraint(
        op.f("uq_dhcp_server_router_id"), "dhcp_server", ["router_id", "ros_name"]
    )
