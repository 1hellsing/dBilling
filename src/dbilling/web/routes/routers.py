"""Роутери, DHCP-сервери, ISP. Лише для адміністраторів."""

from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import object_session
from starlette.responses import Response

from dbilling.catalog import routers as svc
from dbilling.catalog.common import ValidationFailed, snapshot
from dbilling.models import DhcpServer, Host, Isp, Router
from dbilling.routeros import discovery
from dbilling.settings_store import load_sync
from dbilling.sync import jobs
from dbilling.web.deps import (
    AdminDep,
    ClientFactoryDep,
    DbDep,
    SecretBoxDep,
    actor_of,
    form_dict,
    verify_csrf,
)
from dbilling.web.templating import render

router = APIRouter(prefix="/routers")
_ROUTER_CHECKBOXES = ("verify_tls", "enabled")


def _router_form(
    request: Request,
    values: dict[str, Any],
    r: Router | None,
    errors: list[str] | None = None,
    status: int = 200,
) -> Response:
    values = {k: v for k, v in values.items() if k != "password"}
    return render(
        request,
        "router_form.html",
        {"v": values, "router": r, "errors": errors or []},
        status_code=status,
    )


def _router_page(
    request: Request,
    r: Router,
    *,
    errors: list[str] | None = None,
    info: str | None = None,
    status: int = 200,
) -> Response:
    db = object_session(r)
    pending = jobs.pending_jobs(db, r.id) if db else 0
    full_check_sec = load_sync(db).full_check_sec if db else None
    error_hosts = 0
    if db is not None:
        stmt = (
            select(func.count())
            .select_from(Host)
            .where(Host.router_id == r.id, Host.sync_status == "error", Host.deleted_at.is_(None))
        )
        error_hosts = db.scalar(stmt) or 0
    return render(
        request,
        "router_view.html",
        {
            "router": r,
            "errors": errors or [],
            "info": info,
            "pending_jobs": pending,
            "error_hosts": error_hosts,
            "full_check_sec": full_check_sec,
        },
        status_code=status,
    )


def _router_or_redirect(db: DbDep, router_id: int) -> Router | None:
    return db.get(Router, router_id)


@router.get("")
def routers_page(request: Request, db: DbDep, user: AdminDep) -> Response:
    return render(request, "routers.html", {"routers": svc.list_routers(db)})


@router.get("/new")
def router_new(request: Request, user: AdminDep) -> Response:
    defaults = {
        "name": "",
        "rest_url": "",
        "username": "",
        "verify_tls": True,
        "ca_pem": "",
        "queue_mode": "simple",
        "allow_list_name": "ALLOW",
        "internal_list_name": "internal_networks",
        "no_internet_list_name": "NO-INTERNET-ACCESS",
        "mangle_anchor_comment": "dbl:anchor",
        "enabled": True,
    }
    return _router_form(request, defaults, None)


@router.post("/new")
async def router_create(request: Request, db: DbDep, user: AdminDep, box: SecretBoxDep) -> Response:
    data = await form_dict(request, _ROUTER_CHECKBOXES)
    verify_csrf(user, data.get("csrf_token"))
    try:
        r = svc.create_router(db, actor_of(request, user), box, data)
    except ValidationFailed as exc:
        return _router_form(request, data, None, exc.errors, 400)
    return RedirectResponse(f"/routers/{r.id}", status_code=303)


@router.get("/{router_id}")
def router_view(
    request: Request, db: DbDep, user: AdminDep, router_id: int, queued: str = ""
) -> Response:
    r = _router_or_redirect(db, router_id)
    if r is None:
        return RedirectResponse("/routers", status_code=303)
    info = (
        "Синхронізацію поставлено в чергу. Оновіть сторінку за кілька секунд." if queued else None
    )
    return _router_page(request, r, info=info)


@router.get("/{router_id}/edit")
def router_edit(request: Request, db: DbDep, user: AdminDep, router_id: int) -> Response:
    r = _router_or_redirect(db, router_id)
    if r is None:
        return RedirectResponse("/routers", status_code=303)
    return _router_form(request, snapshot(r), r)


@router.post("/{router_id}/edit")
async def router_update(
    request: Request, db: DbDep, user: AdminDep, box: SecretBoxDep, router_id: int
) -> Response:
    data = await form_dict(request, _ROUTER_CHECKBOXES)
    verify_csrf(user, data.get("csrf_token"))
    try:
        svc.update_router(db, actor_of(request, user), box, router_id, data)
    except ValidationFailed as exc:
        return _router_form(request, data, db.get(Router, router_id), exc.errors, 400)
    return RedirectResponse(f"/routers/{router_id}", status_code=303)


