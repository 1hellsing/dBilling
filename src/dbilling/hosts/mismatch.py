"""Невідповідності: DHCP lease на роутері, для яких немає хоста в dBilling.

Розглядаються lease DHCP-серверів, імпортованих у dBilling, які створив не dBilling
(статичні вручну чи Ubilling, а також динамічні) і чий MAC не має неархівного хоста.
Для кожного показуються пов'язані чужі записи: ARP, simple queue, mangle, address-list.

«Видалити» прибирає з роутера lease і пов'язані статичні чужі записи. Записи dBilling,
правило-якір, список внутрішніх мереж і черги, що обмежують ще й інші адреси, не чіпаються.
"""

import ipaddress
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from dbilling import audit
from dbilling.catalog.common import Actor, ValidationFailed
from dbilling.catalog.routers import ClientFactory, connection
from dbilling.crypto import SecretBox
from dbilling.hosts.vendor import RANDOM, mac_vendor
from dbilling.models import DhcpServer, Host, Router
from dbilling.routeros.client import RouterError, RouterOsClient
from dbilling.sync import apply, ros
from dbilling.sync.plan import Op
from dbilling.sync.ros import Owner

READ_TIMEOUT_SEC = 10.0
NOTE = "невідповідність: прибрано з роутера"

# Списки адрес і черги можуть бути великими — лише потрібні поля.
_READ = {
    ros.LEASE: "",
    ros.ARP: "",
    ros.SIMPLE_QUEUE: ".id,name,target,comment,disabled,dynamic",
    ros.MANGLE: ".id,chain,action,src-address,dst-address,comment,disabled,dynamic",
    ros.ADDRESS_LIST: ".id,list,address,comment,disabled,dynamic",
}

State = dict[str, list[dict[str, Any]]]
Found = list[tuple[str, dict[str, Any]]]


@dataclass
class Mismatch:
    router_id: int
    router_name: str
    server: str
    ip: str
    mac: str
    vendor: str
    hostname: str  # host-name, який повідомив пристрій
    last_seen: str
    status: str
    dynamic: bool
    disabled: bool
    comment: str
    queues: list[str] = field(default_factory=list)
    arp: list[str] = field(default_factory=list)
    mangle: list[str] = field(default_factory=list)
    lists: list[str] = field(default_factory=list)
    dhcp_server_id: int | None = None  # мережа dBilling для «Внести в БД»
    ip_owner: str = ""  # хост dBilling, якому вже належить цей IP
    archived: tuple[str, ...] = ()  # архівні хости з цим MAC
    no_internet: bool = False  # IP у списку заборони інтернету

    @property
    def random_mac(self) -> bool:
        return self.vendor == RANDOM

    @property
    def ip_sort(self) -> int:
        return _ip_key(self.ip)[0]

    @property
    def last_seen_sort(self) -> str:
        """Секунди для сортування; "" — ніколи не бачили (у кінець списку)."""
        sec = ros.duration_seconds(self.last_seen)
        return "" if sec is None else str(int(sec))


@dataclass
class Report:
    items: list[Mismatch] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _read(client: RouterOsClient) -> State:
    return {
        path: client.get_list(f"{path}?.proplist={props}" if props else path)
        for path, props in _READ.items()
    }


def _client(r: Router, box: SecretBox, factory: ClientFactory) -> RouterOsClient:
    return factory(replace(connection(r, box), timeout_sec=READ_TIMEOUT_SEC))


def _mac(item: dict[str, Any]) -> str:
    return str(item.get("mac-address", "") or "").upper()


def _lease_ip(item: dict[str, Any]) -> str:
    return str(item.get("address") or item.get("active-address") or "").strip()


def _targets(item: dict[str, Any]) -> list[str]:
    return [t for t in ros.normalize("target", item.get("target")).split(",") if t]


