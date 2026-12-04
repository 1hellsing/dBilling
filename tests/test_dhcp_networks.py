"""Один DHCP-сервер RouterOS з кількома мережами (кілька IP на bridge)."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from dbilling.catalog import routers
from dbilling.catalog.common import ValidationFailed, snapshot
from dbilling.hosts import service, unknown
from dbilling.models import DhcpServer
from dbilling.routeros import discovery
from dbilling.sync import ros as rosmod
from dbilling.sync.runner import sync_router
from tests.conftest import FakeRouterOS, csrf_from, login_as
from tests.hosts_world import ACTOR, BOX, World, build_world
from tests.test_routeros import CONN

NETS = ("192.168.0.0/24", "192.168.1.0/24", "192.168.2.0/24")


def _add_networks(ros: FakeRouterOS) -> None:
    """bridge: три IP і три network, як на роутері в продакшені; плюс IP без network."""
    for i in range(3):
        ros.data["/rest/ip/address"].append(
            {"address": f"192.168.{i}.1/24", "interface": "bridge", "disabled": "false"}
        )
        ros.data["/rest/ip/dhcp-server/network"].append(
            {"address": f"192.168.{i}.0/24", "gateway": f"192.168.{i}.1"}
        )
    ros.data["/rest/ip/address"].append(
        {"address": "10.5.5.1/30", "interface": "bridge", "disabled": "false"}
    )


@pytest.fixture
def world(db: Session, ros: FakeRouterOS) -> World:
    w = build_world(db, ros)  # імпортовано лише 1.2.3.0/24
    _add_networks(ros)
    return w


def _key(net: str) -> str:
    return f"defconf|{net}"


def test_discovery_returns_every_network(ros: FakeRouterOS) -> None:
    _add_networks(ros)
    found = [d for d in discovery.dhcp_servers(ros.factory(CONN)) if d.name == "defconf"]
    assert [(d.subnet, d.gateway) for d in found] == [
        ("1.2.3.0/24", "1.2.3.1"),
        ("10.5.5.0/30", "10.5.5.1"),  # адреса без network: шлюз — адреса роутера
        *((net, net.replace(".0/24", ".1")) for net in NETS),
    ]
    assert {d.interface for d in found} == {"bridge"}
    assert found[2].key == "defconf|192.168.0.0/24"


def test_import_networks_and_hosts_in_each(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    created = routers.import_dhcp(
        db, ACTOR, BOX, world.router.id, [_key(n) for n in NETS], ros.factory,
        {_key(NETS[1]): "192.168.1.100-192.168.1.200"},
    )  # fmt: skip
    assert [(d.ros_name, d.subnet) for d in created] == [("defconf", n) for n in NETS]
    assert (created[1].alloc_start, created[1].alloc_end) == ("192.168.1.100", "192.168.1.200")
    # Ім'я без мережі — усі мережі сервера; уже додані не дублюються.
    rest = routers.import_dhcp(db, ACTOR, BOX, world.router.id, ["defconf"], ros.factory)
    assert [d.subnet for d in rest] == ["10.5.5.0/30"]
    assert len(db.scalars(select(DhcpServer)).all()) == 5

    net1 = created[1]
    h = service.create_host(
        db, ACTOR, world.host_data(dhcp_server_id=str(net1.id)), world.probe
    ).host
    assert h.ip == "192.168.1.100"
    data2 = world.host_data(hostname="pc-2", mac="14:88:17:96:63:23")
    h2 = service.create_host(db, ACTOR, data2, world.probe).host
    assert h2.ip.startswith("1.2.3.")
    with pytest.raises(ValidationFailed):  # IP з іншої мережі того ж сервера
        service.update_host(
            db, ACTOR, h.id, world.host_data(dhcp_server_id=str(net1.id), ip="192.168.2.10"),
            world.probe,
        )  # fmt: skip
    db.rollback()

    sync_router(db_factory, world.router.id, BOX, ros.factory)
    lease = ros.find(rosmod.LEASE, comment=f"dbl:{h.id}:buh-pc-01")[0]
    assert (lease["address"], lease["server"]) == ("192.168.1.100", "defconf")
    db.refresh(h)
    assert h.sync_status == "ok"


def test_overlapping_networks_are_rejected(db: Session, ros: FakeRouterOS, world: World) -> None:
    (net0,) = routers.import_dhcp(db, ACTOR, BOX, world.router.id, [_key(NETS[0])], ros.factory)
    routers.import_dhcp(db, ACTOR, BOX, world.router.id, [_key(NETS[1])], ros.factory)
    data = {**snapshot(net0), "subnet": "192.168.0.0/22", "alloc_end": "192.168.3.254"}
    with pytest.raises(ValidationFailed) as exc:
        routers.update_dhcp(db, ACTOR, net0.id, data)
    assert exc.value.errors == ["Підмережа 192.168.0.0/22 перетинається з «defconf» 192.168.1.0/24"]


def test_unknown_mac_with_several_networks_leaves_choice(
    db: Session, ros: FakeRouterOS, world: World
) -> None:
    routers.import_dhcp(db, ACTOR, BOX, world.router.id, [_key(NETS[0])], ros.factory)
    ros.data["/rest/log"] = [
        {".id": "*1", "time": "13:44:04", "topics": "dhcp,debug",
         "message": "defconf received discover id 1 from 0.0.0.0 '1:c0:47:e:23:72:c8'"},
    ]  # fmt: skip
    (c,) = unknown.find_unknown(db, BOX, ros.factory).candidates
    assert (c.server, c.dhcp_server_id) == ("defconf", 0)  # мережу вибирає адмін


def test_import_page_lists_networks(client: TestClient, db: Session, world: World) -> None:
    login_as(client, "ivan", "ivan-pass")
    url = f"/routers/{world.router.id}"
    page = client.get(f"{url}/dhcp/import").text
    for net in NETS:
        assert f'value="{_key(net)}"' in page
    assert "вже додано" in page  # 1.2.3.0/24
    token = csrf_from(page)
    done = client.post(
        f"{url}/dhcp/import",
        data={"csrf_token": token, "names": [_key(NETS[2])],
              f"range_{_key(NETS[2])}": "192.168.2.50-192.168.2.60"},
    )  # fmt: skip
    assert done.status_code == 303
    card = client.get(url).text
    assert card.count(">defconf</strong>") == 2
    form = client.get("/hosts/new").text
    assert "defconf — 192.168.2.0/24" in form
