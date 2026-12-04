"""Примусовий перезапис чужих записів на роутері для хоста.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # server_default — лише щоб заповнити наявні рядки; далі значення задає застосунок.
    op.add_column(
        "host",
        sa.Column("force_overwrite", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.alter_column("host", "force_overwrite", server_default=None)


def downgrade() -> None:
    op.drop_column("host", "force_overwrite")
