"""Будівлі, поверхи, кабінети. Перегляд — усім, зміни — адміністраторам."""

from collections.abc import Callable

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse
from starlette.responses import Response

from dbilling.catalog import locations as svc
from dbilling.catalog.common import ValidationFailed
from dbilling.hosts.refs import active_counts
from dbilling.models import Host
from dbilling.web.deps import AdminDep, DbDep, UserDep, actor_of, form_dict, verify_csrf
from dbilling.web.templating import render

router = APIRouter(prefix="/locations")


def _int(value: object, default: int = 0) -> int:
    try:
        return int(str(value).strip() or default)
    except ValueError:
        return default


def _page(
    request: Request, db: DbDep, errors: list[str] | None = None, status: int = 200
) -> Response:
    return render(
        request,
        "locations.html",
        {
            "buildings": svc.list_buildings(db),
            "room_hosts": active_counts(db, Host.room_id),
            "errors": errors or [],
        },
        status_code=status,
    )


async def _apply(
    request: Request,
    db: DbDep,
    user: AdminDep,
    action: Callable[[dict[str, str]], object],
    anchor: Callable[[dict[str, str]], str] = lambda _d: "",
) -> Response:
    data = await form_dict(request)
    verify_csrf(user, data.get("csrf_token"))
    try:
        action(data)
    except ValidationFailed as exc:
        return _page(request, db, exc.errors, status=400)
    return RedirectResponse(f"/locations{anchor(data)}", status_code=303)


@router.get("")
def locations_page(request: Request, db: DbDep, user: UserDep) -> Response:
    return _page(request, db)


# --- будівлі ---


@router.post("/buildings")
async def building_create(request: Request, db: DbDep, user: AdminDep) -> Response:
    actor = actor_of(request, user)

    def act(d: dict[str, str]) -> object:
        return svc.create_building(
            db,
            actor,
            name=d.get("name", ""),
            address=d.get("address", ""),
            notes=d.get("notes", ""),
        )

    return await _apply(request, db, user, act)


@router.post("/buildings/{building_id}")
async def building_update(
    request: Request, db: DbDep, user: AdminDep, building_id: int
) -> Response:
    actor = actor_of(request, user)

    def act(d: dict[str, str]) -> object:
        return svc.update_building(
            db, actor, building_id,
            name=d.get("name", ""), address=d.get("address", ""), notes=d.get("notes", ""),
        )  # fmt: skip

    return await _apply(request, db, user, act, lambda _d: f"#b{building_id}")


@router.post("/buildings/{building_id}/delete")
async def building_delete(
    request: Request, db: DbDep, user: AdminDep, building_id: int
) -> Response:
    actor = actor_of(request, user)
    return await _apply(request, db, user, lambda _d: svc.delete_building(db, actor, building_id))


# --- поверхи ---


@router.post("/floors")
async def floor_create(request: Request, db: DbDep, user: AdminDep) -> Response:
    actor = actor_of(request, user)

    def act(d: dict[str, str]) -> object:
        return svc.create_floor(
            db, actor, building_id=_int(d.get("building_id")),
            name=d.get("name", ""), sort_order=_int(d.get("sort_order")),
        )  # fmt: skip

    return await _apply(request, db, user, act, lambda d: f"#b{_int(d.get('building_id'))}")


@router.post("/floors/{floor_id}")
async def floor_update(request: Request, db: DbDep, user: AdminDep, floor_id: int) -> Response:
    actor = actor_of(request, user)

    def act(d: dict[str, str]) -> object:
        return svc.update_floor(
            db, actor, floor_id, name=d.get("name", ""), sort_order=_int(d.get("sort_order"))
        )

    return await _apply(request, db, user, act, lambda _d: f"#f{floor_id}")


@router.post("/floors/{floor_id}/delete")
async def floor_delete(request: Request, db: DbDep, user: AdminDep, floor_id: int) -> Response:
    actor = actor_of(request, user)
    return await _apply(request, db, user, lambda _d: svc.delete_floor(db, actor, floor_id))


# --- кабінети ---


@router.post("/rooms")
async def room_create(request: Request, db: DbDep, user: AdminDep) -> Response:
    actor = actor_of(request, user)

    def act(d: dict[str, str]) -> object:
        return svc.create_room(
            db, actor, floor_id=_int(d.get("floor_id")),
            name=d.get("name", ""), notes=d.get("notes", ""),
        )  # fmt: skip

    return await _apply(request, db, user, act, lambda d: f"#f{_int(d.get('floor_id'))}")


@router.post("/rooms/{room_id}")
async def room_update(request: Request, db: DbDep, user: AdminDep, room_id: int) -> Response:
    actor = actor_of(request, user)

    def act(d: dict[str, str]) -> object:
        return svc.update_room(db, actor, room_id, name=d.get("name", ""), notes=d.get("notes", ""))

    return await _apply(request, db, user, act)


@router.post("/rooms/{room_id}/delete")
async def room_delete(request: Request, db: DbDep, user: AdminDep, room_id: int) -> Response:
    actor = actor_of(request, user)
    return await _apply(request, db, user, lambda _d: svc.delete_room(db, actor, room_id))
