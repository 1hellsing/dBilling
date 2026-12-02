import httpx
import pytest

from dbilling.crypto import SecretBox, SecretDecryptError
from dbilling.rates import format_rate, human_rate, parse_rate
from dbilling.routeros import discovery
from dbilling.routeros.client import (
    RouterApiError,
    RouterAuthError,
    RouterConnection,
    RouterOsClient,
    RouterUnavailable,
    validate_rest_url,
)
from tests.conftest import FakeRouterOS

CONN = RouterConnection(rest_url="https://192.0.2.1", username="dbilling", password="pw")


# --- швидкості ---


@pytest.mark.parametrize(
    ("text", "bps"),
    [
        ("100", 100_000_000),
        ("100M", 100_000_000),
        ("100m", 100_000_000),
        ("512k", 512_000),
        ("1G", 1_000_000_000),
        ("1.5G", 1_500_000_000),
        ("2,5M", 2_500_000),
        ("0", 0),
        (" 80 M ", 80_000_000),
        ("100Mbit/s", 100_000_000),
        ("100 Мбіт/с", 100_000_000),
    ],
)
def test_parse_rate(text: str, bps: int) -> None:
    assert parse_rate(text) == bps


@pytest.mark.parametrize("text", ["", "abc", "-5M", "100T", "1.0000001k"])
def test_parse_rate_invalid(text: str) -> None:
    with pytest.raises(ValueError, match="швидкість"):
        parse_rate(text)


@pytest.mark.parametrize(
    ("bps", "ros", "human"),
    [
        (100_000_000, "100M", "100 Мбіт/с"),
        (512_000, "512k", "512 кбіт/с"),
        (1_500_000_000, "1500M", "1.5 Гбіт/с"),
        (0, "0", "—"),
        (1234, "1234", "1.23 кбіт/с"),
    ],
)
def test_format_rate(bps: int, ros: str, human: str) -> None:
    assert format_rate(bps) == ros
    assert human_rate(bps) == human


# --- шифрування ---


def test_secret_box_roundtrip_and_wrong_key() -> None:
    box = SecretBox("k" * 32)
    token = box.encrypt("router-pass")
    assert "router-pass" not in token
    assert box.decrypt(token) == "router-pass"
    with pytest.raises(SecretDecryptError, match="DBL_SECRET_KEY"):
        SecretBox("z" * 32).decrypt(token)


# --- клієнт ---


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://192.0.2.1", "https://192.0.2.1"),
        ("https://router.corp.local:8443/", "https://router.corp.local:8443"),
        (" HTTPS://r1 ", "https://r1"),
    ],
)
def test_validate_rest_url(url: str, expected: str) -> None:
    assert validate_rest_url(url) == expected


@pytest.mark.parametrize(
    "url", ["http://192.0.2.1", "https://", "https://r1/rest", "https://u:p@r1", "r1"]
)
def test_validate_rest_url_rejects(url: str) -> None:
    with pytest.raises(ValueError, match=r"\w"):
        validate_rest_url(url)


def _client(handler: httpx.MockTransport) -> RouterOsClient:
    return RouterOsClient(CONN, transport=handler)


def test_client_sends_basic_auth_and_parses_json() -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"version": "7.16"})

    assert _client(httpx.MockTransport(handle)).get("/system/resource") == {"version": "7.16"}
    assert str(seen[0].url) == "https://192.0.2.1/rest/system/resource"
    assert seen[0].headers["authorization"].startswith("Basic ")


@pytest.mark.parametrize(
    ("status", "error"), [(401, RouterAuthError), (403, RouterAuthError), (500, RouterApiError)]
)
def test_client_http_errors(status: int, error: type[Exception]) -> None:
    transport = httpx.MockTransport(
        lambda r: httpx.Response(status, json={"error": status, "message": "Bad", "detail": "x"})
    )
    with pytest.raises(error):
        _client(transport).get("/x")


def test_client_api_error_message() -> None:
    transport = httpx.MockTransport(
        lambda r: httpx.Response(
            400, json={"error": 400, "message": "Bad Request", "detail": "no such command"}
        )
    )
    with pytest.raises(RouterApiError, match="no such command"):
        _client(transport).get("/x")


def test_client_network_error() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(RouterUnavailable, match="ConnectError"):
        _client(httpx.MockTransport(handle)).get("/x")


def test_client_timeout() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(RouterUnavailable, match="таймаут"):
        _client(httpx.MockTransport(handle)).get("/x")


# --- discovery ---


def test_discovery(ros: FakeRouterOS) -> None:
    client = ros.factory(CONN)
    info = discovery.system_info(client)
    assert (info.version, info.board, info.identity) == (
        "7.16.2 (stable)",
        "CCR2004",
        "core-router",
    )

    servers = discovery.dhcp_servers(client)
    assert [s.name for s in servers] == ["defconf", "guests"]
    defconf = servers[0]
    assert defconf.subnet == "1.2.3.0/24"
    assert defconf.gateway == "1.2.3.1"
    assert defconf.pool_ranges == ["1.2.3.150-1.2.3.250"]
    assert not defconf.disabled
    assert servers[1].subnet == ""
    assert servers[1].disabled

    assert discovery.routing_tables(client) == ["main", "ISP1", "ISP2"]


def test_discovery_static_only_and_interface_address(ros: FakeRouterOS) -> None:
    """Без пулу (static-only) підмережа береться з network за адресою на інтерфейсі."""
    ros.data["/rest/ip/dhcp-server"] = [
        {".id": "*1", "name": "DHCP-test", "interface": "bridge1",
         "address-pool": "static-only", "disabled": "false"},
        {".id": "*2", "name": "DHCP-2", "interface": "bridge2",
         "address-pool": "static-only", "disabled": "false"},
        {".id": "*3", "name": "DHCP-3", "interface": "bridge3",
         "address-pool": "static-only", "disabled": "false"},
    ]  # fmt: skip
    ros.data["/rest/ip/pool"] = []
    ros.data["/rest/ip/dhcp-server/network"] = [
        {"address": "192.168.55.0/24", "gateway": "192.168.55.254"},
        {"address": "10.9.0.0/16", "gateway": ""},
    ]
    ros.data["/rest/ip/address"] = [
        {"address": "192.168.55.1/24", "interface": "bridge1", "disabled": "false"},
        {"address": "10.9.0.1/16", "interface": "bridge2", "disabled": "false"},
        {"address": "172.16.5.1/24", "interface": "bridge3", "disabled": "false"},
        {"address": "172.16.6.1/24", "interface": "bridge3", "disabled": "true"},
    ]
    servers = {s.name: s for s in discovery.dhcp_servers(ros.factory(CONN))}
    test = servers["DHCP-test"]
    assert (test.subnet, test.gateway, test.pool, test.pool_ranges) == (
        "192.168.55.0/24",
        "192.168.55.254",
        "static-only",
        [],
    )
    # Network без шлюзу — шлюзом вважається адреса роутера.
    assert (servers["DHCP-2"].subnet, servers["DHCP-2"].gateway) == ("10.9.0.0/16", "10.9.0.1")
    # Network немає — мережа адреси інтерфейсу.
    assert (servers["DHCP-3"].subnet, servers["DHCP-3"].gateway) == ("172.16.5.0/24", "172.16.5.1")
