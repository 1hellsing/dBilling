"""Роутери, їхні DHCP-сервери та канали ISP."""

import ipaddress
import ssl
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from dbilling.catalog.common import (
    Actor,
    ValidationFailed,
    only_changed,
    pydantic_errors,
    record,
    snapshot,
)
from dbilling.crypto import SecretBox
from dbilling.hosts import refs
from dbilling.models import DhcpServer, Host, Isp, Router
from dbilling.routeros import discovery
from dbilling.routeros.client import (
    RouterConnection,
    RouterError,
    RouterOsClient,
    validate_rest_url,
)
from dbilling.sync.jobs import mark_hosts_pending, request_sync

ClientFactory = Callable[[RouterConnection], RouterOsClient]

LIST_NAME_PATTERN = r"^[A-Za-z0-9_.\-]{1,63}$"
# Не пишуться в журнал як налаштування: секрети і стан.
_SECRET_FIELDS = (
    "password_enc",
    "ca_pem",
    "last_check_at",
    "last_check_ok",
    "last_check_info",
    "last_sync_at",
    "last_sync_status",
    "last_sync_error",
)

# Зміна цих налаштувань роутера потребує повної синхронізації.
_SYNC_FIELDS = {
    "queue_mode",
    "allow_list_name",
    "internal_list_name",
    "no_internet_list_name",
    "mangle_anchor_comment",
    "enabled",
}

ROUTER_LABELS = {
    "name": "Назва",
    "rest_url": "Адреса REST API",
    "username": "Користувач",
    "password": "Пароль",
    "ca_pem": "CA-сертифікат",
    "queue_mode": "Режим швидкості",
    "allow_list_name": "Address-list доступу",
    "internal_list_name": "Список внутрішніх мереж",
    "no_internet_list_name": "Address-list без інтернету",
    "mangle_anchor_comment": "Comment правила-якоря",
}
DHCP_LABELS = {
    "subnet": "Підмережа",
    "gateway": "Шлюз",
    "alloc_start": "Початок діапазону",
    "alloc_end": "Кінець діапазону",
    "excluded": "Виключення",
}
ISP_LABELS = {"name": "Назва", "routing_table": "Таблиця маршрутизації"}


def router_snapshot(r: Router) -> dict[str, Any]:
    data = snapshot(r, exclude=_SECRET_FIELDS)
    data["ca_pem"] = "задано" if r.ca_pem else ""
    return data


# --- Роутер ---