@router.post("/{router_id}/delete")
async def router_delete(request: Request, db: DbDep, user: AdminDep, router_id: int) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    r = db.get(Router, router_id)
    if r is not None:
        try:
            svc.delete_router(db, actor_of(request, user), router_id)
        except ValidationFailed as exc:
            return _router_page(request, r, errors=exc.errors, status=400)
    return RedirectResponse("/routers", status_code=303)


@router.post("/{router_id}/check")
async def router_check(
    request: Request,
    db: DbDep,
    user: AdminDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    router_id: int,
) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    r = _router_or_redirect(db, router_id)
    if r is None:
        return RedirectResponse("/routers", status_code=303)
    try:
        info = svc.check_router(db, actor_of(request, user), box, router_id, factory)
    except ValidationFailed as exc:
        return _router_page(request, r, errors=exc.errors, status=502)
    text = f"Підключення успішне: RouterOS {info.version}, {info.board}"
    if info.identity:
        text += f", «{info.identity}»"
    return _router_page(request, r, info=text)


# --- DHCP ---


@router.get("/{router_id}/dhcp/import")
def dhcp_import_page(
    request: Request,
    db: DbDep,
    user: AdminDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    router_id: int,
) -> Response:
    r = _router_or_redirect(db, router_id)
    if r is None:
        return RedirectResponse("/routers", status_code=303)
    try:
        discovered, _tables = svc.discover(db, box, router_id, factory)
    except ValidationFailed as exc:
        return _router_page(request, r, errors=exc.errors, status=502)
    return _import_page(request, r, discovered)


def _import_page(
    request: Request,
    r: Router,
    discovered: list[discovery.DiscoveredDhcpServer],
    *,
    values: dict[str, str] | None = None,
    checked: list[str] | None = None,
    errors: list[str] | None = None,
    status: int = 200,
) -> Response:
    existing = {f"{d.ros_name}|{d.subnet}": d for d in r.dhcp_servers}
    ranges = {d.key: svc.default_range(d) for d in discovered}
    ranges.update(values or {})
    return render(
        request,
        "dhcp_import.html",
        {
            "router": r,
            "discovered": discovered,
            "existing": existing,
            "ranges": ranges,
            "checked": set(checked or []),
            "errors": errors or [],
        },
        status_code=status,
    )


@router.post("/{router_id}/dhcp/import")
async def dhcp_import(
    request: Request,
    db: DbDep,
    user: AdminDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    router_id: int,
) -> Response:
    form = await request.form()
    verify_csrf(user, str(form.get("csrf_token", "")))
    names = [str(n) for n in form.getlist("names")]
    ranges = {
        str(k).removeprefix("range_"): str(v)
        for k, v in form.items()
        if str(k).startswith("range_") and isinstance(v, str)
    }
    r = _router_or_redirect(db, router_id)
    if r is None:
        return RedirectResponse("/routers", status_code=303)
    try:
        svc.import_dhcp(db, actor_of(request, user), box, router_id, names, factory, ranges)
    except ValidationFailed as exc:
        db.expire_all()
        try:
            discovered, _tables = svc.discover(db, box, router_id, factory)
        except ValidationFailed:
            return _router_page(request, r, errors=exc.errors, status=400)
        return _import_page(request, r, discovered, values=ranges, checked=names,
                            errors=exc.errors, status=400)  # fmt: skip
    return RedirectResponse(f"/routers/{router_id}#dhcp", status_code=303)


def _dhcp_form(
    request: Request,
    r: Router,
    d: DhcpServer,
    values: dict[str, Any],
    errors: list[str] | None = None,
    status: int = 200,
) -> Response:
    return render(
        request,
        "dhcp_form.html",
        {"router": r, "dhcp": d, "v": values, "errors": errors or []},
        status_code=status,
    )


@router.get("/{router_id}/dhcp/{dhcp_id}")
def dhcp_edit(
    request: Request, db: DbDep, user: AdminDep, router_id: int, dhcp_id: int
) -> Response:
    d = db.get(DhcpServer, dhcp_id)
    if d is None or d.router_id != router_id:
        return RedirectResponse(f"/routers/{router_id}", status_code=303)
    return _dhcp_form(request, d.router, d, snapshot(d))


