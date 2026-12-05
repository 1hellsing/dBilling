"""Хости: список і картка — усім, зміни — адміністраторам."""

from dataclasses import replace
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload
from starlette.responses import Response

from dbilling.catalog import locations, tariffs
from dbilling.catalog.common import ValidationFailed
from dbilling.catalog.custom_fields import list_fields
from dbilling.catalog.routers import connection
from dbilling.hosts import query, schedule, service, unknown
from dbilling.hosts.ipalloc import make_probe
from dbilling.hosts.values import CUSTOM_PREFIX, display_custom, form_custom
from dbilling.models import AuditEvent, DhcpServer, Host, Isp, Router
from dbilling.routeros.client import RouterError
from dbilling.sync.inspect import host_records
from dbilling.web.deps import (
    AdminDep,
    ClientFactoryDep,
    DbDep,
    SecretBoxDep,
    SettingsDep,
    UserDep,
    actor_of,
    form_dict,
    verify_csrf,
)
from dbilling.web.templating import render

router = APIRouter(prefix="/hosts")

HISTORY_LIMIT = 30
ROUTER_VIEW_TIMEOUT_SEC = 5.0

NOTICE_SYNC_REQUESTED = "sync_requested"
NOTICE_SCHEDULED = "scheduled"

NOTICE_TEXTS = {
    NOTICE_SYNC_REQUESTED: "Синхронізацію поставлено в чергу: зазвичай вона займає кілька секунд.",
    NOTICE_SCHEDULED: "Дію заплановано.",
    service.NOTICE_UNCHECKED: (
        "Роутер не вдалося прочитати, тому IP перевірено лише за базою dBilling. "
        "Причина — в історії змін нижче."
    ),
    service.NOTICE_ROUTER_WARN: (
        "На роутері вже є записи з IP чи MAC цього хоста, створені не dBilling. "
        "dBilling їх не змінює і не видаляє: приберіть їх вручну. Перелік — в історії змін нижче."
    ),
    service.NOTICE_ROUTER_FORCE: (
        "На роутері вже є записи з IP чи MAC цього хоста, створені не dBilling. "
        "Синхронізація перезапише їх примусово. Перелік — в історії змін нижче."
    ),
    service.NOTICE_IP_CHANGED: "Поки хост був в архіві, його IP зайняли, тому призначено новий.",
}


def _int(value: str | None) -> int | None:
    text = (value or "").strip()
    return int(text) if text.isdigit() else None


def _routers(db: Session) -> list[Router]:
    stmt = (
        select(Router)
        .options(selectinload(Router.dhcp_servers), selectinload(Router.isps))
        .order_by(Router.name)
    )
    return list(db.scalars(stmt))


# --- список ---


@router.get("")
def hosts_page(
    request: Request,
    db: DbDep,
    user: UserDep,
    q: str = "",
    router_id: str = "",
    dhcp_server_id: str = "",
    building_id: str = "",
    floor_id: str = "",
    room_id: str = "",
    tariff_id: str = "",
    isp: str = "",
    state: str = "active",
    sync: str = "",
    sort: str = "hostname",
    desc: str = "",
    page: str = "1",
) -> Response:
    flt = query.HostFilter(
        q=q.strip()[:200],
        router_id=_int(router_id),
        dhcp_server_id=_int(dhcp_server_id),
        building_id=_int(building_id),
        floor_id=_int(floor_id),
        room_id=_int(room_id),
        tariff_id=_int(tariff_id),
        isp=isp if isp == "none" or isp.isdigit() else "",
        state=state if state in query.STATES else "active",
        sync=sync if sync in query.SYNC_LABELS else "",
        sort=sort if sort in query.SORT_KEYS else "hostname",
        desc=desc == "1",
    )
    found = query.search(db, flt, _int(page) or 1)
    base = flt.as_params(with_sort=False)

    def sort_qs(key: str) -> str:
        params = dict(base, sort=key)
        if flt.sort == key and not flt.desc:
            params["desc"] = "1"
        return urlencode(params)

    return render(
        request,
        "hosts.html",
        {
            "flt": flt,
            "found": found,
            "scheduled_ids": schedule.hosts_with_pending(db, [h.id for h in found.hosts]),
            "page_qs": urlencode(flt.as_params()),
            "sort_qs": sort_qs,
            "states": query.STATES,
            "sync_labels": query.SYNC_LABELS,
            "routers": _routers(db),
            "buildings": locations.list_buildings(db),
            "tariffs": tariffs.list_tariffs(db),
        },
    )


