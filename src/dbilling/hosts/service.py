"""Зміни хостів. Кожна зміна — подія в журналі в тій самій транзакції."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from ipaddress import IPv4Address
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from dbilling.catalog.common import Actor, ValidationFailed, only_changed, pydantic_errors, record
from dbilling.catalog.custom_fields import list_fields
from dbilling.hosts import ipalloc
from dbilling.hosts.refs import location_label, search_text_for, searchable_fields
from dbilling.hosts.values import HOSTNAME_PATTERN, ip_num, normalize_mac, parse_custom
from dbilling.models import CustomField, DhcpServer, Host, Isp, Room, ScheduledAction, Tariff
from dbilling.sync.jobs import mark_pending, request_sync

LABELS = {
    "hostname": "Hostname",
    "mac": "MAC",
    "dhcp_server_id": "DHCP-сервер",
    "ip": "IP",
    "room_id": "Кабінет",
    "owner_name": "Відповідальний (ПІБ)",
    "tariff_id": "Профіль швидкості",
    "isp_id": "ISP",
    "no_internet": "Без виходу в інтернет",
    "notes": "Примітки",
}

# Повідомлення, що показуються на картці після збереження (у URL лише код).
NOTICE_UNCHECKED = "unchecked"
NOTICE_ROUTER_WARN = "router_warn"
NOTICE_ROUTER_FORCE = "router_force"
NOTICE_IP_CHANGED = "ip_changed"

# Зміна цих полів потребує синхронізації з роутером.
_ROUTER_FIELDS = (
    "hostname", "mac", "ip", "dhcp_server", "tariff", "isp", "no_internet", "enabled",
)  # fmt: skip


class HostForm(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="ignore")

    hostname: str = Field(pattern=HOSTNAME_PATTERN)
    mac: str
    dhcp_server_id: int
    ip: str = ""
    room_id: int
    owner_name: str = Field(min_length=1, max_length=255)
    tariff_id: int | None = None  # без профілю — лише хост без інтернету
    isp_id: int | None = None
    no_internet: bool = False
    notes: str = Field(default="", max_length=4000)

    @field_validator("mac")
    @classmethod
    def _mac(cls, value: str) -> str:
        return normalize_mac(value)

    @field_validator("isp_id", "tariff_id", mode="before")
    @classmethod
    def _optional_id(cls, value: Any) -> Any:
        return None if value in ("", "0", 0, None) else value

    @field_validator("ip")
    @classmethod
    def _ip(cls, value: str) -> str:
        if not value:
            return ""
        try:
            return str(IPv4Address(value))
        except ValueError as exc:
            raise ValueError("некоректна IPv4-адреса") from exc


@dataclass
class SaveResult:
    host: Host
    notices: list[str] = field(default_factory=list)


@dataclass
class _Refs:
    dhcp: DhcpServer
    room: Room
    tariff: Tariff | None
    isp: Isp | None


def host_snapshot(h: Host) -> dict[str, Any]:
    """Стан хоста для журналу: зрозумілі назви замість id."""
    return {
        "hostname": h.hostname,
        "mac": h.mac,
        "ip": h.ip,
        "dhcp_server": (
            f"{h.dhcp_server.router.name} / {h.dhcp_server.ros_name} {h.dhcp_server.subnet}"
        ),
        "location": location_label(h.room),
        "owner_name": h.owner_name,
        "tariff": h.tariff.name if h.tariff else "",
        "isp": h.isp.name if h.isp else "",
        "no_internet": h.no_internet,
        "notes": h.notes,
        "custom": dict(h.custom),
        "enabled": h.enabled,
    }


def _host_details(h: Host, **extra: Any) -> dict[str, Any]:
    # host_ip / host_mac — окремі поля в Graylog.
    return {"host_ip": h.ip, "host_mac": h.mac, **extra}


def get_host(db: Session, host_id: int) -> Host:
    h = db.get(Host, host_id)
    if h is None:
        raise ValidationFailed(["хост не знайдено"])
    return h


def _parse(
    data: dict[str, Any], fields: Sequence[CustomField], old_custom: dict[str, Any]
) -> tuple[HostForm | None, dict[str, Any], list[str]]:
    errors: list[str] = []
    form = None
    try:
        form = HostForm.model_validate(data)
    except ValidationError as exc:
        errors.extend(pydantic_errors(exc, LABELS))
    custom, custom_errors = parse_custom(fields, data, old_custom)
    errors.extend(custom_errors)
    return form, custom, errors


def _resolve(db: Session, form: HostForm, current: Host | None) -> _Refs:
    errors: list[str] = []
    dhcp = db.get(DhcpServer, form.dhcp_server_id)
    if dhcp is None:
        errors.append("DHCP-сервер не знайдено")
    elif not dhcp.enabled and (current is None or current.dhcp_server_id != dhcp.id):
        errors.append(f"DHCP-сервер «{dhcp.ros_name}» вимкнено в dBilling")
    room = db.get(Room, form.room_id)
    if room is None:
        errors.append("кабінет не знайдено")
    tariff = None
    if form.tariff_id is not None:
        tariff = db.get(Tariff, form.tariff_id)
        if tariff is None:
            errors.append("профіль швидкості не знайдено")
    elif not form.no_internet:
        errors.append("оберіть профіль швидкості (необов'язковий лише для хоста без інтернету)")
    isp = None
    if form.isp_id is not None:
        isp = db.get(Isp, form.isp_id)
        if isp is None:
            errors.append("ISP не знайдено")
        elif dhcp is not None and isp.router_id != dhcp.router_id:
            errors.append(f"ISP «{isp.name}» належить іншому роутеру, ніж DHCP-сервер")
    if errors or dhcp is None or room is None:
        raise ValidationFailed(errors)
    return _Refs(dhcp=dhcp, room=room, tariff=tariff, isp=isp)


def _check_mac(db: Session, mac: str, own_id: int | None) -> None:
    stmt = select(Host.id, Host.hostname).where(Host.mac == mac, Host.deleted_at.is_(None))
    if own_id is not None:
        stmt = stmt.where(Host.id != own_id)
    row = db.execute(stmt).first()
    if row is not None:
        raise ValidationFailed([f"MAC {mac} вже має хост «{row.hostname}» (#{row.id})"])


def _probe_router(
    dhcp: DhcpServer, probe: ipalloc.Probe
) -> tuple[ipalloc.RouterSnapshot | None, str | None]:
    """Дані з роутера або (None, причина), якщо прочитати не вдалося."""
    router = dhcp.router
    if not router.enabled:
        return None, "роутер вимкнено в dBilling"
    try:
        return probe(router), None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


@dataclass
class _IpChoice:
    ip: str
    notices: list[str]
    details: dict[str, Any]


def _choose_ip(
    db: Session,
    dhcp: DhcpServer,
    wanted: str,
    mac: str,
    current: Host | None,
    probe: ipalloc.Probe,
    force: bool = False,
) -> _IpChoice:
    own_id = current.id if current is not None else None
    snapshot, unreachable = _probe_router(dhcp, probe)
    notices: list[str] = []
    details: dict[str, Any] = {}
    if unreachable:
        notices.append(NOTICE_UNCHECKED)
        details["router_check"] = f"не виконано: {unreachable}"
    used = ipalloc.db_used(db, dhcp.router_id, own_id)
    if wanted:
        ip = IPv4Address(wanted)
        check = ipalloc.check_manual(dhcp, ip, mac, used, snapshot, own_id)
    else:
        found = ipalloc.suggest(dhcp, used, snapshot, own_id)
        if found is None:
            raise ValidationFailed(
                [f"У діапазоні {dhcp.alloc_start}–{dhcp.alloc_end} немає вільних IP"]
            )
        ip = found
        check = ipalloc.router_conflicts(snapshot, ip, mac, own_id)
    if force:
        # Чужі записи з цим IP буде перезаписано — це лише попередження.
        check.warnings[:0] = check.errors
        check.errors = []
    if check.errors:
        raise ValidationFailed(check.errors)
    if check.warnings:
        notices.append(NOTICE_ROUTER_FORCE if force else NOTICE_ROUTER_WARN)
        details["router_warnings"] = check.warnings
    return _IpChoice(ip=str(ip), notices=notices, details=details)


def _queue_sync(db: Session, h: Host, actor: Actor, *other_routers: int) -> None:
    """Хост чекає синхронізації; його роутер (і попередній, якщо змінився) — у черзі."""
    mark_pending(h)
    for router_id in sorted({h.router_id, *other_routers}):
        request_sync(db, router_id, "host", actor.username, host_id=h.id)


def _commit(db: Session) -> None:
    """Остаточну унікальність MAC/IP гарантує БД (два адміністратори одночасно)."""
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        message = str(exc.orig).lower()
        if "mac" in message:
            raise ValidationFailed(["цей MAC щойно зайняв інший хост"]) from exc
        if "ip" in message:
            raise ValidationFailed(["цей IP щойно зайняв інший хост — збережіть ще раз"]) from exc
        raise


def _apply(h: Host, form: HostForm, refs: _Refs, custom: dict[str, Any], ip: str) -> None:
    h.hostname = form.hostname
    h.mac = form.mac
    h.dhcp_server = refs.dhcp
    h.router = refs.dhcp.router
    h.ip = ip
    h.ip_num = ip_num(ip)
    h.room = refs.room
    h.owner_name = form.owner_name
    h.tariff = refs.tariff
    h.isp = refs.isp
    h.no_internet = form.no_internet
    h.notes = form.notes
    h.custom = custom


def create_host(
    db: Session, actor: Actor, data: dict[str, Any], probe: ipalloc.Probe
) -> SaveResult:
    fields = list_fields(db)
    form, custom, errors = _parse(data, fields, {})
    if errors or form is None:
        raise ValidationFailed(errors)
    refs = _resolve(db, form, None)
    _check_mac(db, form.mac, None)
    force = bool(data.get("force_overwrite"))
    choice = _choose_ip(db, refs.dhcp, form.ip, form.mac, None, probe, force)
    if force:
        choice.details["force_overwrite"] = True
    now = datetime.now(UTC)
    h = Host(
        enabled=True,
        binding_mode="mac",
        sync_status="pending",
        sync_rev=0,
        created_at=now,
        created_by=actor.username,
        updated_at=now,
        updated_by=actor.username,
    )
    _apply(h, form, refs, custom, choice.ip)
    h.force_overwrite = force
    h.search_text = search_text_for(h, searchable_fields(db))
    db.add(h)
    db.flush()
    _queue_sync(db, h, actor)
    record(db, actor, "host.create", "host", h.id, h.hostname, after=host_snapshot(h),
           details=_host_details(h, **choice.details))  # fmt: skip
    _commit(db)
    return SaveResult(h, choice.notices)


def update_host(
    db: Session, actor: Actor, host_id: int, data: dict[str, Any], probe: ipalloc.Probe
) -> SaveResult:
    h = get_host(db, host_id)
    if h.archived:
        raise ValidationFailed(["хост в архіві: спершу відновіть його"])
    fields = list_fields(db)
    form, custom, errors = _parse(data, fields, h.custom)
    if errors or form is None:
        raise ValidationFailed(errors)
    refs = _resolve(db, form, h)
    _check_mac(db, form.mac, h.id)
    force = bool(data.get("force_overwrite"))
    # Роутер перевіряється лише тоді, коли змінюється щось, від чого залежить IP.
    same_place = form.ip == h.ip and refs.dhcp.id == h.dhcp_server_id and form.mac == h.mac
    if same_place:
        choice = _IpChoice(ip=h.ip, notices=[], details={})
    else:
        choice = _choose_ip(db, refs.dhcp, form.ip, form.mac, h, probe, force)
    before = host_snapshot(h)
    old_router_id = h.router_id
    _apply(h, form, refs, custom, choice.ip)
    old, new = only_changed(before, host_snapshot(h))
    if not new and not force:
        db.rollback()
        return SaveResult(h, [])
    if new:
        h.search_text = search_text_for(h, searchable_fields(db))
        h.updated_at, h.updated_by = datetime.now(UTC), actor.username
        if any(k in new for k in _ROUTER_FIELDS):
            _queue_sync(db, h, actor, old_router_id)
        record(db, actor, "host.update", "host", h.id, h.hostname, before=old, after=new,
               details=_host_details(h, **choice.details))  # fmt: skip
    if force:
        _mark_force(db, actor, h)
    _commit(db)
    return SaveResult(h, choice.notices)


def suggest_ip(
    db: Session, dhcp_server_id: int, mac: str, host_id: int | None, probe: ipalloc.Probe
) -> tuple[str, list[str], list[str]]:
    """Перший вільний IP для форми (нічого не зберігає): (ip, повідомлення, попередження)."""
    dhcp = db.get(DhcpServer, dhcp_server_id)
    if dhcp is None:
        raise ValidationFailed(["оберіть DHCP-сервер"])
    current = db.get(Host, host_id) if host_id is not None else None
    try:
        norm_mac = normalize_mac(mac) if mac.strip() else ""
    except ValueError:
        norm_mac = ""
    choice = _choose_ip(db, dhcp, "", norm_mac, current, probe)
    info = [f"Вільний IP: {choice.ip}"]
    if NOTICE_UNCHECKED in choice.notices:
        info.append(
            "Роутер не вдалося прочитати "
            f"({choice.details.get('router_check', '')}); IP перевірено лише за базою."
        )
    return choice.ip, info, list(choice.details.get("router_warnings", []))


def set_tariff(
    db: Session, actor: Actor, host_id: int, tariff_id: int, *, extra: dict[str, Any] | None = None
) -> bool:
    """Змінити профіль швидкості (запланована дія). False — профіль уже такий."""
    h = get_host(db, host_id)
    if h.archived:
        raise ValidationFailed(["хост в архіві"])
    tariff = db.get(Tariff, tariff_id)
    if tariff is None:
        raise ValidationFailed(["профіль швидкості не знайдено"])
    if h.tariff_id == tariff.id:
        return False
    old = h.tariff.name if h.tariff else ""
    h.tariff = tariff
    h.search_text = search_text_for(h, searchable_fields(db))
    h.updated_at, h.updated_by = datetime.now(UTC), actor.username
    _queue_sync(db, h, actor)
    record(db, actor, "host.update", "host", h.id, h.hostname, before={"tariff": old},
           after={"tariff": tariff.name}, details=_host_details(h, **(extra or {})))  # fmt: skip
    return True


def set_enabled(
    db: Session, actor: Actor, host_id: int, enabled: bool, *, extra: dict[str, Any] | None = None
) -> Host:
    """Увімкнути / вимкнути. extra — додатково в журнал (наприклад, запланована дія)."""
    h = get_host(db, host_id)
    if h.archived:
        raise ValidationFailed(["хост в архіві"])
    if h.enabled != enabled:
        h.enabled = enabled
        _queue_sync(db, h, actor)
        h.updated_at, h.updated_by = datetime.now(UTC), actor.username
        action = "host.enable" if enabled else "host.disable"
        record(db, actor, action, "host", h.id, h.hostname, before={"enabled": not enabled},
               after={"enabled": enabled}, details=_host_details(h, **(extra or {})))  # fmt: skip
    db.commit()
    return h


def archive_host(db: Session, actor: Actor, host_id: int) -> Host:
    """М'яке видалення: хост зникає зі списку, його MAC і IP звільняються."""
    h = get_host(db, host_id)
    if h.archived:
        return h
    now = datetime.now(UTC)
    h.deleted_at, h.deleted_by = now, actor.username
    h.updated_at, h.updated_by = now, actor.username
    _queue_sync(db, h, actor)
    cancelled = _cancel_schedules(db, h, actor, now)
    extra = {"cancelled_schedules": cancelled} if cancelled else {}
    record(db, actor, "host.delete", "host", h.id, h.hostname, before=host_snapshot(h),
           details=_host_details(h, **extra))  # fmt: skip
    db.commit()
    return h


