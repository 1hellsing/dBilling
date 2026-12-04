"""Синхронізація одного роутера: знімок БД → роутер → результати в БД і журнал.

Під час звернень до роутера транзакція БД не тримається: спершу знімок даних,
потім робота з роутером, потім запис результатів окремою транзакцією.
"""

import logging
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Engine, delete, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from dbilling import audit
from dbilling.catalog.routers import ClientFactory, connection
from dbilling.crypto import SecretBox
from dbilling.models import DhcpServer, Host, Isp, Router, SyncJob, Tariff
from dbilling.routeros.client import RouterConnection, RouterError
from dbilling.settings_store import load_sync
from dbilling.sync import apply, jobs
from dbilling.sync.plan import HostSpec, Op, Plan, RouterSpec, TariffSpec, make_plan
from dbilling.sync.ros import Owner

log = logging.getLogger(__name__)

ACTOR = "reconciler"
# Простір ключів advisory lock PostgreSQL (другий ключ — id роутера).
_LOCK_NAMESPACE = 0x0DB1


@dataclass
class Snapshot:
    router: RouterSpec
    conn: RouterConnection
    hosts: dict[int, HostSpec]
    tariffs: dict[int, TariffSpec]
    max_job_id: int | None
    reasons: set[str]
    prev_status: str | None
    prev_error: str | None


@dataclass
class RunResult:
    router_id: int
    status: str  # ok | partial | error
    error: str | None
    ops: int


def load_snapshot(db: Session, router_id: int, box: SecretBox) -> Snapshot | None:
    r = db.get(Router, router_id)
    if r is None or not r.enabled:
        return None
    spec = RouterSpec(
        id=r.id,
        name=r.name,
        queue_mode=r.queue_mode,
        allow_list=r.allow_list_name,
        internal_list=r.internal_list_name,
        anchor_comment=r.mangle_anchor_comment,
        no_internet_list=r.no_internet_list_name,
    )
    rows = db.execute(
        select(Host, DhcpServer.ros_name, DhcpServer.interface, Isp.routing_table)
        .join(DhcpServer, Host.dhcp_server_id == DhcpServer.id)
        .outerjoin(Isp, Host.isp_id == Isp.id)
    ).all()
    hosts = {
        h.id: HostSpec(
            id=h.id,
            hostname=h.hostname,
            router_id=h.router_id,
            ip=h.ip,
            mac=h.mac,
            enabled=h.enabled,
            archived=h.archived,
            server=server,
            interface=interface,
            tariff_id=h.tariff_id,
            routing_table=table,
            no_internet=h.no_internet,
            force_overwrite=h.force_overwrite,
            sync_status=h.sync_status,
            sync_rev=h.sync_rev,
            sync_error=h.sync_error,
        )
        for h, server, interface, table in rows
    }
    tariffs = {
        t.id: TariffSpec(
            id=t.id,
            name=t.name,
            rate_down=t.rate_down,
            rate_up=t.rate_up,
            limit_at_down=t.limit_at_down,
            limit_at_up=t.limit_at_up,
            burst_limit_down=t.burst_limit_down,
            burst_limit_up=t.burst_limit_up,
            burst_threshold_down=t.burst_threshold_down,
            burst_threshold_up=t.burst_threshold_up,
            burst_time_sec=t.burst_time_sec,
            priority=t.priority,
            list_name=t.address_list_name,
            total_limit_down=t.total_limit_down,
            total_limit_up=t.total_limit_up,
        )
        for t in db.scalars(select(Tariff))
    }
    job_rows = db.execute(
        select(SyncJob.id, SyncJob.reason).where(SyncJob.router_id == router_id)
    ).all()
    return Snapshot(
        router=spec,
        conn=replace(connection(r, box), timeout_sec=float(load_sync(db).timeout_sec)),
        hosts=hosts,
        tariffs=tariffs,
        max_job_id=max((j.id for j in job_rows), default=None),
        reasons={j.reason for j in job_rows},
        prev_status=r.last_sync_status,
        prev_error=r.last_sync_error,
    )


