"""Будівля → Поверх → Кабінет."""

from collections.abc import Sequence

from sqlalchemy import ColumnElement, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from dbilling.catalog.common import (
    Actor,
    ValidationFailed,
    only_changed,
    record,
    require_name,
    snapshot,
)
from dbilling.hosts import refs
from dbilling.models import Building, Floor, Host, Room

IN_USE = "неможливо видалити: є прив'язані хости"


def _building_hosts(building_id: int) -> ColumnElement[bool]:
    rooms = select(Room.id).join(Room.floor).where(Floor.building_id == building_id)
    return Host.room_id.in_(rooms)


def _floor_hosts(floor_id: int) -> ColumnElement[bool]:
    return Host.room_id.in_(select(Room.id).where(Room.floor_id == floor_id))


def list_buildings(db: Session) -> Sequence[Building]:
    stmt = (
        select(Building)
        .options(selectinload(Building.floors).selectinload(Floor.rooms))
        .order_by(Building.name)
    )
    return db.scalars(stmt).all()


def _name(value: str, label: str, max_len: int) -> str:
    try:
        return require_name(value, label, max_len)
    except ValueError as exc:
        raise ValidationFailed([str(exc)]) from exc


def _get[T](db: Session, model: type[T], obj_id: int, what: str) -> T:
    obj = db.get(model, obj_id)
    if obj is None:
        raise ValidationFailed([f"{what} не знайдено"])
    return obj


def _commit_or(db: Session, message: str) -> None:
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValidationFailed([message]) from exc


def building_label(b: Building) -> str:
    return b.name


def floor_label(f: Floor) -> str:
    return f"{f.building.name} / {f.name}"


def room_label(r: Room) -> str:
    return f"{r.floor.building.name} / {r.floor.name} / {r.name}"


# --- Будівлі ---


def create_building(db: Session, actor: Actor, *, name: str, address: str, notes: str) -> Building:
    name = _name(name, "Назва будівлі", 255)
    if db.scalar(select(Building.id).where(Building.name == name)) is not None:
        raise ValidationFailed([f"будівля «{name}» вже існує"])
    b = Building(name=name, address=address.strip()[:255], notes=notes.strip())
    db.add(b)
    db.flush()
    record(db, actor, "building.create", "building", b.id, b.name, after=snapshot(b))
    _commit_or(db, f"будівля «{name}» вже існує")
    return b


def update_building(
    db: Session, actor: Actor, building_id: int, *, name: str, address: str, notes: str
) -> Building:
    b = _get(db, Building, building_id, "будівлю")
    name = _name(name, "Назва будівлі", 255)
    dup = db.scalar(select(Building.id).where(Building.name == name, Building.id != b.id))
    if dup is not None:
        raise ValidationFailed([f"будівля «{name}» вже існує"])
    before = snapshot(b)
    b.name, b.address, b.notes = name, address.strip()[:255], notes.strip()
    old, new = only_changed(before, snapshot(b))
    if new:
        record(db, actor, "building.update", "building", b.id, b.name, before=old, after=new)
        if "name" in new:
            refs.reindex(db, _building_hosts(b.id))
    _commit_or(db, f"будівля «{name}» вже існує")
    return b


def delete_building(db: Session, actor: Actor, building_id: int) -> None:
    b = _get(db, Building, building_id, "будівлю")
    refs.ensure_unused(db, _building_hosts(b.id))
    record(db, actor, "building.delete", "building", b.id, b.name, before=snapshot(b))
    db.delete(b)
    _commit_or(db, IN_USE)


# --- Поверхи ---


def create_floor(
    db: Session, actor: Actor, *, building_id: int, name: str, sort_order: int
) -> Floor:
    b = _get(db, Building, building_id, "будівлю")
    name = _name(name, "Назва поверху", 64)
    dup = db.scalar(select(Floor.id).where(Floor.building_id == b.id, Floor.name == name))
    if dup is not None:
        raise ValidationFailed([f"поверх «{name}» у цій будівлі вже існує"])
    f = Floor(building_id=b.id, name=name, sort_order=sort_order)
    db.add(f)
    db.flush()
    db.refresh(f)
    record(db, actor, "floor.create", "floor", f.id, floor_label(f), after=snapshot(f))
    _commit_or(db, f"поверх «{name}» у цій будівлі вже існує")
    return f


def update_floor(db: Session, actor: Actor, floor_id: int, *, name: str, sort_order: int) -> Floor:
    f = _get(db, Floor, floor_id, "поверх")
    name = _name(name, "Назва поверху", 64)
    dup = db.scalar(
        select(Floor.id).where(
            Floor.building_id == f.building_id, Floor.name == name, Floor.id != f.id
        )
    )
    if dup is not None:
        raise ValidationFailed([f"поверх «{name}» у цій будівлі вже існує"])
    before = snapshot(f)
    f.name, f.sort_order = name, sort_order
    old, new = only_changed(before, snapshot(f))
    if new:
        record(db, actor, "floor.update", "floor", f.id, floor_label(f), before=old, after=new)
        if "name" in new:
            refs.reindex(db, _floor_hosts(f.id))
    _commit_or(db, f"поверх «{name}» у цій будівлі вже існує")
    return f


def delete_floor(db: Session, actor: Actor, floor_id: int) -> None:
    f = _get(db, Floor, floor_id, "поверх")
    refs.ensure_unused(db, _floor_hosts(f.id))
    record(db, actor, "floor.delete", "floor", f.id, floor_label(f), before=snapshot(f))
    db.delete(f)
    _commit_or(db, IN_USE)


# --- Кабінети ---


def create_room(db: Session, actor: Actor, *, floor_id: int, name: str, notes: str) -> Room:
    f = _get(db, Floor, floor_id, "поверх")
    name = _name(name, "Назва кабінету", 64)
    dup = db.scalar(select(Room.id).where(Room.floor_id == f.id, Room.name == name))
    if dup is not None:
        raise ValidationFailed([f"кабінет «{name}» на цьому поверсі вже існує"])
    r = Room(floor_id=f.id, name=name, notes=notes.strip())
    db.add(r)
    db.flush()
    db.refresh(r)
    record(db, actor, "room.create", "room", r.id, room_label(r), after=snapshot(r))
    _commit_or(db, f"кабінет «{name}» на цьому поверсі вже існує")
    return r


def update_room(db: Session, actor: Actor, room_id: int, *, name: str, notes: str) -> Room:
    r = _get(db, Room, room_id, "кабінет")
    name = _name(name, "Назва кабінету", 64)
    dup = db.scalar(
        select(Room.id).where(Room.floor_id == r.floor_id, Room.name == name, Room.id != r.id)
    )
    if dup is not None:
        raise ValidationFailed([f"кабінет «{name}» на цьому поверсі вже існує"])
    before = snapshot(r)
    r.name, r.notes = name, notes.strip()
    old, new = only_changed(before, snapshot(r))
    if new:
        record(db, actor, "room.update", "room", r.id, room_label(r), before=old, after=new)
        if "name" in new:
            refs.reindex(db, Host.room_id == r.id)
    _commit_or(db, f"кабінет «{name}» на цьому поверсі вже існує")
    return r


def delete_room(db: Session, actor: Actor, room_id: int) -> None:
    r = _get(db, Room, room_id, "кабінет")
    refs.ensure_unused(db, Host.room_id == r.id)
    record(db, actor, "room.delete", "room", r.id, room_label(r), before=snapshot(r))
    db.delete(r)
    _commit_or(db, IN_USE)