# --- форма ---


def _form_values(h: Host | None, db: Session) -> dict[str, Any]:
    fields = list_fields(db, active_only=True)
    if h is None:
        dhcps = db.scalars(select(DhcpServer.id).where(DhcpServer.enabled.is_(True))).all()
        values: dict[str, Any] = {"dhcp_server_id": dhcps[0] if len(dhcps) == 1 else ""}
        values.update({CUSTOM_PREFIX + f.key: form_custom(f, None) for f in fields})
        return values
    values = {
        "hostname": h.hostname,
        "mac": h.mac,
        "dhcp_server_id": h.dhcp_server_id,
        "ip": h.ip,
        "room_id": h.room_id,
        "owner_name": h.owner_name,
        "tariff_id": h.tariff_id,
        "isp_id": h.isp_id or "",
        "no_internet": h.no_internet,
        "notes": h.notes,
        "force_overwrite": False,
    }
    values.update({CUSTOM_PREFIX + f.key: form_custom(f, h.custom.get(f.key)) for f in fields})
    return values


def _form(
    request: Request,
    db: Session,
    values: dict[str, Any],
    host: Host | None,
    *,
    errors: list[str] | None = None,
    info: list[str] | None = None,
    warnings: list[str] | None = None,
    macs: unknown.Found | None = None,
    status: int = 200,
) -> Response:
    dhcp_id = _int(str(values.get("dhcp_server_id", "")))
    room_id = _int(str(values.get("room_id", "")))
    buildings = locations.list_buildings(db)
    selected_floor = selected_building = None
    for b in buildings:
        for f in b.floors:
            if any(r.id == room_id for r in f.rooms):
                selected_floor, selected_building = f.id, b.id
    return render(
        request,
        "host_form.html",
        {
            "v": values,
            "host": host,
            "errors": errors or [],
            "info": info or [],
            "warnings": warnings or [],
            "routers": _routers(db),
            "dhcp_id": dhcp_id,
            "buildings": buildings,
            "selected_building": selected_building,
            "selected_floor": selected_floor,
            "tariffs": tariffs.list_tariffs(db),
            "fields": list_fields(db, active_only=True),
            "custom_prefix": CUSTOM_PREFIX,
            "macs": macs,
        },
        status_code=status,
    )


def _redirect_to_card(host_id: int, notices: list[str]) -> RedirectResponse:
    qs = urlencode([("n", n) for n in notices])
    return RedirectResponse(f"/hosts/{host_id}" + (f"?{qs}" if qs else ""), status_code=303)


async def _save(
    request: Request,
    db: Session,
    user: AdminDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    host: Host | None,
) -> Response:
    data = await form_dict(request, ("no_internet", "force_overwrite"))
    verify_csrf(user, data.get("csrf_token"))
    if data.get("op") == "macs":
        return _form(request, db, data, host, macs=unknown.find_unknown(db, box, factory))
    if data.get("pick_mac"):
        # Без JavaScript: вибраний MAC (і його DHCP-сервер) підставляються у форму.
        mac, _, dhcp = str(data.pop("pick_mac")).partition("|")
        picked = {**data, "mac": mac}
        if _int(dhcp):
            picked["dhcp_server_id"] = dhcp
        return _form(request, db, picked, host)
    probe = make_probe(box, factory)
    if data.get("op") == "suggest":
        try:
            ip, info, warnings = service.suggest_ip(
                db, _int(data.get("dhcp_server_id")) or 0, data.get("mac", ""),
                host.id if host else None, probe,
            )  # fmt: skip
        except ValidationFailed as exc:
            return _form(request, db, data, host, errors=exc.errors, status=400)
        return _form(request, db, {**data, "ip": ip}, host, info=info, warnings=warnings)
    actor = actor_of(request, user)
    try:
        if host is None:
            result = service.create_host(db, actor, data, probe)
        else:
            result = service.update_host(db, actor, host.id, data, probe)
    except ValidationFailed as exc:
        db.rollback()
        return _form(request, db, data, host, errors=exc.errors, status=400)
    return _redirect_to_card(result.host.id, result.notices)