def sync_router(
    session_factory: sessionmaker[Session],
    router_id: int,
    box: SecretBox,
    client_factory: ClientFactory,
    now: datetime | None = None,
) -> RunResult | None:
    """Повна синхронізація роутера. None — роутер видалено чи вимкнено."""
    with session_factory() as db:
        snap = load_snapshot(db, router_id, box)
    if snap is None:
        return None
    plan: Plan | None = None
    extra: list[Op] = []
    failure: str | None = None
    try:
        client = client_factory(snap.conn)
        state = apply.read_state(client)
        plan = make_plan(snap.router, snap.hosts, snap.tariffs, state)
        apply.execute(client, plan.ops)
        extra += apply.order_mangle(
            client, plan, snap.router.allow_list, snap.router.anchor_comment
        )
        extra += apply.drop_connections(
            client, plan.ops, snap.router.allow_list, snap.router.no_internet_list
        )
    except RouterError as exc:
        failure = str(exc)
    except Exception as exc:
        log.exception("Помилка синхронізації роутера", extra={"ctx": {"router_id": router_id}})
        failure = f"{type(exc).__name__}: {exc}"
    with session_factory() as db:
        result = _persist(db, snap, plan, extra, failure, now or datetime.now(UTC))
        db.commit()
    return result


def _host_details(h: HostSpec | None, router: RouterSpec) -> dict[str, Any]:
    details: dict[str, Any] = {"router": router.name}
    if h is not None:
        details.update(host_ip=h.ip, host_mac=h.mac)
    return details


def _persist(
    db: Session,
    snap: Snapshot,
    plan: Plan | None,
    extra: list[Op],
    failure: str | None,
    now: datetime,
) -> RunResult:
    r = snap.router
    ops = [o for o in (plan.ops if plan else []) + extra if o.done or o.error]
    by_owner: dict[Owner, list[Op]] = defaultdict(list)
    for op in ops:
        by_owner[op.owner].append(op)
    errors: dict[Owner, list[str]] = defaultdict(list)
    if plan is not None:
        for owner, msgs in plan.owner_errors.items():
            errors[owner].extend(msgs)
    for owner, msgs in apply.owner_errors(ops).items():
        errors[owner].extend(msgs)

    # Зміни, викликані правками в dBilling, — sync.applied; без них — drift.corrected.
    change_run = bool(snap.reasons & {"tariff", "router"})
    logged_errors: set[Owner] = set()
    for owner, owner_ops in by_owner.items():
        host = snap.hosts.get(owner.id) if owner.kind == "host" else None
        if owner.kind == "host":
            intended = host is not None and host.sync_status != "ok"
        else:
            intended = change_run
        op_errors = [o.error for o in owner_ops if o.error and o.action != "conntrack"]
        audit.record(
            db,
            actor=ACTOR,
            action="sync.applied" if intended else "drift.corrected",
            object_type=owner.kind,
            object_id=owner.id,
            object_label=owner_ops[0].owner_label or (host.hostname if host else None),
            router_ops=[o.to_log() for o in owner_ops],
            details=_host_details(host, r),
            result="error" if op_errors else "ok",
            error="; ".join(op_errors) or None,
            now=now,
        )
        if op_errors:
            logged_errors.add(owner)

    if failure is None:
        _update_hosts(db, snap, errors, logged_errors, now)
        if plan is not None:
            _clear_force(db, snap, plan, ops)
        status, message = _router_status(plan, errors, ops)
        db.execute(delete(SyncJob).where(
            SyncJob.router_id == r.id, SyncJob.id <= (snap.max_job_id or 0)))  # fmt: skip
    else:
        status, message = "error", f"роутер недоступний або відмовив: {failure}"
        _retry_jobs(db, snap, now)

    if message and (status != snap.prev_status or message != snap.prev_error):
        audit.record(db, actor=ACTOR, action="sync.error", object_type="router",
                     object_id=r.id, object_label=r.name, result="error", error=message,
                     now=now)  # fmt: skip
    elif not message and snap.prev_status in ("error", "partial"):
        audit.record(db, actor=ACTOR, action="sync.restored", object_type="router",
                     object_id=r.id, object_label=r.name, now=now)  # fmt: skip
    db.execute(
        update(Router)
        .where(Router.id == r.id)
        .values(last_sync_at=now, last_sync_status=status, last_sync_error=message)
    )
    return RunResult(router_id=r.id, status=status, error=message, ops=len(ops))


