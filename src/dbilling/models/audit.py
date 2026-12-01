from datetime import datetime
from typing import Any

from sqlalchemy import Identity, Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from dbilling.models.base import Base, BigIntPK, JsonDoc, UtcDateTime


class AuditEvent(Base):
    """Журнал подій. Лише дописується; змінювати чи видаляти записи з UI неможливо."""

    __tablename__ = "audit_event"
    __table_args__ = (
        Index("ix_audit_event_action_ts", "action", "ts"),
        Index("ix_audit_event_actor_ts", "actor", "ts"),
        Index("ix_audit_event_object", "object_type", "object_id"),
    )

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    ts: Mapped[datetime] = mapped_column(UtcDateTime(), index=True)
    # Логін користувача або system / scheduler / reconciler / cli.
    actor: Mapped[str] = mapped_column(String(255))
    actor_role: Mapped[str | None] = mapped_column(String(16))
    actor_ip: Mapped[str | None] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    object_type: Mapped[str | None] = mapped_column(String(64))
    object_id: Mapped[str | None] = mapped_column(String(64))
    object_label: Mapped[str | None] = mapped_column(String(255))
    before: Mapped[dict[str, Any] | None] = mapped_column(JsonDoc)
    after: Mapped[dict[str, Any] | None] = mapped_column(JsonDoc)
    router_ops: Mapped[list[Any] | None] = mapped_column(JsonDoc)
    details: Mapped[dict[str, Any] | None] = mapped_column(JsonDoc)
    result: Mapped[str] = mapped_column(String(8))  # ok | error
    error: Mapped[str | None] = mapped_column(Text)
