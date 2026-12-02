"""Налаштування звернень до роутерів MikroTik. Лише для адміністраторів."""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from pydantic import ValidationError
from starlette.responses import Response

from dbilling.settings_store import SyncConfig, load_sync, save_sync
from dbilling.web.deps import AdminDep, DbDep, client_ip, verify_csrf
from dbilling.web.templating import render

router = APIRouter(prefix="/settings")

FIELD_LABELS = {
    "full_check_sec": "Повна перевірка роутерів",
    "retry_min_sec": "Перший повтор після помилки",
    "retry_max_sec": "Найдовший інтервал повторів",
    "timeout_sec": "Таймаут відповіді роутера",
}


def _errors(exc: ValidationError) -> list[str]:
    messages: list[str] = []
    for err in exc.errors():
        loc = [str(p) for p in err.get("loc", ())]
        if loc and loc[0] in FIELD_LABELS:
            messages.append(f"{FIELD_LABELS[loc[0]]}: {_range_hint(loc[0])}")
        else:
            messages.append(str(err.get("msg", "")).removeprefix("Value error, "))
    return messages


def _range_hint(name: str) -> str:
    field = SyncConfig.model_fields[name]
    bounds = {type(m).__name__: m for m in field.metadata}
    low = getattr(bounds.get("Ge"), "ge", None)
    high = getattr(bounds.get("Le"), "le", None)
    return f"ціле число секунд від {low} до {high}"


def _page(
    request: Request,
    values: dict[str, Any],
    *,
    errors: list[str] | None = None,
    saved: bool = False,
    status_code: int = 200,
) -> Response:
    return render(
        request,
        "settings_sync.html",
        {"v": values, "errors": errors or [], "saved": saved, "defaults": SyncConfig()},
        status_code=status_code,
    )


@router.get("/sync")
def sync_page(request: Request, db: DbDep, user: AdminDep, saved: int = 0) -> Response:
    return _page(request, load_sync(db).model_dump(), saved=bool(saved))


@router.post("/sync")
async def sync_submit(request: Request, db: DbDep, user: AdminDep) -> Response:
    form = await request.form()
    verify_csrf(user, str(form.get("csrf_token", "")))
    values = {k: str(v).strip() for k, v in form.items() if k in SyncConfig.model_fields}
    try:
        cfg = SyncConfig.model_validate(values)
    except ValidationError as exc:
        return _page(request, values, errors=_errors(exc), status_code=400)
    save_sync(db, cfg, actor=user.username, actor_role=user.role, actor_ip=client_ip(request))
    return RedirectResponse("/settings/sync?saved=1", status_code=303)
