"""Додаткові поля хостів. Перегляд — усім, зміни — адміністраторам."""

import contextlib
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from starlette.responses import Response

from dbilling.catalog import custom_fields as svc
from dbilling.catalog.common import ValidationFailed, snapshot
from dbilling.models import CustomField
from dbilling.web.deps import AdminDep, DbDep, UserDep, actor_of, form_dict, verify_csrf
from dbilling.web.templating import render

router = APIRouter(prefix="/fields")
_CHECKBOXES = ("required", "searchable")


def _form(
    request: Request,
    values: dict[str, Any],
    field: CustomField | None,
    errors: list[str] | None = None,
    status: int = 200,
) -> Response:
    return render(
        request,
        "custom_field_form.html",
        {"v": values, "field": field, "errors": errors or [], "type_labels": svc.TYPE_LABELS},
        status_code=status,
    )


def _values(field: CustomField) -> dict[str, Any]:
    values = snapshot(field)
    values["options"] = "\n".join(field.options or [])
    return values


@router.get("")
def fields_page(request: Request, db: DbDep, user: UserDep) -> Response:
    return render(
        request,
        "custom_fields.html",
        {"fields": svc.list_fields(db), "type_labels": svc.TYPE_LABELS},
    )


@router.get("/new")
def field_new(request: Request, user: AdminDep) -> Response:
    return _form(request, {"type": "text", "searchable": True, "sort_order": 0}, None)


@router.post("/new")
async def field_create(request: Request, db: DbDep, user: AdminDep) -> Response:
    data = await form_dict(request, _CHECKBOXES)
    verify_csrf(user, data.get("csrf_token"))
    try:
        svc.create_field(db, actor_of(request, user), data)
    except ValidationFailed as exc:
        return _form(request, data, None, exc.errors, 400)
    return RedirectResponse("/fields", status_code=303)


@router.get("/{field_id}")
def field_edit(request: Request, db: DbDep, user: AdminDep, field_id: int) -> Response:
    field = db.get(CustomField, field_id)
    if field is None:
        return RedirectResponse("/fields", status_code=303)
    return _form(request, _values(field), field)


@router.post("/{field_id}")
async def field_update(request: Request, db: DbDep, user: AdminDep, field_id: int) -> Response:
    data = await form_dict(request, _CHECKBOXES)
    verify_csrf(user, data.get("csrf_token"))
    try:
        svc.update_field(db, actor_of(request, user), field_id, data)
    except ValidationFailed as exc:
        field = db.get(CustomField, field_id)
        values = {**(_values(field) if field else {}), **data}
        return _form(request, values, field, exc.errors, 400)
    return RedirectResponse("/fields", status_code=303)


@router.post("/{field_id}/active")
async def field_toggle(request: Request, db: DbDep, user: AdminDep, field_id: int) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    with contextlib.suppress(ValidationFailed):  # поле вже видалене — просто повертаємось
        svc.set_active(db, actor_of(request, user), field_id, data.get("active") == "1")
    return RedirectResponse("/fields", status_code=303)
