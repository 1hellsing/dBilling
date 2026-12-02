"""Профілі швидкості. Перегляд — усім, зміни — адміністраторам."""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from starlette.responses import Response

from dbilling.catalog import tariffs as svc
from dbilling.catalog.common import ValidationFailed
from dbilling.hosts.refs import active_counts
from dbilling.models import Host, Tariff
from dbilling.web.deps import AdminDep, DbDep, UserDep, actor_of, form_dict, verify_csrf
from dbilling.web.templating import render

router = APIRouter(prefix="/tariffs")


def _form(
    request: Request,
    values: dict[str, Any],
    tariff: Tariff | None,
    errors: list[str] | None = None,
    status: int = 200,
) -> Response:
    return render(
        request,
        "tariff_form.html",
        {"v": values, "tariff": tariff, "errors": errors or []},
        status_code=status,
    )


def _list(
    request: Request, db: DbDep, errors: list[str] | None = None, status: int = 200
) -> Response:
    return render(
        request,
        "tariffs.html",
        {
            "tariffs": svc.list_tariffs(db),
            "counts": active_counts(db, Host.tariff_id),
            "errors": errors or [],
        },
        status_code=status,
    )


@router.get("")
def tariffs_page(request: Request, db: DbDep, user: UserDep) -> Response:
    return _list(request, db)


@router.get("/new")
def tariff_new(request: Request, user: AdminDep) -> Response:
    return _form(request, svc.form_values(None), None)


@router.post("/new")
async def tariff_create(request: Request, db: DbDep, user: AdminDep) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    try:
        svc.create_tariff(db, actor_of(request, user), data)
    except ValidationFailed as exc:
        return _form(request, data, None, exc.errors, 400)
    return RedirectResponse("/tariffs", status_code=303)


@router.get("/{tariff_id}")
def tariff_edit(request: Request, db: DbDep, user: AdminDep, tariff_id: int) -> Response:
    t = db.get(Tariff, tariff_id)
    if t is None:
        return RedirectResponse("/tariffs", status_code=303)
    return _form(request, svc.form_values(t), t)


@router.post("/{tariff_id}")
async def tariff_update(request: Request, db: DbDep, user: AdminDep, tariff_id: int) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    try:
        svc.update_tariff(db, actor_of(request, user), tariff_id, data)
    except ValidationFailed as exc:
        return _form(request, data, db.get(Tariff, tariff_id), exc.errors, 400)
    return RedirectResponse("/tariffs", status_code=303)


@router.post("/{tariff_id}/delete")
async def tariff_delete(request: Request, db: DbDep, user: AdminDep, tariff_id: int) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    try:
        svc.delete_tariff(db, actor_of(request, user), tariff_id)
    except ValidationFailed as exc:
        return _list(request, db, exc.errors, 400)
    return RedirectResponse("/tariffs", status_code=303)
