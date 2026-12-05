"""MAC-адреси, що просять IP у DHCP-сервера, але не отримують його.

Джерело — лог роутера (/log, усі буфери: memory і найновіші записи disk-дій),
куди потрапляють повідомлення теми dhcp,debug на кшталт:

    DHCP-2 received discover id 536966595 from 0.0.0.0 '1:c0:47:e:23:72:c8'

У лапках — client-id: "1:" (тип Ethernet) і MAC без ведучих нулів. Пристрої з
client-id не на основі MAC (DUID тощо) пропускаються — MAC з такого запису не взяти.

Показуються лише MAC, яких немає серед неархівних хостів dBilling і в жодному
увімкненому lease роутера, для DHCP-серверів, імпортованих у dBilling.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from dbilling.catalog.routers import ClientFactory, connection
from dbilling.crypto import SecretBox
from dbilling.hosts.values import normalize_mac
from dbilling.hosts.vendor import RANDOM, mac_vendor
from dbilling.models import Host, Router
from dbilling.routeros.client import RouterError

READ_TIMEOUT_SEC = 5.0

_REQUEST_RE = re.compile(
    r"(?:^|\s)(?P<server>\S+) received (?:discover|request)\b.*'(?P<cid>[0-9A-Fa-f:]+)'\s*$"
)


def client_id_mac(client_id: str) -> str | None:
    """'1:c0:47:e:23:72:c8' або 'c0:47:0e:23:72:c8' → C0:47:0E:23:72:C8; інакше None."""
    parts = client_id.split(":")
    if len(parts) == 7 and parts[0] in ("1", "01"):
        parts = parts[1:]
    if len(parts) != 6 or not all(1 <= len(p) <= 2 for p in parts):
        return None
    try:
        return normalize_mac("".join(p.zfill(2) for p in parts))
    except ValueError:
        return None


@dataclass
class Seen:
    mac: str
    server: str
    last_seen: str
    count: int = 0
    order: int = 0


def parse_log(entries: Iterable[dict[str, Any]]) -> list[Seen]:
    """Запити DHCP з логу, по одному на (сервер, MAC); найсвіжіші — першими."""
    seen: dict[tuple[str, str], Seen] = {}
    for n, entry in enumerate(entries):
        if "dhcp" not in str(entry.get("topics", "")).split(","):
            continue
        match = _REQUEST_RE.search(str(entry.get("message", "")))
        if not match:
            continue
        mac = client_id_mac(match["cid"])
        if mac is None:
            continue
        key = (match["server"], mac)
        item = seen.setdefault(key, Seen(mac=mac, server=match["server"], last_seen=""))
        item.count += 1
        item.order = n
        item.last_seen = str(entry.get("time", ""))
    return sorted(seen.values(), key=lambda s: s.order, reverse=True)


def leased_macs(leases: Iterable[dict[str, Any]]) -> set[str]:
    macs = set()
    for lease in leases:
        if str(lease.get("disabled", "false")) == "true":
            continue
        try:
            macs.add(normalize_mac(str(lease.get("mac-address", ""))))
        except ValueError:
            continue
    return macs


@dataclass(frozen=True)
class Candidate:
    mac: str
    router_name: str
    server: str
    dhcp_server_id: int
    last_seen: str
    count: int
    archived: tuple[str, ...] = ()  # hostname архівних хостів з цим MAC
    vendor: str = ""  # виробник за MAC ("" — невідомий)

    @property
    def random_mac(self) -> bool:
        return self.vendor == RANDOM


@dataclass
class Found:
    candidates: list[Candidate] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    requests: int = 0  # скільки DHCP-запитів знайдено в логах загалом


def find_unknown(db: Session, box: SecretBox, factory: ClientFactory) -> Found:
    routers = db.scalars(
        select(Router)
        .where(Router.enabled.is_(True))
        .options(selectinload(Router.dhcp_servers))
        .order_by(Router.name)
    ).all()
    hosts = db.execute(select(Host.mac, Host.hostname, Host.deleted_at)).all()
    active = {mac for mac, _, deleted in hosts if deleted is None}
    archived: dict[str, list[str]] = {}
    for mac, hostname, deleted in hosts:
        if deleted is not None:
            archived.setdefault(mac, []).append(hostname)

    found = Found()
    for r in routers:
        # Сервер з кількома мережами: яку саме, з логу не видно — мережу вибирає адмін (0).
        servers: dict[str, int] = {}
        for d in r.dhcp_servers:
            if d.enabled:
                servers[d.ros_name] = 0 if d.ros_name in servers else d.id
        if not servers:
            continue
        try:
            client = factory(replace(connection(r, box), timeout_sec=READ_TIMEOUT_SEC))
            log = client.get_list("/log?.proplist=time,topics,message")
            leases = client.get_list("/ip/dhcp-server/lease?.proplist=mac-address,disabled")
        except RouterError as exc:
            found.errors.append(f"{r.name}: {exc}")
            continue
        except Exception as exc:
            found.errors.append(f"{r.name}: {type(exc).__name__}: {exc}")
            continue
        seen = parse_log(log)
        found.requests += sum(s.count for s in seen)
        busy = active | leased_macs(leases)
        found.candidates.extend(
            Candidate(
                mac=s.mac,
                router_name=r.name,
                server=s.server,
                dhcp_server_id=servers[s.server],
                last_seen=s.last_seen,
                count=s.count,
                archived=tuple(sorted(archived.get(s.mac, []))),
                vendor=mac_vendor(s.mac),
            )
            for s in seen
            if s.server in servers and s.mac not in busy
        )
    return found
