"""Заплановані дії (увімкнути, вимкнути, змінити швидкість): створення, скасування, виконання.

Час із форми — місцевий (часовий пояс із налаштувань), у БД — UTC.
Виконання логується від імені `scheduler` з посиланням на автора дії.
"""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, sessionmaker

from dbilling.catalog.common import Actor, ValidationFailed, record
from dbilling.hosts import service
from dbilling.models import Host, ScheduledAction, Tariff

log = logging.getLogger(__name__)

SCHEDULER = Actor(username="scheduler", role=None, ip=None)

ACTION_LABELS = {
    "disable": "Вимкнути",
    "enable": "Увімкнути",
    "set_tariff": "Змінити швидкість",
}
STATUS_LABELS = {
    "pending": "очікує",
    "done": "виконано",
    "cancelled": "скасовано",
    "failed": "помилка",
}
UNITS = {"min": ("хв", 60), "hour": ("год", 3600), "day": ("дн", 86400)}
MAX_AHEAD = timedelta(days=5 * 366)
PAGE_SIZE = 50


@dataclass(frozen=True)
class ScheduleForm:
    action: str
    run_at: datetime  # UTC
    note: str
    tariff_id: int | None = None  # для set_tariff


def parse_form(data: dict[str, Any], tz: ZoneInfo, now: datetime) -> ScheduleForm:
    """Дата й час («о …») або відносний час («через N хв/год/днів») — щось одне."""
    errors: list[str] = []
    action = str(data.get("action", ""))
    tariff_id: int | None = None
    if action not in ACTION_LABELS:
        errors.append("оберіть дію")
    elif action == "set_tariff":
        text = str(data.get("tariff_id", "")).strip()
        if text.isdigit():
            tariff_id = int(text)
        else:
            errors.append("оберіть новий профіль швидкості")
    at_text = str(data.get("run_at", "")).strip()
    after_text = str(data.get("after_value", "")).strip()
    unit = str(data.get("after_unit", "hour"))
    note = str(data.get("note", "")).strip()
    if len(note) > 255:
        errors.append("примітка: не довше 255 символів")
    run_at: datetime | None = None
    if at_text and after_text:
        errors.append("вкажіть або дату й час, або через скільки — щось одне")
    elif at_text:
        try:
            local = datetime.fromisoformat(at_text)
        except ValueError:
            errors.append("некоректні дата й час")
        else:
            run_at = (local if local.tzinfo else local.replace(tzinfo=tz)).astimezone(UTC)
    elif after_text:
        if not after_text.isdigit() or int(after_text) == 0 or unit not in UNITS:
            errors.append("«через»: ціле число хвилин, годин чи днів більше нуля")
        else:
            seconds = int(after_text) * UNITS[unit][1]
            if seconds > MAX_AHEAD.total_seconds():
                errors.append("не далі ніж на 5 років уперед")
            else:
                run_at = now + timedelta(seconds=seconds)
    else:
        errors.append("вкажіть дату й час або через скільки виконати дію")
    if run_at is not None and not errors:
        if run_at <= now:
            errors.append("час уже минув — вкажіть час у майбутньому")
        elif run_at - now > MAX_AHEAD:
            errors.append("не далі ніж на 5 років уперед")
    if errors or run_at is None:
        raise ValidationFailed(errors)
    return ScheduleForm(
        action=action, run_at=run_at.replace(microsecond=0), note=note, tariff_id=tariff_id
    )


def _details(a: ScheduledAction, **extra: Any) -> dict[str, Any]:
    return {
        "schedule_id": a.id,
        "action": a.action,
        "run_at": a.run_at.isoformat(),
        "scheduled_by": a.created_by,
        **({"tariff": a.tariff.name} if a.tariff else {}),
        **({"note": a.note} if a.note else {}),
        **extra,
    }


def create(db: Session, actor: Actor, host_id: int, form: ScheduleForm) -> ScheduledAction:
    h = service.get_host(db, host_id)
    if h.archived:
        raise ValidationFailed(["хост в архіві — спершу відновіть його"])
    tariff = None
    if form.action == "set_tariff":
        tariff = db.get(Tariff, form.tariff_id) if form.tariff_id else None
        if tariff is None:
            raise ValidationFailed(["профіль швидкості не знайдено"])
    a = ScheduledAction(
        host_id=h.id,
        action=form.action,
        tariff=tariff,
        run_at=form.run_at,
        note=form.note,
        status="pending",
        created_by=actor.username,
        created_at=datetime.now(UTC),
    )
    db.add(a)
    db.flush()
    record(db, actor, "schedule.create", "host", h.id, h.hostname, details=_details(a))
    db.commit()
    return a


def cancel(db: Session, actor: Actor, action_id: int) -> ScheduledAction:
    a = db.get(ScheduledAction, action_id)
    if a is None:
        raise ValidationFailed(["заплановану дію не знайдено"])
    if a.status != "pending":
        raise ValidationFailed([f"дію вже {STATUS_LABELS[a.status]}, скасувати не можна"])
    _finish(a, "cancelled", actor.username, "скасовано вручну")
    record(db, actor, "schedule.cancel", "host", a.host_id, a.host.hostname, details=_details(a))
    db.commit()
    return a


def _finish(a: ScheduledAction, status: str, by: str, outcome: str) -> None:
    a.status = status
    a.executed_at = datetime.now(UTC)
    a.executed_by = by
    a.outcome = outcome