# Поля, які можна передати в /hosts/new?... (зі сторінки «Невідповідності»).
_PREFILL = ("hostname", "mac", "ip", "dhcp_server_id")
_PREFILL_FLAGS = ("no_internet", "force_overwrite")


@router.get("/new")
def host_new(request: Request, db: DbDep, user: AdminDep) -> Response:
    values = _form_values(None, db)
    params = request.query_params
    values.update({k: params[k][:255] for k in _PREFILL if params.get(k)})
    values.update({k: True for k in _PREFILL_FLAGS if params.get(k) == "1"})
    return _form(request, db, values, None)


@router.post("/new")
async def host_create(
    request: Request, db: DbDep, user: AdminDep, box: SecretBoxDep, factory: ClientFactoryDep
) -> Response:
    return await _save(request, db, user, box, factory, None)


@router.get("/{host_id}/edit")
def host_edit(request: Request, db: DbDep, user: AdminDep, host_id: int) -> Response:
    h = db.get(Host, host_id)
    if h is None or h.archived:
        return RedirectResponse(f"/hosts/{host_id}" if h else "/hosts", status_code=303)
    return _form(request, db, _form_values(h, db), h)


@router.post("/{host_id}/edit")
async def host_update(
    request: Request,
    db: DbDep,
    user: AdminDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    host_id: int,
) -> Response:
    h = db.get(Host, host_id)
    if h is None:
        return RedirectResponse("/hosts", status_code=303)
    return await _save(request, db, user, box, factory, h)


# --- картка ---


def _card(
    request: Request,
    db: Session,
    h: Host,
    *,
    notices: list[str] | None = None,
    errors: list[str] | None = None,
    sched_values: dict[str, Any] | None = None,
    sched_errors: list[str] | None = None,
    tz: ZoneInfo | None = None,
    status: int = 200,
) -> Response:
    fields = list_fields(db)
    custom = [
        (f, display_custom(f, h.custom.get(f.key)))
        for f in fields
        if f.active or h.custom.get(f.key) not in (None, "")
    ]
    events_q = select(AuditEvent).where(
        AuditEvent.object_type == "host", AuditEvent.object_id == str(h.id)
    )
    history = list(
        db.scalars(
            events_q.order_by(AuditEvent.ts.desc(), AuditEvent.id.desc()).limit(HISTORY_LIMIT)
        )
    )
    history_total = db.scalar(select(func.count()).select_from(events_q.subquery())) or 0
    isp: Isp | None = h.isp
    return render(
        request,
        "host_view.html",
        {
            "host": h,
            "isp": isp,
            "custom": custom,
            "history": history,
            "history_total": history_total,
            "notices": [NOTICE_TEXTS[n] for n in dict.fromkeys(notices or []) if n in NOTICE_TEXTS],
            "errors": errors or [],
            "sync_labels": query.SYNC_LABELS,
            "schedules": schedule.pending_for_host(db, h.id),
            "sched_v": sched_values or {"action": "disable", "after_unit": "hour"},
            "sched_errors": sched_errors or [],
            "sched_min": _local_minute(datetime.now(UTC), tz),
            "sched_units": schedule.UNITS,
            "sched_actions": schedule.ACTION_LABELS,
            "tariffs": tariffs.list_tariffs(db),
        },
        status_code=status,
    )


def _local_minute(moment: datetime, tz: ZoneInfo | None) -> str:
    """Значення для <input type="datetime-local"> у часовому поясі сервісу."""
    local = moment.astimezone(tz) if tz else moment
    return local.strftime("%Y-%m-%dT%H:%M")


@router.get("/{host_id}")
def host_view(
    request: Request,
    db: DbDep,
    user: UserDep,
    host_id: int,
    settings: SettingsDep,
    n: list[str] = Query(default_factory=list),  # noqa: B008
) -> Response:
    h = db.get(Host, host_id)
    if h is None:
        return RedirectResponse("/hosts", status_code=303)
    return _card(request, db, h, notices=n, tz=ZoneInfo(settings.timezone))