def related(r: Router, state: State, ip: str, mac: str, server: str) -> Found:
    """Чужі записи на роутері з IP чи MAC пристрою (без записів dBilling)."""
    found: Found = []
    for path in (ros.LEASE, ros.ARP, ros.SIMPLE_QUEUE, ros.MANGLE, ros.ADDRESS_LIST):
        for item in state.get(path, []):
            if ros.owned_tag(path, item, r.allow_list_name, r.no_internet_list_name):
                continue
            if path == ros.LEASE:
                hit = item.get("server") == server and (
                    _lease_ip(item) == ip or (bool(mac) and _mac(item) == mac)
                )
            elif path == ros.ARP:
                hit = item.get("address") == ip or (bool(mac) and _mac(item) == mac)
            elif path == ros.SIMPLE_QUEUE:
                hit = ip in _targets(item)
            elif path == ros.MANGLE:
                hit = str(item.get("comment", "")) != r.mangle_anchor_comment and ip in (
                    ros.normalize("src-address", item.get("src-address")),
                    ros.normalize("dst-address", item.get("dst-address")),
                )
            else:
                hit = (
                    item.get("list") != r.internal_list_name
                    and ros.normalize("address", item.get("address")) == ip
                )
            if hit:
                found.append((path, item))
    return found


def _network(servers: Iterable[DhcpServer], name: str, ip: str) -> int | None:
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError:
        return None
    for d in servers:
        if d.enabled and d.ros_name == name and addr in ipaddress.IPv4Network(d.subnet):
            return d.id
    return None


def _describe_row(m: Mismatch, r: Router, found: Found) -> None:
    for path, item in found:
        dyn = ros.is_dynamic(item)
        if path == ros.ARP:
            kind = "динамічний" if dyn else "статичний"
            other = _mac(item)
            if other and other != m.mac:
                kind += f" (MAC {other})"
            elif item.get("address") != m.ip:
                kind += f" (IP {item.get('address', '')})"
            m.arp.append(kind)
        elif path == ros.SIMPLE_QUEUE:
            name = str(item.get("name", "") or item.get(".id"))
            if len(_targets(item)) > 1:
                name += " (і інші адреси)"
            m.queues.append(name)
        elif path == ros.MANGLE:
            text = f"{item.get('chain', '')} {item.get('action', '')}".strip()
            if item.get("comment"):
                text += f" «{item['comment']}»"
            m.mangle.append(text)
        elif path == ros.ADDRESS_LIST:
            name = str(item.get("list", ""))
            m.lists.append(f"{name} (динамічний)" if dyn else name)
            if name == r.no_internet_list_name:
                m.no_internet = True


def find(db: Session, box: SecretBox, factory: ClientFactory) -> Report:
    routers = db.scalars(
        select(Router)
        .where(Router.enabled.is_(True))
        .options(selectinload(Router.dhcp_servers))
        .order_by(Router.name)
    ).all()
    hosts = db.execute(
        select(Host.mac, Host.hostname, Host.ip, Host.router_id, Host.deleted_at)
    ).all()
    active_macs = {h.mac for h in hosts if h.deleted_at is None}
    archived: dict[str, list[str]] = {}
    ips: dict[tuple[int, str], str] = {}
    for h in hosts:
        if h.deleted_at is None:
            ips[(h.router_id, h.ip)] = h.hostname
        else:
            archived.setdefault(h.mac, []).append(h.hostname)

    report = Report()
    for r in routers:
        names = {d.ros_name for d in r.dhcp_servers if d.enabled}
        if not names:
            continue
        try:
            state = _read(_client(r, box, factory))
        except RouterError as exc:
            report.errors.append(f"{r.name}: {exc}")
            continue
        except Exception as exc:
            report.errors.append(f"{r.name}: {type(exc).__name__}: {exc}")
            continue
        for lease in state[ros.LEASE]:
            server = str(lease.get("server", ""))
            mac = _mac(lease)
            ip = _lease_ip(lease)
            if server not in names or not ip or mac in active_macs:
                continue
            if ros.owned_tag(ros.LEASE, lease, r.allow_list_name, r.no_internet_list_name):
                continue
            m = Mismatch(
                router_id=r.id,
                router_name=r.name,
                server=server,
                ip=ip,
                mac=mac,
                vendor=mac_vendor(mac) if mac else "",
                hostname=str(lease.get("host-name", "") or ""),
                last_seen=str(lease.get("last-seen", "") or ""),
                status=str(lease.get("status", "") or ""),
                dynamic=ros.is_dynamic(lease),
                disabled=ros.normalize("disabled", lease.get("disabled")),
                comment=str(lease.get("comment", "") or ""),
                dhcp_server_id=_network(r.dhcp_servers, server, ip),
                ip_owner=ips.get((r.id, ip), ""),
                archived=tuple(sorted(archived.get(mac, []))),
            )
            found = [(p, i) for p, i in related(r, state, ip, mac, server) if p != ros.LEASE]
            _describe_row(m, r, found)
            report.items.append(m)
    report.items.sort(key=lambda m: (m.router_name, _ip_key(m.ip)))
    return report


