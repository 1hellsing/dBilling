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

    @property
    def key(self) -> str:
        """Один сервер RouterOS може обслуговувати кілька мереж — у dBilling це окремі записи."""
        return f"{self.name}|{self.subnet}"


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


def _server_networks(
    ranges: list[str],
    iface_addrs: list[ipaddress.IPv4Interface],
    networks: list[tuple[ipaddress.IPv4Network, str]],
) -> list[tuple[str, str]]:
    """Мережі, які обслуговує сервер: (підмережа, шлюз).

    Мережа з /ip dhcp-server network належить серверу, якщо в ній є адреса з його пулу
    або IP-адреса роутера на його інтерфейсі (на bridge їх може бути кілька). Адреса
    інтерфейсу без network-запису дає мережу самої адреси, а шлюз — адресу роутера.
    """
    pool_ips = _range_ips(ranges)
    found: dict[ipaddress.IPv4Network, str] = {}
    for net, gw in networks:
        own = next((a.ip for a in iface_addrs if a.ip in net), None)
        if own is None and not any(ip in net for ip in pool_ips):
            continue
        found.setdefault(net, gw or (str(own) if own else ""))
    for a in iface_addrs:
        if not any(a.ip in net for net in found):
            found.setdefault(a.network, str(a.ip))
    return [(str(net), gw) for net, gw in sorted(found.items())]


def dhcp_servers(client: RouterOsClient) -> list[DiscoveredDhcpServer]:
    """DHCP-сервери з їхнім пулом, підмережею і шлюзом — по рядку на кожну мережу.

    Мережі шукаються в /ip dhcp-server network за адресами пулу сервера і IP-адресами
    роутера на інтерфейсі сервера. Так вони знаходяться і тоді, коли пул не задано
    (address-pool=static-only — адреси видаються лише за статичними lease, тобто
    dBilling). Сервер без жодної мережі повертається з порожньою підмережею.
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
        for subnet, gateway in _server_networks(ranges, iface_addrs, networks) or [("", "")]:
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
    # Стабільний порядок: за ім'ям, далі за мережею (сортування стійке).
    return sorted(result, key=lambda d: d.name)


def routing_tables(client: RouterOsClient) -> list[str]:
    names = {str(t.get("name", "")) for t in client.get_list("/routing/table")}
    names.discard("")
    return sorted(names, key=lambda n: (n != "main", n))
