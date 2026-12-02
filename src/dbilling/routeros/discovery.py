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
    pool: str = ""  # ім'я пулу або "static-only"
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


def _range_ips(ranges: list[str]) -> list[ipaddress.IPv4Address]:
    ips: list[ipaddress.IPv4Address] = []
    for item in ranges:
        try:
            ips.append(ipaddress.IPv4Address(item.split("-", 1)[0].strip()))
        except ValueError:
            continue
    return ips


def _interface_addresses(
    client: RouterOsClient,
) -> dict[str, list[ipaddress.IPv4Interface]]:
    """IP-адреси роутера за інтерфейсами (/ip address), без вимкнених."""
    result: dict[str, list[ipaddress.IPv4Interface]] = {}
    for a in client.get_list("/ip/address"):
        if _yes(a.get("disabled", False)) or _yes(a.get("invalid", False)):
            continue
        try:
            iface = ipaddress.IPv4Interface(str(a.get("address", "")))
        except ValueError:
            continue
        result.setdefault(str(a.get("interface", "")), []).append(iface)
    return result


def dhcp_servers(client: RouterOsClient) -> list[DiscoveredDhcpServer]:
    """DHCP-сервери з їхнім пулом, підмережею і шлюзом.

    Підмережа шукається в /ip dhcp-server network: спершу за адресою з пулу сервера,
    потім за IP-адресою роутера на інтерфейсі сервера. Так вона знаходиться і тоді,
    коли пул не задано (address-pool=static-only — адреси видаються лише за
    статичними lease, тобто dBilling). Якщо network не знайдено — береться мережа
    адреси інтерфейсу, а шлюз — сама адреса роутера.
    """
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
    addresses = _interface_addresses(client)

    result: list[DiscoveredDhcpServer] = []
    for s in servers:
        ranges = pools.get(str(s.get("address-pool", "")), [])
        iface_addrs = addresses.get(str(s.get("interface", "")), [])
        subnet, gateway = "", ""
        for ip in [*_range_ips(ranges), *(a.ip for a in iface_addrs)]:
            match = next(((net, gw) for net, gw in networks if ip in net), None)
            if match is not None:
                net, gw = match
                own = next((a.ip for a in iface_addrs if a.ip in net), None)
                subnet, gateway = str(net), gw or (str(own) if own else "")
                break
        if not subnet and iface_addrs:
            subnet, gateway = str(iface_addrs[0].network), str(iface_addrs[0].ip)
        result.append(
            DiscoveredDhcpServer(
                name=str(s.get("name", "")),
                interface=str(s.get("interface", "")),
                disabled=_yes(s.get("disabled", False)),
                pool=str(s.get("address-pool", "")),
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
