"""Профілі швидкості."""

from collections.abc import Sequence
from typing import Any, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from dbilling.catalog.common import (
    Actor,
    ValidationFailed,
    only_changed,
    pydantic_errors,
    record,
    snapshot,
)
from dbilling.hosts import refs
from dbilling.models import Host, ScheduledAction, Tariff
from dbilling.rates import format_rate, parse_rate
from dbilling.sync.jobs import mark_hosts_pending

LIST_NAME_PATTERN = r"^[A-Za-z0-9_.\-]{1,63}$"

RATE_FIELDS = (
    "rate_down",
    "rate_up",
    "limit_at_down",
    "limit_at_up",
    "burst_limit_down",
    "burst_limit_up",
    "burst_threshold_down",
    "burst_threshold_up",
    "total_limit_down",
    "total_limit_up",
)

LABELS = {
    "name": "Назва",
    "rate_down": "Швидкість до користувача",
    "rate_up": "Швидкість від користувача",
    "limit_at_down": "Гарантована до",
    "limit_at_up": "Гарантована від",
    "burst_limit_down": "Burst до",
    "burst_limit_up": "Burst від",
    "burst_threshold_down": "Поріг burst до",
    "burst_threshold_up": "Поріг burst від",
    "burst_time_sec": "Час burst",
    "priority": "Пріоритет",
    "address_list_name": "Address-list (PCQ)",
    "total_limit_down": "Сумарно на тариф до",
    "total_limit_up": "Сумарно на тариф від",
}


class TariffForm(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")

    name: str = Field(min_length=1, max_length=64)
    rate_down: int
    rate_up: int
    limit_at_down: int = 0
    limit_at_up: int = 0
    burst_limit_down: int = 0
    burst_limit_up: int = 0
    burst_threshold_down: int = 0
    burst_threshold_up: int = 0
    burst_time_sec: int = Field(default=0, ge=0, le=3600)
    priority: int = Field(default=8, ge=1, le=8)
    address_list_name: str = Field(pattern=LIST_NAME_PATTERN)
    total_limit_down: int = 0
    total_limit_up: int = 0
    notes: str = ""

    @field_validator(*RATE_FIELDS, mode="before")
    @classmethod
    def _parse_rate(cls, value: Any) -> int:
        if isinstance(value, int):
            return value
        text = str(value or "").strip()
        return parse_rate(text) if text else 0

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        errors: list[str] = []
        for d in ("down", "up"):
            rate = getattr(self, f"rate_{d}")
            if rate <= 0:
                errors.append(f"{LABELS[f'rate_{d}']}: має бути більше 0")
                continue
            if getattr(self, f"limit_at_{d}") > rate:
                errors.append(f"{LABELS[f'limit_at_{d}']}: не може перевищувати основну швидкість")
            burst = getattr(self, f"burst_limit_{d}")
            if burst:
                if burst <= rate:
                    errors.append(f"{LABELS[f'burst_limit_{d}']}: має бути більше основної")
                threshold = getattr(self, f"burst_threshold_{d}")
                if not threshold or threshold > rate:
                    errors.append(f"{LABELS[f'burst_threshold_{d}']}: від 1 до основної швидкості")
        if (self.burst_limit_down or self.burst_limit_up) and not self.burst_time_sec:
            errors.append(f"{LABELS['burst_time_sec']}: потрібен, якщо задано burst")
        if errors:
            raise ValueError("; ".join(errors))
        return self


def form_values(t: Tariff | None) -> dict[str, Any]:
    """Значення для полів форми (швидкості — у форматі 100M)."""
    if t is None:
        return {"priority": 8, "burst_time_sec": 0}
    values = snapshot(t)
    for f in RATE_FIELDS:
        values[f] = format_rate(values[f]) if values[f] else ""
    return values


def list_tariffs(db: Session) -> Sequence[Tariff]:
    return db.scalars(select(Tariff).order_by(Tariff.rate_down, Tariff.name)).all()


def _parse(data: dict[str, Any]) -> TariffForm:
    try:
        return TariffForm.model_validate(data)
    except ValidationError as exc:
        raise ValidationFailed(pydantic_errors(exc, LABELS)) from exc


def _check_unique(db: Session, form: TariffForm, exclude_id: int | None) -> None:
    errors = []
    q = select(Tariff.id).where(Tariff.name == form.name)
    if exclude_id is not None:
        q = q.where(Tariff.id != exclude_id)
    if db.scalar(q) is not None:
        errors.append(f"профіль «{form.name}» вже існує")
    q = select(Tariff.id).where(Tariff.address_list_name == form.address_list_name)
    if exclude_id is not None:
        q = q.where(Tariff.id != exclude_id)
    if db.scalar(q) is not None:
        errors.append(f"address-list «{form.address_list_name}» вже використовується")
    if errors:
        raise ValidationFailed(errors)


def create_tariff(db: Session, actor: Actor, data: dict[str, Any]) -> Tariff:
    form = _parse(data)
    _check_unique(db, form, None)
    t = Tariff(**form.model_dump())
    db.add(t)
    db.flush()
    record(db, actor, "tariff.create", "tariff", t.id, t.name, after=snapshot(t))
    db.commit()
    return t


def update_tariff(db: Session, actor: Actor, tariff_id: int, data: dict[str, Any]) -> Tariff:
    t = db.get(Tariff, tariff_id)
    if t is None:
        raise ValidationFailed(["профіль не знайдено"])
    form = _parse(data)
    _check_unique(db, form, t.id)
    before = snapshot(t)
    for key, value in form.model_dump().items():
        setattr(t, key, value)
    old, new = only_changed(before, snapshot(t))
    if new:
        record(db, actor, "tariff.update", "tariff", t.id, t.name, before=old, after=new)
        if "name" in new:
            refs.reindex(db, Host.tariff_id == t.id)
        if set(new) - {"notes"}:
            mark_hosts_pending(db, Host.tariff_id == t.id, "tariff", actor.username, tariff_id=t.id)
    db.commit()
    return t


def delete_tariff(db: Session, actor: Actor, tariff_id: int) -> None:
    t = db.get(Tariff, tariff_id)
    if t is None:
        raise ValidationFailed(["профіль не знайдено"])
    refs.ensure_unused(db, Host.tariff_id == t.id)
    pending = db.scalar(
        select(ScheduledAction.id).where(
            ScheduledAction.tariff_id == t.id, ScheduledAction.status == "pending"
        )
    )
    if pending is not None:
        raise ValidationFailed(
            ["неможливо видалити: на цей профіль заплановано зміну швидкості — спершу скасуйте її"]
        )
    record(db, actor, "tariff.delete", "tariff", t.id, t.name, before=snapshot(t))
    db.delete(t)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise ValidationFailed(["неможливо видалити: профіль призначено хостам"]) from exc
