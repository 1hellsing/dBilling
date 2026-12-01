from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from dbilling import audit


class ValidationFailed(Exception):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass(frozen=True)
class Actor:
    username: str
    role: str | None
    ip: str | None


def _json_safe(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    return value


def snapshot(obj: Any, exclude: tuple[str, ...] = ()) -> dict[str, Any]:
    """Значення колонок об'єкта для журналу (без зв'язків і виключених полів)."""
    mapper = inspect(obj).mapper
    return {
        attr.key: _json_safe(getattr(obj, attr.key))
        for attr in mapper.column_attrs
        if attr.key not in exclude
    }


def only_changed(
    before: dict[str, Any], after: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    keys = [k for k in after if before.get(k) != after.get(k)]
    return {k: before.get(k) for k in keys}, {k: after[k] for k in keys}


def record(
    db: Session,
    actor: Actor,
    action: str,
    object_type: str,
    object_id: int | str | None,
    label: str | None,
    *,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    details: dict[str, Any] | None = None,
    result: str = "ok",
    error: str | None = None,
) -> None:
    audit.record(
        db,
        actor=actor.username,
        actor_role=actor.role,
        actor_ip=actor.ip,
        action=action,
        object_type=object_type,
        object_id=object_id,
        object_label=label,
        before=before,
        after=after,
        details=details,
        result=result,
        error=error,
    )


def pydantic_errors(exc: ValidationError, labels: dict[str, str]) -> list[str]:
    """Повідомлення pydantic → зрозумілі українською."""
    messages: list[str] = []
    for err in exc.errors():
        loc = [str(p) for p in err.get("loc", ())]
        field = loc[0] if loc else ""
        msg = str(err.get("msg", ""))
        if msg.startswith("Value error, "):
            text = msg.removeprefix("Value error, ")
            messages.append(f"{labels[field]}: {text}" if field in labels else text)
        elif field in labels:
            messages.append(f"{labels[field]}: некоректне значення")
        else:
            messages.append(msg)
    return messages


def require_name(value: str, label: str, max_len: int) -> str:
    value = value.strip()
    if not value:
        raise ValueError(f"{label}: не може бути порожнім")
    if len(value) > max_len:
        raise ValueError(f"{label}: не довше {max_len} символів")
    return value