def _cancel_schedules(db: Session, h: Host, actor: Actor, now: datetime) -> list[int]:
    """Заплановані дії архівного хоста втрачають сенс — скасовуються разом з архівуванням."""
    pending = db.scalars(
        select(ScheduledAction).where(
            ScheduledAction.host_id == h.id, ScheduledAction.status == "pending"
        )
    ).all()
    for a in pending:
        a.status, a.outcome = "cancelled", "хост перенесено в архів"
        a.executed_at, a.executed_by = now, actor.username
    return [a.id for a in pending]


def restore_host(db: Session, actor: Actor, host_id: int, probe: ipalloc.Probe) -> SaveResult:
    """Повернення з архіву. Якщо IP за цей час зайняли — призначається новий."""
    h = get_host(db, host_id)
    if not h.archived:
        return SaveResult(h, [])
    _check_mac(db, h.mac, h.id)
    notices: list[str] = []
    details: dict[str, Any] = {}
    used = ipalloc.db_used(db, h.router_id, h.id)
    if IPv4Address(h.ip) in used:
        choice = _choose_ip(db, h.dhcp_server, "", h.mac, h, probe)
        details = {"ip_changed": {"from": h.ip, "to": choice.ip}, **choice.details}
        h.ip, h.ip_num = choice.ip, ip_num(choice.ip)
        h.search_text = search_text_for(h, searchable_fields(db))
        notices = [NOTICE_IP_CHANGED, *choice.notices]
    now = datetime.now(UTC)
    h.deleted_at, h.deleted_by = None, None
    h.updated_at, h.updated_by = now, actor.username
    _queue_sync(db, h, actor)
    record(db, actor, "host.restore", "host", h.id, h.hostname, after=host_snapshot(h),
           details=_host_details(h, **details))  # fmt: skip
    _commit(db)
    return SaveResult(h, notices)