@router.post("/{router_id}/dhcp/{dhcp_id}")
async def dhcp_update(
    request: Request, db: DbDep, user: AdminDep, router_id: int, dhcp_id: int
) -> Response:
    data = await form_dict(request, ("enabled",))
    verify_csrf(user, data.get("csrf_token"))
    d = db.get(DhcpServer, dhcp_id)
    if d is None or d.router_id != router_id:
        return RedirectResponse(f"/routers/{router_id}", status_code=303)
    try:
        svc.update_dhcp(db, actor_of(request, user), dhcp_id, data)
    except ValidationFailed as exc:
        db.expire_all()
        return _dhcp_form(request, d.router, d, {**snapshot(d), **data}, exc.errors, 400)
    return RedirectResponse(f"/routers/{router_id}#dhcp", status_code=303)


@router.post("/{router_id}/dhcp/{dhcp_id}/delete")
async def dhcp_delete(
    request: Request, db: DbDep, user: AdminDep, router_id: int, dhcp_id: int
) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    d = db.get(DhcpServer, dhcp_id)
    if d is not None and d.router_id == router_id:
        try:
            svc.delete_dhcp(db, actor_of(request, user), dhcp_id)
        except ValidationFailed as exc:
            return _router_page(request, d.router, errors=exc.errors, status=400)
    return RedirectResponse(f"/routers/{router_id}#dhcp", status_code=303)


# --- ISP ---


def _isp_form(
    request: Request,
    db: DbDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    r: Router,
    isp: Isp | None,
    values: dict[str, Any],
    errors: list[str] | None = None,
    status: int = 200,
) -> Response:
    tables: list[str] = []
    tables_error = None
    try:
        _servers, tables = svc.discover(db, box, r.id, factory)
    except ValidationFailed as exc:
        tables_error = "; ".join(exc.errors)
    return render(
        request,
        "isp_form.html",
        {
            "router": r,
            "isp": isp,
            "v": values,
            "tables": tables,
            "tables_error": tables_error,
            "errors": errors or [],
        },
        status_code=status,
    )


@router.get("/{router_id}/isp/new")
def isp_new(
    request: Request,
    db: DbDep,
    user: AdminDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    router_id: int,
) -> Response:
    r = _router_or_redirect(db, router_id)
    if r is None:
        return RedirectResponse("/routers", status_code=303)
    return _isp_form(request, db, box, factory, r, None, {"name": "", "routing_table": ""})


@router.post("/{router_id}/isp/new")
async def isp_create(
    request: Request,
    db: DbDep,
    user: AdminDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    router_id: int,
) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    r = _router_or_redirect(db, router_id)
    if r is None:
        return RedirectResponse("/routers", status_code=303)
    try:
        svc.create_isp(db, actor_of(request, user), router_id, data)
    except ValidationFailed as exc:
        return _isp_form(request, db, box, factory, r, None, data, exc.errors, 400)
    return RedirectResponse(f"/routers/{router_id}#isp", status_code=303)


@router.get("/{router_id}/isp/{isp_id}")
def isp_edit(
    request: Request,
    db: DbDep,
    user: AdminDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    router_id: int,
    isp_id: int,
) -> Response:
    isp = db.get(Isp, isp_id)
    if isp is None or isp.router_id != router_id:
        return RedirectResponse(f"/routers/{router_id}", status_code=303)
    return _isp_form(request, db, box, factory, isp.router, isp, snapshot(isp))


@router.post("/{router_id}/isp/{isp_id}")
async def isp_update(
    request: Request,
    db: DbDep,
    user: AdminDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    router_id: int,
    isp_id: int,
) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    isp = db.get(Isp, isp_id)
    if isp is None or isp.router_id != router_id:
        return RedirectResponse(f"/routers/{router_id}", status_code=303)
    try:
        svc.update_isp(db, actor_of(request, user), isp_id, data)
    except ValidationFailed as exc:
        return _isp_form(request, db, box, factory, isp.router, isp, data, exc.errors, 400)
    return RedirectResponse(f"/routers/{router_id}#isp", status_code=303)


@router.post("/{router_id}/isp/{isp_id}/delete")
async def isp_delete(
    request: Request, db: DbDep, user: AdminDep, router_id: int, isp_id: int
) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    isp = db.get(Isp, isp_id)
    if isp is not None and isp.router_id == router_id:
        try:
            svc.delete_isp(db, actor_of(request, user), isp_id)
        except ValidationFailed as exc:
            return _router_page(request, isp.router, errors=exc.errors, status=400)
    return RedirectResponse(f"/routers/{router_id}#isp", status_code=303)


@router.post("/{router_id}/sync")
async def router_sync(request: Request, db: DbDep, user: AdminDep, router_id: int) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    r = _router_or_redirect(db, router_id)
    if r is None:
        return RedirectResponse("/routers", status_code=303)
    svc.request_router_sync(db, actor_of(request, user), router_id)
    return RedirectResponse(f"/routers/{router_id}?queued=1", status_code=303)