def _update_hosts(
    db: Session,
    snap: Snapshot,
    errors: dict[Owner, list[str]],
    logged: set[Owner],
    now: datetime,
) -> None:
    for h in snap.hosts.values():
        if h.router_id != snap.router.id:
            continue
        owner = Owner("host", h.id)
        message = "; ".join(errors.get(owner, [])) or None
        status = "error" if message else "ok"
        if h.sync_status == status and h.sync_error == message:
            continue
        values: dict[str, Any] = {"sync_status": status, "sync_error": message}
        if status == "ok":
            values["synced_at"] = now
        # Якщо хост змінили, поки йшла синхронізація, його стан лишається «очікує».
        db.execute(
            update(Host).where(Host.id == h.id, Host.sync_rev == h.sync_rev).values(**values)
        )
        if message and owner not in logged:
            audit.record(db, actor=ACTOR, action="sync.error", object_type="host",
                         object_id=h.id, object_label=h.hostname, result="error",
                         error=message, details=_host_details(h, snap.router),
                         now=now)  # fmt: skip


def _clear_force(db: Session, snap: Snapshot, plan: Plan, ops: list[Op]) -> None:
    """Примусовий перезапис одноразовий: скидається, коли всі зміни хоста вдалися."""
    failed = {o.owner for o in ops if o.error and o.action != "conntrack"}
    for owner in plan.forced - failed:
        h = snap.hosts[owner.id]
        db.execute(
            update(Host)
            .where(Host.id == h.id, Host.sync_rev == h.sync_rev)
            .values(force_overwrite=False)
        )


def _router_status(
    plan: Plan | None, errors: dict[Owner, list[str]], ops: list[Op]
) -> tuple[str, str | None]:
    problems: list[str] = list(plan.router_errors) if plan else []
    hosts_failed = sum(1 for o, m in errors.items() if o.kind == "host" and m)
    tariffs_failed = [m for o, msgs in errors.items() if o.kind == "tariff" for m in msgs]
    if hosts_failed:
        problems.append(f"хостів з помилками синхронізації: {hosts_failed}")
    problems.extend(f"профіль швидкості: {m}" for m in tariffs_failed)
    problems.extend(f"порядок mangle: {o.error}" for o in ops if o.action == "move" and o.error)
    if problems:
        return "partial", "; ".join(dict.fromkeys(problems))
    return "ok", None


def _retry_jobs(db: Session, snap: Snapshot, now: datetime) -> None:
    pending = db.scalars(
        select(SyncJob).where(
            SyncJob.router_id == snap.router.id, SyncJob.id <= (snap.max_job_id or 0)
        )
    )
    cfg = load_sync(db)
    for job in pending:
        job.attempts += 1
        job.run_after = now + jobs.backoff(job.attempts, cfg)


@contextmanager
def router_lock(engine: Engine, router_id: int) -> Iterator[bool]:
    """Один роутер синхронізує лише один процес (advisory lock у PostgreSQL)."""
    if engine.dialect.name != "postgresql":
        yield True
        return
    with engine.connect() as conn:
        got = bool(
            conn.scalar(
                text("SELECT pg_try_advisory_lock(:ns, :rid)"),
                {"ns": _LOCK_NAMESPACE, "rid": router_id},
            )
        )
        try:
            yield got
        finally:
            if got:
                conn.execute(
                    text("SELECT pg_advisory_unlock(:ns, :rid)"),
                    {"ns": _LOCK_NAMESPACE, "rid": router_id},
                )
                conn.commit()


def sync_due(
    session_factory: sessionmaker[Session],
    box: SecretBox,
    client_factory: ClientFactory,
    now: datetime | None = None,
) -> list[RunResult]:
    """Крок worker: синхронізує всі роутери, які пора синхронізувати."""
    with session_factory() as db:
        router_ids = jobs.due_router_ids(db, now or datetime.now(UTC))
        engine = db.get_bind()
    results: list[RunResult] = []
    for rid in router_ids:
        if not isinstance(engine, Engine):
            raise TypeError("очікується Engine")
        with router_lock(engine, rid) as acquired:
            if not acquired:
                continue
            result = sync_router(session_factory, rid, box, client_factory, now)
            if result is not None:
                results.append(result)
    return results
