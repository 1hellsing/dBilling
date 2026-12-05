"""Зв'язки хостів із довідниками: пошуковий рядок і заборона видалення використаного."""

from collections.abc import Sequence
from typing import Any

from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session, joinedload

from dbilling.catalog.common import ValidationFailed
from dbilling.hosts.values import build_search_text, display_custom, mac_variants
from dbilling.models import CustomField, Floor, Host, Room


def location_label(room: Room) -> str:
    return f"{room.floor.building.name} / {room.floor.name} / {room.name}"


def searchable_fields(db: Session) -> Sequence[CustomField]:
    stmt = select(CustomField).where(CustomField.active.is_(True), CustomField.searchable.is_(True))
    return db.scalars(stmt).all()


def search_text_for(h: Host, fields: Sequence[CustomField]) -> str:
    custom = [display_custom(f, h.custom.get(f.key)) for f in fields if f.type != "bool"]
    return build_search_text(
        [
            h.hostname,
            h.ip,
            *mac_variants(h.mac),
            h.owner_name,
            h.notes,
            h.room.floor.building.name,
            h.room.floor.name,
            h.room.name,
            h.tariff.name if h.tariff else "",
            h.isp.name if h.isp else "",
            *custom,
        ]
    )


def reindex(db: Session, *where: ColumnElement[bool]) -> int:
    """Перераховує пошуковий рядок хостів (після перейменування в довідниках)."""
    fields = searchable_fields(db)
    stmt = select(Host).options(
        joinedload(Host.room).joinedload(Room.floor).joinedload(Floor.building),
        joinedload(Host.tariff),
        joinedload(Host.isp),
    )
    if where:
        stmt = stmt.where(*where)
    count = 0
    for h in db.scalars(stmt).unique():
        text = search_text_for(h, fields)
        if h.search_text != text:
            h.search_text = text
            count += 1
    return count


def usage_error(db: Session, *where: ColumnElement[bool]) -> str | None:
    """Пояснення, чому об'єкт не можна видалити, або None, якщо хостів немає."""
    row = db.execute(
        select(func.count(), func.count(Host.deleted_at)).select_from(Host).where(*where)
    ).one()
    total, archived = int(row[0]), int(row[1])
    if not total:
        return None
    message = f"неможливо видалити: прив'язано хостів — {total}"
    if archived:
        message += (
            f" (з них в архіві — {archived}; архівний хост можна видалити остаточно з його картки)"
        )
    return message


def ensure_unused(db: Session, *where: ColumnElement[bool]) -> None:
    message = usage_error(db, *where)
    if message:
        raise ValidationFailed([message])


def active_counts(db: Session, column: Any) -> dict[int, int]:
    """Кількість неархівних хостів за значенням колонки (room_id, tariff_id, ...)."""
    stmt = (
        select(column, func.count())
        .select_from(Host)
        .where(Host.deleted_at.is_(None))
        .group_by(column)
    )
    return {int(k): int(v) for k, v in db.execute(stmt) if k is not None}
