"""Список хостів: пошук, фільтри, сортування, сторінки."""

from dataclasses import asdict, dataclass
from typing import Any

from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session, contains_eager

from dbilling.hosts.values import search_terms
from dbilling.models import Building, Floor, Host, Isp, Room, ScheduledAction, Tariff

PAGE_SIZE = 50

STATES = {
    "active": "усі, крім архіву",
    "enabled": "увімкнені",
    "disabled": "вимкнені",
    "scheduled": "із запланованими діями",
    "no_internet": "без виходу в інтернет",
    "archived": "архів",
    "all": "усі, з архівом",
}
SYNC_LABELS = {"ok": "синхронізовано", "pending": "очікує", "error": "помилка"}

_SORTS: dict[str, tuple[Any, ...]] = {
    "hostname": (func.lower(Host.hostname),),
    "ip": (Host.ip_num,),
    "mac": (Host.mac,),
    "location": (Building.name, Floor.sort_order, Floor.name, Room.name),
    "owner": (func.lower(Host.owner_name),),
    "tariff": (Tariff.name,),
    "isp": (Isp.name,),
    "sync": (Host.sync_status,),
    "state": (Host.enabled,),
}
SORT_KEYS = tuple(_SORTS)


@dataclass(frozen=True)
class HostFilter:
    q: str = ""
    router_id: int | None = None
    dhcp_server_id: int | None = None
    building_id: int | None = None
    floor_id: int | None = None
    room_id: int | None = None
    tariff_id: int | None = None
    isp: str = ""  # "" — будь-який, "none" — основна таблиця, або id
    state: str = "active"
    sync: str = ""
    sort: str = "hostname"
    desc: bool = False

    def as_params(self, *, with_sort: bool = True) -> dict[str, str]:
        """Параметри для посилань (лише відмінні від типових)."""
        defaults = asdict(HostFilter())
        params: dict[str, str] = {}
        for key, value in asdict(self).items():
            if not with_sort and key in ("sort", "desc"):
                continue
            if value != defaults[key]:
                params[key] = "1" if value is True else str(value)
        return params


@dataclass(frozen=True)
class HostPage:
    hosts: list[Host]
    total: int
    page: int
    pages: int


def _filtered(f: HostFilter) -> Select[Host]:
    stmt = (
        select(Host)
        .join(Host.room)
        .join(Room.floor)
        .join(Floor.building)
        .outerjoin(Host.tariff)
        .outerjoin(Host.isp)
    )
    if f.state == "archived":
        stmt = stmt.where(Host.deleted_at.is_not(None))
    elif f.state != "all":
        stmt = stmt.where(Host.deleted_at.is_(None))
        if f.state == "enabled":
            stmt = stmt.where(Host.enabled.is_(True))
        elif f.state == "disabled":
            stmt = stmt.where(Host.enabled.is_(False))
        elif f.state == "scheduled":
            pending = select(ScheduledAction.id).where(
                ScheduledAction.host_id == Host.id, ScheduledAction.status == "pending"
            )
            stmt = stmt.where(pending.exists())
        elif f.state == "no_internet":
            stmt = stmt.where(Host.no_internet.is_(True))
    for column, value in (
        (Host.router_id, f.router_id),
        (Host.dhcp_server_id, f.dhcp_server_id),
        (Floor.building_id, f.building_id),
        (Room.floor_id, f.floor_id),
        (Host.room_id, f.room_id),
        (Host.tariff_id, f.tariff_id),
    ):
        if value is not None:
            stmt = stmt.where(column == value)
    if f.isp == "none":
        stmt = stmt.where(Host.isp_id.is_(None))
    elif f.isp.isdigit():
        stmt = stmt.where(Host.isp_id == int(f.isp))
    if f.sync in SYNC_LABELS:
        stmt = stmt.where(Host.sync_status == f.sync)
    for variants in search_terms(f.q):
        stmt = stmt.where(or_(*(Host.search_text.contains(v, autoescape=True) for v in variants)))
    return stmt


def search(db: Session, f: HostFilter, page: int = 1) -> HostPage:
    base = _filtered(f)
    total = db.scalar(select(func.count()).select_from(base.with_only_columns(Host.id).subquery()))
    total = total or 0
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), pages)
    order = _SORTS.get(f.sort, _SORTS["hostname"])
    columns = [c.desc() if f.desc else c.asc() for c in order]
    stmt = (
        base.options(
            contains_eager(Host.room).contains_eager(Room.floor).contains_eager(Floor.building),
            contains_eager(Host.tariff),
            contains_eager(Host.isp),
        )
        .order_by(*columns, Host.id)
        .offset((page - 1) * PAGE_SIZE)
        .limit(PAGE_SIZE)
    )
    return HostPage(hosts=list(db.scalars(stmt)), total=total, page=page, pages=pages)
