"""Заплановані дії з хостами: увімкнути / вимкнути в заданий час."""

from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Identity, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column, relationship

from dbilling.models.base import Base, UtcDateTime
from dbilling.models.host import Host

SCHEDULE_ACTIONS = ("enable", "disable")
SCHEDULE_STATUSES = ("pending", "done", "cancelled", "failed")


class ScheduledAction(Base):
    """Дія виконується worker'ом від імені `scheduler`, коли настає run_at.

    Хост, видалений остаточно, забирає свої дії з собою (ON DELETE CASCADE);
    у журналі вони лишаються.
    """

    __tablename__ = "scheduled_action"
    __table_args__ = (
        CheckConstraint("action IN ('enable', 'disable')", name="action_allowed"),
        CheckConstraint(
            "status IN ('pending', 'done', 'cancelled', 'failed')", name="status_allowed"
        ),
        Index("ix_scheduled_action_status_run_at", "status", "run_at"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    host_id: Mapped[int] = mapped_column(ForeignKey("host.id", ondelete="CASCADE"), index=True)
    action: Mapped[str] = mapped_column(String(16))
    run_at: Mapped[datetime] = mapped_column(UtcDateTime())
    note: Mapped[str] = mapped_column(String(255), default="")
    status: Mapped[str] = mapped_column(String(16), default="pending")
    created_by: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    # Коли дію виконано, скасовано чи вона завершилась помилкою, і чим саме.
    executed_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    executed_by: Mapped[str | None] = mapped_column(String(255))
    outcome: Mapped[str | None] = mapped_column(Text)

    host: Mapped[Host] = relationship()