class RouterForm(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")

    name: str = Field(min_length=1, max_length=64)
    rest_url: str
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(default="", max_length=256)
    verify_tls: bool = True
    ca_pem: str = ""
    queue_mode: Literal["simple", "pcq"] = "simple"
    allow_list_name: str = Field(default="ALLOW", pattern=LIST_NAME_PATTERN)
    internal_list_name: str = Field(default="internal_networks", pattern=LIST_NAME_PATTERN)
    no_internet_list_name: str = Field(default="NO-INTERNET-ACCESS", pattern=LIST_NAME_PATTERN)
    mangle_anchor_comment: str = Field(default="dbl:anchor", min_length=1, max_length=128)
    enabled: bool = True

    @field_validator("rest_url")
    @classmethod
    def _url(cls, value: str) -> str:
        return validate_rest_url(value)

    @field_validator("ca_pem")
    @classmethod
    def _pem(cls, value: str) -> str:
        if value:
            if "-----BEGIN CERTIFICATE-----" not in value:
                raise ValueError("очікується сертифікат у форматі PEM")
            try:
                ssl.create_default_context(cadata=value)
            except (ssl.SSLError, ValueError) as exc:
                raise ValueError("сертифікат не читається") from exc
        return value

    @field_validator("mangle_anchor_comment")
    @classmethod
    def _anchor(cls, value: str) -> str:
        if any(c in value for c in '"\\\n\r'):
            raise ValueError("без лапок, \\ і переносів рядка")
        return value

    @model_validator(mode="after")
    def _distinct_lists(self) -> Self:
        names = (self.allow_list_name, self.internal_list_name, self.no_internet_list_name)
        if len(set(names)) != len(names):
            raise ValueError("списки доступу, внутрішніх мереж і без інтернету мають різнитися")
        return self


def list_routers(db: Session) -> Sequence[Router]:
    stmt = (
        select(Router)
        .options(selectinload(Router.dhcp_servers), selectinload(Router.isps))
        .order_by(Router.name)
    )
    return db.scalars(stmt).all()


def get_router(db: Session, router_id: int) -> Router:
    r = db.get(Router, router_id)
    if r is None:
        raise ValidationFailed(["роутер не знайдено"])
    return r


def _parse_router(data: dict[str, Any]) -> RouterForm:
    try:
        return RouterForm.model_validate(data)
    except ValidationError as exc:
        raise ValidationFailed(pydantic_errors(exc, ROUTER_LABELS)) from exc


def _unique_router_name(db: Session, name: str, exclude_id: int | None) -> None:
    q = select(Router.id).where(Router.name == name)
    if exclude_id is not None:
        q = q.where(Router.id != exclude_id)
    if db.scalar(q) is not None:
        raise ValidationFailed([f"роутер «{name}» вже існує"])


def create_router(db: Session, actor: Actor, box: SecretBox, data: dict[str, Any]) -> Router:
    form = _parse_router(data)
    if not form.password:
        raise ValidationFailed(["Пароль: обов'язковий для нового роутера"])
    _unique_router_name(db, form.name, None)
    values = form.model_dump(exclude={"password"})
    r = Router(**values, password_enc=box.encrypt(form.password))
    db.add(r)
    db.flush()
    record(db, actor, "router.create", "router", r.id, r.name, after=router_snapshot(r))
    db.commit()
    return r


def update_router(
    db: Session, actor: Actor, box: SecretBox, router_id: int, data: dict[str, Any]
) -> Router:
    r = get_router(db, router_id)
    form = _parse_router(data)
    _unique_router_name(db, form.name, r.id)
    before = router_snapshot(r)
    for key, value in form.model_dump(exclude={"password"}).items():
        setattr(r, key, value)
    after = router_snapshot(r)
    if form.password:
        # Сам пароль у журнал не пишемо — лише факт зміни.
        r.password_enc = box.encrypt(form.password)
        before["password"], after["password"] = "***", "змінено"
    old, new = only_changed(before, after)
    if new:
        record(db, actor, "router.update", "router", r.id, r.name, before=old, after=new)
        if set(new) & _SYNC_FIELDS:
            mark_hosts_pending(db, Host.router_id == r.id, "router", actor.username)
    db.commit()
    return r


def delete_router(db: Session, actor: Actor, router_id: int) -> None:
    r = get_router(db, router_id)
    refs.ensure_unused(db, Host.router_id == r.id)
    record(db, actor, "router.delete", "router", r.id, r.name, before=router_snapshot(r))
    db.delete(r)
    db.commit()


def connection(r: Router, box: SecretBox) -> RouterConnection:
    return RouterConnection(
        rest_url=r.rest_url,
        username=r.username,
        password=box.decrypt(r.password_enc),
        verify_tls=r.verify_tls,
        ca_pem=r.ca_pem,
    )


def check_router(
    db: Session, actor: Actor, box: SecretBox, router_id: int, client_factory: ClientFactory
) -> discovery.SystemInfo:
    """Перевіряє підключення; результат зберігає в роутері і пише в журнал."""
    r = get_router(db, router_id)
    now = datetime.now(UTC)
    try:
        info = discovery.system_info(client_factory(connection(r, box)))
    except Exception as exc:
        message = str(exc) if isinstance(exc, RouterError) else f"{type(exc).__name__}: {exc}"
        r.last_check_at, r.last_check_ok = now, False
        r.last_check_info = {"error": message}
        record(db, actor, "router.check", "router", r.id, r.name, result="error", error=message)
        db.commit()
        raise ValidationFailed([f"Не вдалося підключитися: {message}"]) from exc
    r.last_check_at, r.last_check_ok = now, True
    r.last_check_info = {
        "version": info.version,
        "board": info.board,
        "identity": info.identity,
        "uptime": info.uptime,
    }
    record(db, actor, "router.check", "router", r.id, r.name, details=r.last_check_info)
    db.commit()
    return info


def discover(
    db: Session, box: SecretBox, router_id: int, client_factory: ClientFactory
) -> tuple[list[discovery.DiscoveredDhcpServer], list[str]]:
    """DHCP-сервери і таблиці маршрутизації з роутера (лише читання)."""
    r = get_router(db, router_id)
    try:
        client = client_factory(connection(r, box))
        return discovery.dhcp_servers(client), discovery.routing_tables(client)
    except RouterError as exc:
        raise ValidationFailed([f"Не вдалося прочитати дані з роутера: {exc}"]) from exc
    except Exception as exc:
        raise ValidationFailed([f"Не вдалося прочитати дані з роутера: {exc}"]) from exc


# --- DHCP-сервери ---


def _ip(value: str, label: str) -> ipaddress.IPv4Address:
    try:
        return ipaddress.IPv4Address(value.strip())
    except ValueError as exc:
        raise ValueError(f"{label}: некоректна IPv4-адреса «{value}»") from exc


def parse_excluded(text: str) -> list[tuple[ipaddress.IPv4Address, ipaddress.IPv4Address]]:
    ranges = []
    for raw in text.replace(",", "\n").splitlines():
        line = raw.strip()
        if not line:
            continue
        if "-" in line:
            a, b = (p.strip() for p in line.split("-", 1))
            start, end = _ip(a, "Виключення"), _ip(b, "Виключення")
        else:
            start = end = _ip(line, "Виключення")
        if start > end:
            raise ValueError(f"Виключення: діапазон «{line}» задано навпаки")
        ranges.append((start, end))
    return ranges


class DhcpForm(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")

    subnet: str
    gateway: str = ""
    alloc_start: str
    alloc_end: str
    excluded: str = ""
    enabled: bool = True

    @model_validator(mode="after")
    def _check(self) -> Self:
        try:
            net = ipaddress.IPv4Network(self.subnet, strict=False)
        except ValueError as exc:
            raise ValueError(f"Підмережа: некоректне значення «{self.subnet}»") from exc
        self.subnet = str(net)
        hosts_first = net.network_address + (1 if net.prefixlen < 31 else 0)
        hosts_last = net.broadcast_address - (1 if net.prefixlen < 31 else 0)
        errors: list[str] = []
        if self.gateway:
            gw = _ip(self.gateway, "Шлюз")
            if gw not in net:
                errors.append("Шлюз: поза підмережею")
            self.gateway = str(gw)
        start, end = _ip(self.alloc_start, "Початок діапазону"), _ip(self.alloc_end, "Кінець")
        if not (hosts_first <= start <= hosts_last) or not (hosts_first <= end <= hosts_last):
            errors.append("Діапазон автопризначення: має бути в межах підмережі")
        if start > end:
            errors.append("Діапазон автопризначення: початок більший за кінець")
        self.alloc_start, self.alloc_end = str(start), str(end)
        for a, b in parse_excluded(self.excluded):
            if a not in net or b not in net:
                errors.append(f"Виключення: {a}–{b} поза підмережею")
        if errors:
            raise ValueError("; ".join(errors))
        return self


def _parse_dhcp(data: dict[str, Any]) -> DhcpForm:
    try:
        return DhcpForm.model_validate(data)
    except ValidationError as exc:
        raise ValidationFailed(pydantic_errors(exc, DHCP_LABELS)) from exc


def dhcp_defaults(d: discovery.DiscoveredDhcpServer) -> dict[str, Any]:
    """Початкові значення для імпорту: діапазон — уся підмережа (адмін звузить)."""
    if not d.subnet:
        return {}
    net = ipaddress.IPv4Network(d.subnet)
    if net.prefixlen >= 31:
        return {
            "subnet": d.subnet,
            "gateway": d.gateway,
            "alloc_start": str(net.network_address),
            "alloc_end": str(net.broadcast_address),
        }
    return {
        "subnet": d.subnet,
        "gateway": d.gateway,
        "alloc_start": str(net.network_address + 1),
        "alloc_end": str(net.broadcast_address - 1),
    }


def _dhcp_label(r: Router, d: DhcpServer) -> str:
    return f"{r.name} / {d.ros_name} {d.subnet}"


def _overlap_error(db: Session, router_id: int, subnet: str, exclude_id: int | None) -> str | None:
    """Мережі одного роутера не можуть перетинатися: IP має однозначно належати одній."""
    net = ipaddress.IPv4Network(subnet, strict=False)
    others = db.scalars(select(DhcpServer).where(DhcpServer.router_id == router_id))
    for other in others:
        if other.id == exclude_id:
            continue
        if ipaddress.IPv4Network(other.subnet, strict=False).overlaps(net):
            return f"підмережа {subnet} перетинається з «{other.ros_name}» {other.subnet}"
    return None


def parse_range(text: str) -> tuple[str, str]:
    """«192.168.55.10-192.168.55.200» → (початок, кінець); перевірка — у DhcpForm."""
    start, sep, end = text.partition("-")
    if not sep or not start.strip() or not end.strip():
        raise ValueError(f"діапазон «{text.strip()}» має бути у вигляді початок-кінець")
    return start.strip(), end.strip()


def default_range(d: discovery.DiscoveredDhcpServer) -> str:
    values = dhcp_defaults(d)
    return f"{values['alloc_start']}-{values['alloc_end']}" if values else ""


def import_dhcp(
    db: Session,
    actor: Actor,
    box: SecretBox,
    router_id: int,
    names: list[str],
    client_factory: ClientFactory,
    ranges: dict[str, str] | None = None,
) -> list[DhcpServer]:
    """Додає вибрані мережі DHCP-серверів.

    names — ключі `<сервер>|<підмережа>` (DiscoveredDhcpServer.key) або просто ім'я
    сервера — тоді всі його мережі. ranges — діапазон автопризначення за ключем
    (за замовчуванням уся підмережа).
    """
    r = get_router(db, router_id)
    discovered, _ = discover(db, box, router_id, client_factory)
    # Запит, а не r.dhcp_servers: колекція в сесії може бути застарілою.
    existing = {
        f"{name}|{subnet}"
        for name, subnet in db.execute(
            select(DhcpServer.ros_name, DhcpServer.subnet).where(DhcpServer.router_id == r.id)
        )
    }
    selected: list[discovery.DiscoveredDhcpServer] = []
    errors: list[str] = []
    for key in names:
        matches = [d for d in discovered if key in (d.key, d.name)]
        if not matches:
            errors.append(f"DHCP-сервер «{key.partition('|')[0]}» не знайдено на роутері")
        selected.extend(d for d in matches if d not in selected)
    created: list[DhcpServer] = []
    for d in selected:
        name = f"{d.name} {d.subnet}".strip()
        if d.key in existing:
            continue
        defaults = dhcp_defaults(d)
        if not defaults:
            errors.append(
                f"«{name}»: не вдалося визначити підмережу (немає /ip dhcp-server network"
                " і IP-адреси роутера на інтерфейсі сервера)"
            )
            continue
        text = (ranges or {}).get(d.key, "").strip()
        if text:
            try:
                defaults["alloc_start"], defaults["alloc_end"] = parse_range(text)
            except ValueError as exc:
                errors.append(f"«{name}»: {exc}")
                continue
        try:
            form = _parse_dhcp(defaults)
        except ValidationFailed as exc:
            errors.extend(f"«{name}»: {e}" for e in exc.errors)
            continue
        overlap = _overlap_error(db, r.id, form.subnet, None)
        if overlap:
            errors.append(f"«{name}»: {overlap}")
            continue
        server = DhcpServer(router_id=r.id, ros_name=d.name, interface=d.interface,
                            **form.model_dump())  # fmt: skip
        db.add(server)
        db.flush()
        record(db, actor, "dhcp_server.create", "dhcp_server", server.id, _dhcp_label(r, server),
               after=snapshot(server))  # fmt: skip
        created.append(server)
    if errors:
        db.rollback()
        raise ValidationFailed(errors)
    db.commit()
    return created


def update_dhcp(db: Session, actor: Actor, dhcp_id: int, data: dict[str, Any]) -> DhcpServer:
    d = db.get(DhcpServer, dhcp_id)
    if d is None:
        raise ValidationFailed(["DHCP-сервер не знайдено"])
    form = _parse_dhcp(data)
    overlap = _overlap_error(db, d.router_id, form.subnet, d.id)
    if overlap:
        raise ValidationFailed([overlap[0].upper() + overlap[1:]])
    before = snapshot(d)
    for key, value in form.model_dump().items():
        setattr(d, key, value)
    old, new = only_changed(before, snapshot(d))
    if new:
        record(db, actor, "dhcp_server.update", "dhcp_server", d.id, _dhcp_label(d.router, d),
               before=old, after=new)  # fmt: skip
    db.commit()
    return d


def delete_dhcp(db: Session, actor: Actor, dhcp_id: int) -> None:
    d = db.get(DhcpServer, dhcp_id)
    if d is None:
        raise ValidationFailed(["DHCP-сервер не знайдено"])
    refs.ensure_unused(db, Host.dhcp_server_id == d.id)
    record(db, actor, "dhcp_server.delete", "dhcp_server", d.id, _dhcp_label(d.router, d),
           before=snapshot(d))  # fmt: skip
    db.delete(d)
    db.commit()


# --- ISP ---


class IspForm(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")

    name: str = Field(min_length=1, max_length=64)
    routing_table: str = Field(pattern=r"^[\w.\-]{1,64}$")


def _parse_isp(data: dict[str, Any]) -> IspForm:
    try:
        return IspForm.model_validate(data)
    except ValidationError as exc:
        raise ValidationFailed(pydantic_errors(exc, ISP_LABELS)) from exc


def _unique_isp(db: Session, router_id: int, name: str, exclude_id: int | None) -> None:
    q = select(Isp.id).where(Isp.router_id == router_id, Isp.name == name)
    if exclude_id is not None:
        q = q.where(Isp.id != exclude_id)
    if db.scalar(q) is not None:
        raise ValidationFailed([f"ISP «{name}» на цьому роутері вже існує"])


def create_isp(db: Session, actor: Actor, router_id: int, data: dict[str, Any]) -> Isp:
    r = get_router(db, router_id)
    form = _parse_isp(data)
    _unique_isp(db, r.id, form.name, None)
    isp = Isp(router_id=r.id, **form.model_dump())
    db.add(isp)
    db.flush()
    record(db, actor, "isp.create", "isp", isp.id, f"{r.name} / {isp.name}", after=snapshot(isp))
    db.commit()
    return isp


def update_isp(db: Session, actor: Actor, isp_id: int, data: dict[str, Any]) -> Isp:
    isp = db.get(Isp, isp_id)
    if isp is None:
        raise ValidationFailed(["ISP не знайдено"])
    form = _parse_isp(data)
    _unique_isp(db, isp.router_id, form.name, isp.id)
    before = snapshot(isp)
    isp.name, isp.routing_table = form.name, form.routing_table
    old, new = only_changed(before, snapshot(isp))
    if new:
        record(db, actor, "isp.update", "isp", isp.id, f"{isp.router.name} / {isp.name}",
               before=old, after=new)  # fmt: skip
        if "name" in new:
            refs.reindex(db, Host.isp_id == isp.id)
        if "routing_table" in new:
            mark_hosts_pending(db, Host.isp_id == isp.id, "host", actor.username)
    db.commit()
    return isp


def delete_isp(db: Session, actor: Actor, isp_id: int) -> None:
    isp = db.get(Isp, isp_id)
    if isp is None:
        raise ValidationFailed(["ISP не знайдено"])
    refs.ensure_unused(db, Host.isp_id == isp.id)
    record(db, actor, "isp.delete", "isp", isp.id, f"{isp.router.name} / {isp.name}",
           before=snapshot(isp))  # fmt: skip
    db.delete(isp)
    db.commit()


def request_router_sync(db: Session, actor: Actor, router_id: int) -> Router:
    """Кнопка «Синхронізувати зараз»: повна перевірка роутера поза чергою інтервалу."""
    r = get_router(db, router_id)
    request_sync(db, r.id, "manual", actor.username)
    record(db, actor, "sync.requested", "router", r.id, r.name)
    db.commit()
    return r