async def _host_action(
    request: Request, db: Session, user: AdminDep, host_id: int, action: str, **kw: Any
) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    h = db.get(Host, host_id)
    if h is None:
        return RedirectResponse("/hosts", status_code=303)
    actor = actor_of(request, user)
    notices: list[str] = []
    try:
        if action == "enable":
            service.set_enabled(db, actor, host_id, True)
        elif action == "disable":
            service.set_enabled(db, actor, host_id, False)
        elif action == "delete":
            service.archive_host(db, actor, host_id)
        elif action == "restore":
            notices = service.restore_host(db, actor, host_id, kw["probe"]).notices
        elif action == "sync":
            service.request_host_sync(db, actor, host_id)
            notices = [NOTICE_SYNC_REQUESTED]
        elif action == "force":
            service.force_overwrite(db, actor, host_id)
            notices = [NOTICE_SYNC_REQUESTED]
        elif action == "purge":
            service.purge_host(db, actor, host_id)
            return RedirectResponse("/hosts?state=archived", status_code=303)
    except ValidationFailed as exc:
        db.rollback()
        return _card(request, db, h, errors=exc.errors, status=400)
    return _redirect_to_card(host_id, notices)


@router.post("/{host_id}/enable")
async def host_enable(request: Request, db: DbDep, user: AdminDep, host_id: int) -> Response:
    return await _host_action(request, db, user, host_id, "enable")


@router.post("/{host_id}/disable")
async def host_disable(request: Request, db: DbDep, user: AdminDep, host_id: int) -> Response:
    return await _host_action(request, db, user, host_id, "disable")


@router.post("/{host_id}/delete")
async def host_delete(request: Request, db: DbDep, user: AdminDep, host_id: int) -> Response:
    return await _host_action(request, db, user, host_id, "delete")


@router.post("/{host_id}/restore")
async def host_restore(
    request: Request,
    db: DbDep,
    user: AdminDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    host_id: int,
) -> Response:
    probe = make_probe(box, factory)
    return await _host_action(request, db, user, host_id, "restore", probe=probe)


@router.post("/{host_id}/purge")
async def host_purge(request: Request, db: DbDep, user: AdminDep, host_id: int) -> Response:
    return await _host_action(request, db, user, host_id, "purge")


@router.post("/{host_id}/sync")
async def host_sync(request: Request, db: DbDep, user: AdminDep, host_id: int) -> Response:
    return await _host_action(request, db, user, host_id, "sync")


@router.post("/{host_id}/force-overwrite")
async def host_force_overwrite(
    request: Request, db: DbDep, user: AdminDep, host_id: int
) -> Response:
    return await _host_action(request, db, user, host_id, "force")


@router.post("/{host_id}/schedule")
async def host_schedule(
    request: Request, db: DbDep, user: AdminDep, settings: SettingsDep, host_id: int
) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    h = db.get(Host, host_id)
    if h is None:
        return RedirectResponse("/hosts", status_code=303)
    tz = ZoneInfo(settings.timezone)
    try:
        form = schedule.parse_form(data, tz, datetime.now(UTC))
        schedule.create(db, actor_of(request, user), host_id, form)
    except ValidationFailed as exc:
        db.rollback()
        return _card(request, db, h, sched_values=data, sched_errors=exc.errors, tz=tz,
                     status=400)  # fmt: skip
    return RedirectResponse(f"/hosts/{host_id}?n={NOTICE_SCHEDULED}#schedule", status_code=303)


@router.get("/{host_id}/router")
def host_router_view(
    request: Request,
    db: DbDep,
    user: UserDep,
    box: SecretBoxDep,
    factory: ClientFactoryDep,
    host_id: int,
) -> Response:
    """Записи на роутері, пов'язані з хостом (читання наживо)."""
    h = db.get(Host, host_id)
    if h is None:
        return RedirectResponse("/hosts", status_code=303)
    records = None
    error = None
    try:
        conn = replace(connection(h.router, box), timeout_sec=ROUTER_VIEW_TIMEOUT_SEC)
        records = host_records(factory(conn), h.id, h.ip, h.mac, h.router.allow_list_name)
    except RouterError as exc:
        error = str(exc)
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    return render(request, "host_router.html", {"host": h, "records": records, "error": error})
