"""Черга синхронізації: хто і коли синхронізує роутер."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, func, select, update
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from dbilling.models import Host, Router, SyncJob

BACKOFF_MIN_SEC = 30
BACKOFF_MAX_SEC = 600


def backoff(attempts: int) -> timedelta:
    """30 с, 60 с, 120 с, ... але не більше 10 хв."""
    return timedelta(seconds=min(BACKOFF_MIN_SEC * 2 ** max(attempts - 1, 0), BACKOFF_MAX_SEC))


def request_sync(
    db: Session,
    router_id: int,
    reason: str,
    requested_by: str,
    *,
    host_id: int | None = None,
    tariff_id: int | None = None,
    now: datetime | None = None,
) -> None:
    """Ставить роутер у чергу (у поточній транзакції — разом зі зміною в БД)."""
    now = now or datetime.now(UTC)
    db.add(
        SyncJob(
            router_id=router_id,
            reason=reason,
            host_id=host_id,
            tariff_id=tariff_id,
            requested_by=requested_by,
            created_at=now,
            attempts=0,
            run_after=now,
        )
    )


def mark_pending(h: Host) -> None:
    h.sync_status = "pending"
    # Записати навіть якщо в сесії застаріле значення "pending" (worker міг змінити його в БД).
    flag_modified(h, "sync_status")
    h.sync_rev = (h.sync_rev or 0) + 1


def mark_hosts_pending(
    db: Session,
    where: ColumnElement[bool],
    reason: str,
    requested_by: str,
    *,
    tariff_id: int | None = None,
) -> int:
    """Позначає хости (у т.ч. архівні) як такі, що чекають синхронізації, і ставить їхні
    роутери в чергу. Повертає кількість хостів."""
    router_ids = set(db.scalars(select(Host.router_id).where(where).distinct()))
    result = db.execute(
        update(Host)
        .where(where)
        .values(sync_status="pending", sync_rev=Host.sync_rev + 1)
        .execution_options(synchronize_session="fetch")
    )
    for router_id in sorted(router_ids):
        request_sync(db, router_id, reason, requested_by, tariff_id=tariff_id)
    return int(getattr(result, "rowcount", 0) or 0)


def due_router_ids(db: Session, now: datetime) -> list[int]:
    """Увімкнені роутери, які пора синхронізувати: є запит у черзі або минув інтервал."""
    has_job = (
        select(SyncJob.id).where(SyncJob.router_id == Router.id, SyncJob.run_after <= now).exists()
    )
    routers = db.execute(
        select(Router.id, Router.last_sync_at, Router.sync_interval_sec).where(
            Router.enabled.is_(True)
        )
    ).all()
    with_jobs = set(db.scalars(select(Router.id).where(Router.enabled.is_(True), has_job)))
    due: list[int] = []
    for rid, last, interval in routers:
        if rid in with_jobs or last is None or last + timedelta(seconds=interval) <= now:
            due.append(rid)
    return due


def pending_jobs(db: Session, router_id: int) -> int:
    stmt = select(func.count()).select_from(SyncJob).where(SyncJob.router_id == router_id)
    return db.scalar(stmt) or 0