def pending_for_host(db: Session, host_id: int) -> list[ScheduledAction]:
    stmt = (
        select(ScheduledAction)
        .where(ScheduledAction.host_id == host_id, ScheduledAction.status == "pending")
        .order_by(ScheduledAction.run_at, ScheduledAction.id)
    )
    return list(db.scalars(stmt))


def hosts_with_pending(db: Session, host_ids: list[int]) -> set[int]:
    if not host_ids:
        return set()
    stmt = select(ScheduledAction.host_id).where(
        ScheduledAction.host_id.in_(host_ids), ScheduledAction.status == "pending"
    )
    return set(db.scalars(stmt))


@dataclass(frozen=True)
class SchedulePage:
    actions: list[ScheduledAction]
    total: int
    page: int
    pages: int


def search(db: Session, status: str, host_id: int | None = None, page: int = 1) -> SchedulePage:
    """Загальний список: очікувані — найближчі першими, решта — найновіші першими."""
    base = select(ScheduledAction)
    if status in STATUS_LABELS:
        base = base.where(ScheduledAction.status == status)
    if host_id is not None:
        base = base.where(ScheduledAction.host_id == host_id)
    total = db.scalar(select(func.count()).select_from(base.subquery())) or 0
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), pages)
    if status == "pending":
        order = (ScheduledAction.run_at.asc(), ScheduledAction.id.asc())
    else:
        order = (ScheduledAction.run_at.desc(), ScheduledAction.id.desc())
    stmt = (
        base.options(joinedload(ScheduledAction.host))
        .order_by(*order)
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
    )
    return SchedulePage(list(db.scalars(stmt)), total, page, pages)


# --- виконання (worker) ---


def _execute(db: Session, a: ScheduledAction) -> None:
    h: Host = a.host
    target = a.action == "enable"
    if h.archived:
        _finish(a, "cancelled", SCHEDULER.username, "хост в архіві")
        record(db, SCHEDULER, "schedule.cancel", "host", h.id, h.hostname,
               details=_details(a, reason="хост в архіві"))  # fmt: skip
        db.commit()
    elif a.action == "set_tariff":
        _execute_tariff(db, a, h)
    elif h.enabled == target:
        state = "увімкнений" if target else "вимкнений"
        _finish(a, "done", SCHEDULER.username, f"без змін: хост уже {state}")
        record(db, SCHEDULER, "schedule.execute", "host", h.id, h.hostname,
               details=_details(a, changed=False))  # fmt: skip
        db.commit()
    else:
        _finish(a, "done", SCHEDULER.username, "Хост увімкнено" if target else "Хост вимкнено")
        # set_enabled пише host.enable / host.disable і комітить разом зі статусом дії.
        service.set_enabled(db, SCHEDULER, h.id, target, extra=_details(a))


def _execute_tariff(db: Session, a: ScheduledAction, h: Host) -> None:
    if a.tariff is None:
        error = "профіль швидкості видалено"
        _finish(a, "failed", SCHEDULER.username, error)
        record(db, SCHEDULER, "schedule.execute", "host", h.id, h.hostname,
               details=_details(a), result="error", error=error)  # fmt: skip
        db.commit()
        return
    name = a.tariff.name
    # set_tariff пише host.update; статус дії комітиться в тій самій транзакції.
    changed = service.set_tariff(db, SCHEDULER, h.id, a.tariff.id, extra=_details(a))
    if changed:
        _finish(a, "done", SCHEDULER.username, f"Профіль швидкості змінено на «{name}»")
    else:
        _finish(a, "done", SCHEDULER.username, f"без змін: у хоста вже профіль «{name}»")
        record(db, SCHEDULER, "schedule.execute", "host", h.id, h.hostname,
               details=_details(a, changed=False))  # fmt: skip
    db.commit()


def run_due(session_factory: sessionmaker[Session], now: datetime | None = None) -> int:
    """Крок worker: виконує дії, час яких настав. Повертає кількість оброблених."""
    now = now or datetime.now(UTC)
    with session_factory() as db:
        due = list(
            db.scalars(
                select(ScheduledAction.id)
                .where(ScheduledAction.status == "pending", ScheduledAction.run_at <= now)
                .order_by(ScheduledAction.run_at, ScheduledAction.id)
            )
        )
    done = 0
    for action_id in due:
        with session_factory() as db:
            a = db.scalar(
                select(ScheduledAction)
                .where(ScheduledAction.id == action_id, ScheduledAction.status == "pending")
                .with_for_update(skip_locked=True)
            )
            if a is None:
                continue
            try:
                _execute(db, a)
            except Exception as exc:
                db.rollback()
                log.exception("Помилка запланованої дії", extra={"ctx": {"schedule_id": action_id}})
                _fail(session_factory, action_id, f"{type(exc).__name__}: {exc}")
            done += 1
    return done


def _fail(session_factory: sessionmaker[Session], action_id: int, error: str) -> None:
    with session_factory() as db:
        a = db.get(ScheduledAction, action_id)
        if a is None or a.status != "pending":
            return
        _finish(a, "failed", SCHEDULER.username, error)
        record(db, SCHEDULER, "schedule.execute", "host", a.host_id, a.host.hostname,
               details=_details(a), result="error", error=error)  # fmt: skip
        db.commit()
