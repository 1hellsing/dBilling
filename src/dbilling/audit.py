"""Запис подій у журнал.

Подія додається в поточну транзакцію БД. У лог (stdout, далі GELF/Syslog) вона
потрапляє лише після успішного commit — щоб у Graylog не було подій, яких немає в БД.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, event
from sqlalchemy.orm import Session

from dbilling.models import AuditEvent

log = logging.getLogger("dbilling.audit")

_PENDING_KEY = "audit_pending"

ACTOR_SYSTEM = "system"
ACTOR_CLI = "cli"


def record(
    db: Session,
    *,
    actor: str,
    action: str,
    actor_role: str | None = None,
    actor_ip: str | None = None,
    object_type: str | None = None,
    object_id: str | int | None = None,
    object_label: str | None = None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    router_ops: list[Any] | None = None,
    details: dict[str, Any] | None = None,
    result: str = "ok",
    error: str | None = None,
    now: datetime | None = None,
) -> AuditEvent:
    ev = AuditEvent(
        ts=now or datetime.now(UTC),
        actor=actor[:255],
        actor_role=actor_role,
        actor_ip=actor_ip,
        action=action,
        object_type=object_type,
        object_id=None if object_id is None else str(object_id),
        object_label=None if object_label is None else object_label[:255],
        before=before,
        after=after,
        router_ops=router_ops,
        details=details,
        result=result,
        error=error,
    )
    db.add(ev)
    db.info.setdefault(_PENDING_KEY, []).append(ev)
    return ev


def _log_fields(ev: AuditEvent) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "audit": True,
        "audit_id": ev.id,
        "actor": ev.actor,
        "actor_role": ev.actor_role,
        "actor_ip": ev.actor_ip,
        "action": ev.action,
        "object_type": ev.object_type,
        "object_id": ev.object_id,
        "object_label": ev.object_label,
        "result": ev.result,
    }
    if ev.error:
        fields["error"] = ev.error
    if ev.details:
        fields["details"] = ev.details
        # Окремі поля, щоб у Graylog фільтрувати події за IP і MAC хоста.
        for key in ("host_ip", "host_mac"):
            if key in ev.details:
                fields[key] = ev.details[key]
    return {k: v for k, v in fields.items() if v is not None}


def purge_older_than(db: Session, retention_days: int, now: datetime | None = None) -> int:
    """Видаляє події, старші за retention_days (0 — нічого не видаляти)."""
    if retention_days <= 0:
        return 0
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=retention_days)
    result = db.execute(delete(AuditEvent).where(AuditEvent.ts < cutoff))
    deleted = int(getattr(result, "rowcount", 0) or 0)
    if deleted:
        record(
            db,
            actor=ACTOR_SYSTEM,
            action="audit.purged",
            details={
                "deleted": deleted,
                "older_than": cutoff.isoformat(),
                "retention_days": retention_days,
            },
            now=now,
        )
    db.commit()
    return deleted


@event.listens_for(Session, "after_commit")
def _emit_after_commit(session: Session) -> None:
    pending: list[AuditEvent] = session.info.pop(_PENDING_KEY, [])
    for ev in pending:
        level = logging.INFO if ev.result == "ok" else logging.WARNING
        log.log(level, ev.action, extra={"ctx": _log_fields(ev)})


@event.listens_for(Session, "after_rollback")
def _drop_after_rollback(session: Session) -> None:
    session.info.pop(_PENDING_KEY, None)
