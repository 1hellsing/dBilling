"""Пошук і перегляд журналу подій."""

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from dbilling.models import AuditEvent

PAGE_SIZE = 50

ACTION_LABELS = {
    "auth.login": "Вхід",
    "auth.login_failed": "Невдала спроба входу",
    "auth.logout": "Вихід",
    "auth.session_expired": "Сесія завершилась (12 год)",
    "auth.session_revoked": "Сесію завершено адміністратором",
    "role_mapping.create": "Додано групу AD",
    "role_mapping.delete": "Видалено групу AD",
    "settings.update": "Змінено налаштування",
    "audit.purged": "Очищено старий журнал",
    "logging.test": "Тест відправки логів",
    "host.create": "Додано хост",
    "host.update": "Змінено хост",
    "host.enable": "Хост увімкнено",
    "host.disable": "Хост вимкнено",
    "host.delete": "Хост перенесено в архів",
    "host.restore": "Хост відновлено з архіву",
    "host.purge": "Хост видалено остаточно",
    "host.force_overwrite": "Примусовий перезапис на роутері",
    "mismatch.delete": "Невідповідність прибрано з роутера",
    "sync.applied": "Зміни застосовано на роутері",
    "drift.corrected": "Виправлено розбіжність на роутері",
    "sync.error": "Помилка синхронізації",
    "sync.restored": "Синхронізація відновилась",
    "sync.requested": "Запит синхронізації",
    "schedule.create": "Заплановано дію",
    "schedule.cancel": "Заплановану дію скасовано",
    "schedule.execute": "Заплановану дію виконано",
}

REASON_LABELS = {
    "invalid_credentials": "невірний логін або пароль",
    "no_role": "немає ролі",
    "rate_limited": "забагато спроб",
    "directory_unavailable": "AD недоступний",
}


@dataclass(frozen=True)
class AuditFilter:
    actor: str = ""
    action: str = ""
    object_type: str = ""
    object_id: str = ""
    result: str = ""
    q: str = ""
    date_from: date | None = None
    date_to: date | None = None

    def as_params(self) -> dict[str, str]:
        params = {
            "actor": self.actor,
            "action": self.action,
            "object_type": self.object_type,
            "object_id": self.object_id,
            "result": self.result,
            "q": self.q,
            "date_from": self.date_from.isoformat() if self.date_from else "",
            "date_to": self.date_to.isoformat() if self.date_to else "",
        }
        return {k: v for k, v in params.items() if v}


@dataclass(frozen=True)
class AuditPage:
    events: list[AuditEvent]
    total: int
    page: int
    pages: int


@dataclass(frozen=True)
class DiffRow:
    key: str
    old: Any
    new: Any
    changed: bool


def parse_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _apply(stmt: Select[Any], f: AuditFilter, tz: ZoneInfo) -> Select[Any]:
    if f.actor:
        stmt = stmt.where(AuditEvent.actor.ilike(_like(f.actor), escape="\\"))
    if f.action:
        stmt = stmt.where(AuditEvent.action == f.action)
    if f.object_type:
        stmt = stmt.where(AuditEvent.object_type == f.object_type)
    if f.object_id:
        stmt = stmt.where(AuditEvent.object_id == f.object_id)
    if f.result in ("ok", "error"):
        stmt = stmt.where(AuditEvent.result == f.result)
    if f.date_from:
        stmt = stmt.where(AuditEvent.ts >= datetime.combine(f.date_from, time.min, tz))
    if f.date_to:
        end = datetime.combine(f.date_to + timedelta(days=1), time.min, tz)
        stmt = stmt.where(AuditEvent.ts < end)
    if f.q:
        pattern = _like(f.q)
        stmt = stmt.where(
            or_(
                AuditEvent.actor.ilike(pattern, escape="\\"),
                AuditEvent.actor_ip.ilike(pattern, escape="\\"),
                AuditEvent.action.ilike(pattern, escape="\\"),
                AuditEvent.object_id.ilike(pattern, escape="\\"),
                AuditEvent.object_label.ilike(pattern, escape="\\"),
                AuditEvent.error.ilike(pattern, escape="\\"),
            )
        )
    return stmt


def search(db: Session, f: AuditFilter, tz: ZoneInfo, page: int = 1) -> AuditPage:
    total = db.scalar(_apply(select(func.count()).select_from(AuditEvent), f, tz)) or 0
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), pages)
    stmt = (
        _apply(select(AuditEvent), f, tz)
        .order_by(AuditEvent.ts.desc(), AuditEvent.id.desc())
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
    )
    return AuditPage(events=list(db.scalars(stmt)), total=total, page=page, pages=pages)


def distinct_values(db: Session, column: Any) -> list[str]:
    stmt = select(column).where(column.is_not(None)).distinct().order_by(column)
    return [str(v) for v in db.scalars(stmt)]


def diff(before: dict[str, Any] | None, after: dict[str, Any] | None) -> list[DiffRow]:
    before = before or {}
    after = after or {}
    keys = list(dict.fromkeys([*before.keys(), *after.keys()]))
    return [
        DiffRow(
            key=k,
            old=before.get(k),
            new=after.get(k),
            changed=before.get(k) != after.get(k),
        )
        for k in keys
    ]


def pretty(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, indent=2, default=str, sort_keys=True)