def _ip_key(ip: str) -> tuple[int, str]:
    try:
        return int(ipaddress.IPv4Address(ip)), ip
    except ValueError:
        return 0, ip


_HOSTNAME_BAD = re.compile(r"[^A-Za-z0-9._\-]+")


def suggest_hostname(name: str) -> str:
    """host-name пристрою → допустимий hostname dBilling ("" — якщо нічого не лишилось)."""
    return _HOSTNAME_BAD.sub("-", name.strip()).strip("-.")[:63]


@dataclass
class DeleteResult:
    ops: list[Op]
    skipped: list[str]

    @property
    def errors(self) -> list[str]:
        return [f"{ros.LABELS[o.path]}: {o.error}" for o in self.ops if o.error]


def delete(
    db: Session,
    actor: Actor,
    box: SecretBox,
    factory: ClientFactory,
    router_id: int,
    ip: str,
    mac: str,
    server: str,
) -> DeleteResult:
    """Прибрати з роутера lease пристрою без хоста в dBilling і пов'язані чужі записи."""
    r = db.get(Router, router_id)
    if r is None or not r.enabled:
        raise ValidationFailed(["роутер не знайдено або вимкнено в dBilling"])
    mac = mac.upper()
    owner = db.scalar(
        select(Host.hostname).where(Host.mac == mac, Host.deleted_at.is_(None))
    ) if mac else None  # fmt: skip
    if owner:
        raise ValidationFailed(
            [f"MAC {mac} уже має хост «{owner}» у dBilling — тут його не видалити"]
        )
    try:
        client = _client(r, box, factory)
        state = _read(client)
    except RouterError as exc:
        raise ValidationFailed([f"Не вдалося прочитати роутер: {exc}"]) from exc
    found = related(r, state, ip, mac, server)
    if not any(p == ros.LEASE for p, _ in found):
        raise ValidationFailed([f"На роутері вже немає lease {ip} / {mac} — оновіть сторінку"])

    ops: list[Op] = []
    skipped: list[str] = []
    label = f"{ip} {mac}".strip()
    for path, item in sorted(found, key=lambda f: ros.REMOVE_ORDER.index(f[0])):
        if path != ros.LEASE and ros.is_dynamic(item):
            continue  # динамічні ARP / address-list роутер прибере сам
        if path == ros.SIMPLE_QUEUE and len(_targets(item)) > 1:
            skipped.append(f"simple queue «{item.get('name', '')}» обмежує й інші адреси")
            continue
        ops.append(Op("remove", path, Owner("host", 0), label, ros_id=str(item.get(".id")),
                      before=dict(item), actual=dict(item), note=NOTE))  # fmt: skip
    failure = None
    try:
        apply.execute(client, ops)
        ops += apply.drop_connections(client, ops, r.allow_list_name, r.no_internet_list_name)
    except RouterError as exc:
        failure = str(exc)
    result = DeleteResult(ops=ops, skipped=skipped)
    errors = result.errors + ([failure] if failure else [])
    audit.record(
        db,
        actor=actor.username,
        actor_role=actor.role,
        actor_ip=actor.ip,
        action="mismatch.delete",
        object_type="router",
        object_id=r.id,
        object_label=r.name,
        router_ops=[o.to_log() for o in ops if o.done or o.error],
        details={"host_ip": ip, "host_mac": mac, "server": server,
                 **({"skipped": skipped} if skipped else {})},
        result="error" if errors else "ok",
        error="; ".join(errors) or None,
    )  # fmt: skip
    db.commit()
    if failure:
        raise ValidationFailed([f"Роутер перервав видалення: {failure}"])
    return result