def purge_host(db: Session, actor: Actor, host_id: int) -> None:
    """Остаточне видалення архівного хоста (повні дані лишаються в журналі)."""
    h = get_host(db, host_id)
    if not h.archived:
        raise ValidationFailed(["остаточно видалити можна лише хост з архіву"])
    record(db, actor, "host.purge", "host", h.id, h.hostname, before=host_snapshot(h),
           details=_host_details(h))  # fmt: skip
    db.delete(h)
    request_sync(db, h.router_id, "host", actor.username, host_id=h.id)
    db.commit()


def _mark_force(db: Session, actor: Actor, h: Host) -> None:
    h.force_overwrite = True
    _queue_sync(db, h, actor)
    record(db, actor, "host.force_overwrite", "host", h.id, h.hostname, details=_host_details(h))


def force_overwrite(db: Session, actor: Actor, host_id: int) -> Host:
    """Кнопка на картці: наступна синхронізація перезапише чужі записи з IP чи MAC хоста."""
    h = get_host(db, host_id)
    if h.archived:
        raise ValidationFailed(["хост в архіві"])
    _mark_force(db, actor, h)
    db.commit()
    return h


def request_host_sync(db: Session, actor: Actor, host_id: int) -> Host:
    """Кнопка «Синхронізувати»: перевірити й виправити об'єкти хоста на роутері зараз."""
    h = get_host(db, host_id)
    request_sync(db, h.router_id, "manual", actor.username, host_id=h.id)
    record(db, actor, "sync.requested", "host", h.id, h.hostname, details=_host_details(h))
    db.commit()
    return h
