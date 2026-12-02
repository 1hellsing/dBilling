"""Призначення IP: найменший вільний у діапазоні DHCP-сервера.

Зайнятий IP — у будь-якого неархівного хоста роутера в БД, у будь-якому lease, ARP
чи address-list на роутері (у тому числі чужому), шлюз або виключення.
"""

import ipaddress
from collections.abc import Callable
from dataclasses import dataclass, replace
from ipaddress import IPv4Address

from sqlalchemy import select
from sqlalchemy.orm import Session

from dbilling.catalog.routers import ClientFactory, connection, parse_excluded
from dbilling.crypto import SecretBox
from dbilling.models import DhcpServer, Host, Router
from dbilling.routeros.client import RouterOsClient

PROBE_TIMEOUT_SEC = 5.0

_SOURCES = {
    "/ip/dhcp-server/lease": ("lease", "server"),
    "/ip/arp": ("ARP", "interface"),
    "/ip/firewall/address-list": ("address-list", "list"),
}


@dataclass(frozen=True)
class RouterEntry:
    source: str  # lease | ARP | address-list
    ip: IPv4Address
    mac: str  # порожньо для address-list
    where: str  # DHCP-сервер, інтерфейс чи ім'я списку
    comment: str

    def describe(self) -> str:
        text = f"{self.source} {self.where}".strip()
        if self.mac:
            text += f", MAC {self.mac}"
        if self.comment:
            text += f", comment «{self.comment}»"
        return text

    def belongs_to(self, host_id: int | None) -> bool:
        return host_id is not None and self.comment.startswith(f"dbl:{host_id}:")


@dataclass(frozen=True)
class RouterSnapshot:
    entries: tuple[RouterEntry, ...]

    def busy(self, own_host_id: int | None) -> set[IPv4Address]:
        return {e.ip for e in self.entries if not e.belongs_to(own_host_id)}

    def foreign(self, own_host_id: int | None) -> list[RouterEntry]:
        return [e for e in self.entries if not e.belongs_to(own_host_id)]


Probe = Callable[[Router], RouterSnapshot]


def _single_ip(value: object) -> IPv4Address | None:
    """Лише одна адреса: підмережі, діапазони й DNS-імена в address-list не враховуються."""
    text = str(value or "").strip().removesuffix("/32")
    try:
        return IPv4Address(text)
    except ValueError:
        return None


def read_router(client: RouterOsClient) -> RouterSnapshot:
    entries: list[RouterEntry] = []
    for path, (source, where_key) in _SOURCES.items():
        props = f"address,mac-address,comment,{where_key}"
        for item in client.get_list(f"{path}?.proplist={props}"):
            ip = _single_ip(item.get("address"))
            if ip is None:
                continue
            entries.append(
                RouterEntry(
                    source=source,
                    ip=ip,
                    mac=str(item.get("mac-address") or "").upper(),
                    where=str(item.get(where_key) or ""),
                    comment=str(item.get("comment") or ""),
                )
            )
    return RouterSnapshot(tuple(entries))


def make_probe(box: SecretBox, factory: ClientFactory) -> Probe:
    def probe(router: Router) -> RouterSnapshot:
        conn = replace(connection(router, box), timeout_sec=PROBE_TIMEOUT_SEC)
        return read_router(factory(conn))

    return probe


def db_used(db: Session, router_id: int, exclude_host_id: int | None) -> dict[IPv4Address, str]:
    """IP неархівних хостів роутера → hostname."""
    stmt = select(Host.ip, Host.hostname).where(
        Host.router_id == router_id, Host.deleted_at.is_(None)
    )
    if exclude_host_id is not None:
        stmt = stmt.where(Host.id != exclude_host_id)
    return {IPv4Address(ip): name for ip, name in db.execute(stmt)}


def reserved_reason(d: DhcpServer, ip: IPv4Address) -> str | None:
    net = ipaddress.IPv4Network(d.subnet)
    if ip not in net:
        return f"поза підмережею {d.subnet}"
    if net.prefixlen < 31 and ip in (net.network_address, net.broadcast_address):
        return "адреса мережі або broadcast"
    if d.gateway and ip == IPv4Address(d.gateway):
        return "це шлюз"
    if any(a <= ip <= b for a, b in parse_excluded(d.excluded)):
        return "у виключеннях DHCP-сервера"
    return None


def suggest(
    d: DhcpServer,
    used: dict[IPv4Address, str],
    snapshot: RouterSnapshot | None,
    own_host_id: int | None,
) -> IPv4Address | None:
    busy = set(used)
    if snapshot is not None:
        busy |= snapshot.busy(own_host_id)
    start, end = int(IPv4Address(d.alloc_start)), int(IPv4Address(d.alloc_end))
    for n in range(start, end + 1):
        ip = IPv4Address(n)
        if ip not in busy and reserved_reason(d, ip) is None:
            return ip
    return None


@dataclass
class IpCheck:
    errors: list[str]
    warnings: list[str]


def check_manual(
    d: DhcpServer,
    ip: IPv4Address,
    mac: str,
    used: dict[IPv4Address, str],
    snapshot: RouterSnapshot | None,
    own_host_id: int | None,
) -> IpCheck:
    """IP, введений вручну: у підмережі, не зарезервований і вільний.

    На роутері IP зайнятий, якщо lease чи ARP з ним належить іншому MAC. Чужі записи
    з тим самим MAC (той самий ПК) і address-list — лише попередження: синхронізація
    їх не чіпає, прибрати їх треба вручну.
    """
    check = IpCheck(errors=[], warnings=[])
    reason = reserved_reason(d, ip)
    if reason:
        check.errors.append(f"IP {ip}: {reason}")
        return check
    if ip in used:
        check.errors.append(f"IP {ip} вже має хост «{used[ip]}»")
        return check
    return router_conflicts(snapshot, ip, mac, own_host_id)


def router_conflicts(
    snapshot: RouterSnapshot | None, ip: IPv4Address, mac: str, own_host_id: int | None
) -> IpCheck:
    """Чужі записи на роутері з цим IP чи MAC."""
    check = IpCheck(errors=[], warnings=[])
    if snapshot is None:
        return check
    for e in snapshot.foreign(own_host_id):
        if e.ip == ip:
            if e.mac and e.mac != mac:
                check.errors.append(
                    f"IP {ip} на роутері використовує інший пристрій: {e.describe()}"
                )
            else:
                check.warnings.append(f"На роутері вже є запис з IP {ip}: {e.describe()}")
        elif e.mac and e.mac == mac:
            check.warnings.append(
                f"На роутері вже є запис для цього MAC з іншим IP ({e.ip}): {e.describe()}"
            )
    return check
