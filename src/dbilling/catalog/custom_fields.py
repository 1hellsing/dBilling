"""Додаткові поля хостів (налаштовуються в UI)."""

from collections.abc import Sequence
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import select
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
from dbilling.models import CustomField

TYPE_LABELS = {
    "text": "Текст",
    "number": "Число",
    "date": "Дата",
    "select": "Список",
    "bool": "Так/ні",
}

LABELS = {
    "key": "Ключ",
    "label": "Назва",
    "type": "Тип",
    "options": "Варіанти",
    "sort_order": "Порядок",
}


class CustomFieldForm(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")

    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,31}$")
    label: str = Field(min_length=1, max_length=128)
    type: Literal["text", "number", "date", "select", "bool"]
    options: list[str] = Field(default_factory=list)
    required: bool = False
    searchable: bool = True
    sort_order: int = Field(default=0, ge=-1000, le=1000)

    @field_validator("options", mode="before")
    @classmethod
    def _split_options(cls, value: Any) -> list[str]:
        if isinstance(value, list):
            items = [str(v) for v in value]
        else:
            items = str(value or "").splitlines()
        cleaned = [i.strip()[:128] for i in items if i.strip()]
        return list(dict.fromkeys(cleaned))

    @model_validator(mode="after")
    def _options_for_select(self) -> Self:
        if self.type == "select" and not self.options:
            raise ValueError("для типу «Список» вкажіть хоча б один варіант")
        if self.type != "select" and self.options:
            object.__setattr__(self, "options", [])
        return self


def list_fields(db: Session, active_only: bool = False) -> Sequence[CustomField]:
    stmt = select(CustomField).order_by(CustomField.sort_order, CustomField.label)
    if active_only:
        stmt = stmt.where(CustomField.active.is_(True))
    return db.scalars(stmt).all()


def _parse(data: dict[str, Any]) -> CustomFieldForm:
    try:
        return CustomFieldForm.model_validate(data)
    except ValidationError as exc:
        raise ValidationFailed(pydantic_errors(exc, LABELS)) from exc


def create_field(db: Session, actor: Actor, data: dict[str, Any]) -> CustomField:
    form = _parse(data)
    if db.scalar(select(CustomField.id).where(CustomField.key == form.key)) is not None:
        raise ValidationFailed([f"поле з ключем «{form.key}» вже існує"])
    field = CustomField(**form.model_dump(), active=True)
    db.add(field)
    db.flush()
    record(db, actor, "custom_field.create", "custom_field", field.id, field.label,
           after=snapshot(field))  # fmt: skip
    db.commit()
    return field


def update_field(db: Session, actor: Actor, field_id: int, data: dict[str, Any]) -> CustomField:
    field = db.get(CustomField, field_id)
    if field is None:
        raise ValidationFailed(["поле не знайдено"])
    # Ключ і тип незмінні: від них залежать уже збережені значення в хостах.
    form = _parse({**data, "key": field.key, "type": field.type})
    before = snapshot(field)
    field.label = form.label
    field.options = form.options
    field.required = form.required
    field.searchable = form.searchable
    field.sort_order = form.sort_order
    old, new = only_changed(before, snapshot(field))
    if new:
        record(db, actor, "custom_field.update", "custom_field", field.id, field.label,
               before=old, after=new)  # fmt: skip
        if "searchable" in new:
            refs.reindex(db)
    db.commit()
    return field


def set_active(db: Session, actor: Actor, field_id: int, active: bool) -> CustomField:
    field = db.get(CustomField, field_id)
    if field is None:
        raise ValidationFailed(["поле не знайдено"])
    if field.active != active:
        field.active = active
        action = "custom_field.activate" if active else "custom_field.deactivate"
        record(db, actor, action, "custom_field", field.id, field.label,
               before={"active": not active}, after={"active": active})  # fmt: skip
        refs.reindex(db)
        db.commit()
    return field
