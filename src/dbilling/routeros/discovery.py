"""Зчитування з роутера того, що потрібно для налаштування в UI (лише читання)."""

import ipaddress
from dataclasses import dataclass, field

from dbilling.routeros.client import RouterApiError, RouterOsClient


@dataclass(frozen=True)
class SystemInfo:
    version: str
    board: str
    identity: str
    uptime: str


@dataclass(frozen=True)
class DiscoveredDhcpServer:
    name: str
    interface: str
    disabled: bool
    pool_ranges: list[str] = field(default_factory=list)
    subnet: str = ""
    gateway: str = ""


def system_info(client: RouterOsClient) -> SystemInfo:
    res = client.get("/system/resource")
    if not isinstance(res, dict):
        raise RouterApiError(200, "/system/resource: неочікувана відповідь")
    ident = client.get("/system/identity")
    name = ident.get("name", "") if isinstance(ident, dict) else ""
    return SystemInfo(
        version=str(res.get("version", "")),
        board=str(res.get("board-name", "")),
        identity=str(name),
        uptime=str(res.get("uptime", "")),
    )


def _yes(value: object) -> bool:
    return str(value).lower() in ("true", "yes")


def _first_ip(ranges: list[str]) -> ipaddress.IPv4Address | None:
    for item in ranges:
        start = item.split("-", 1)[0].strip()
        try:
            return ipaddress.IPv4Address(start)
        except ValueError:
            continue
    return None


def dhcp_servers(client: RouterOsClient) -> list[DiscoveredDhcpServer]:
    """DHCP-сервери з їхнім пулом, підмережею і шлюзом (якщо їх вдалося зіставити)."""
    servers = client.get_list("/ip/dhcp-server")
    pools = {
        p.get("name", ""): [r.strip() for r in str(p.get("ranges", "")).split(",") if r.strip()]
        for p in client.get_list("/ip/pool")
    }
    networks: list[tuple[ipaddress.IPv4Network, str]] = []
    for n in client.get_list("/ip/dhcp-server/network"):
        try:
            networks.append((ipaddress.IPv4Network(str(n.get("address", "")), strict=False),
                             str(n.get("gateway", ""))))  # fmt: skip
        except ValueError:
            continue

    result: list[DiscoveredDhcpServer] = []
    for s in servers:
        ranges = pools.get(str(s.get("address-pool", "")), [])
        first = _first_ip(ranges)
        subnet, gateway = "", ""
        if first is not None:
            for net, gw in networks:
                if first in net:
                    subnet, gateway = str(net), gw
                    break
        result.append(
            DiscoveredDhcpServer(
                name=str(s.get("name", "")),
                interface=str(s.get("interface", "")),
                disabled=_yes(s.get("disabled", False)),
                pool_ranges=ranges,
                subnet=subnet,
                gateway=gateway,
            )
        )
    return sorted(result, key=lambda d: d.name)


def routing_tables(client: RouterOsClient) -> list[str]:
    names = {str(t.get("name", "")) for t in client.get_list("/routing/table")}
    names.discard("")
    return sorted(names, key=lambda n: (n != "main", n))
