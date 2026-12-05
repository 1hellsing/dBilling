"""Профіль швидкості необов'язковий для хоста без виходу в інтернет.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.alter_column("host", "tariff_id", existing_type=sa.Integer(), nullable=True)
    op.create_check_constraint(
        op.f("ck_host_tariff_required"), "host", "no_internet OR tariff_id IS NOT NULL"
    )


def downgrade() -> None:
    # Стара версія вимагає профіль: хостам без інтернету (там він не застосовується)
    # дістається перший наявний.
    op.execute("UPDATE host SET tariff_id = (SELECT min(id) FROM tariff) WHERE tariff_id IS NULL")
    op.drop_constraint(op.f("ck_host_tariff_required"), "host", type_="check")
    op.alter_column("host", "tariff_id", existing_type=sa.Integer(), nullable=False)
