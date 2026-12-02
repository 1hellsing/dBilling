"""Довідники для тестів хостів: будівля/поверх/кабінети, профілі, роутер з DHCP і ISP."""

from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from dbilling.catalog import locations, routers, tariffs
from dbilling.catalog.common import Actor
from dbilling.crypto import SecretBox
from dbilling.hosts import ipalloc
from dbilling.models import DhcpServer, Isp, Room, Router, Tariff
from tests.conftest import TEST_SECRET, FakeRouterOS

ACTOR = Actor(username="ivan", role="admin", ip="10.0.0.5")
BOX = SecretBox(TEST_SECRET)


@dataclass
class World:
    room: Room
    room2: Room
    tariff: Tariff
    tariff2: Tariff
    router: Router
    dhcp: DhcpServer
    isp: Isp
    probe: ipalloc.Probe

    def host_data(self, **overrides: Any) -> dict[str, Any]:
        data: dict[str, Any] = {
            "hostname": "buh-pc-01",
            "mac": "14-88-17-96-63-22",
            "dhcp_server_id": str(self.dhcp.id),
            "ip": "",
            "room_id": str(self.room.id),
            "owner_name": "Петренко Олена Іванівна",
            "tariff_id": str(self.tariff.id),
            "isp_id": "",
            "notes": "",
        }
        data.update(overrides)
        return data


def build_world(db: Session, ros: FakeRouterOS) -> World:
    b = locations.create_building(db, ACTOR, name="Головний корпус", address="", notes="")
    f = locations.create_floor(db, ACTOR, building_id=b.id, name="1", sort_order=1)
    room = locations.create_room(db, ACTOR, floor_id=f.id, name="101 Бухгалтерія", notes="")
    room2 = locations.create_room(db, ACTOR, floor_id=f.id, name="102", notes="")
    t = tariffs.create_tariff(
        db, ACTOR, {"name": "100 Мбіт", "rate_down": "100M", "rate_up": "100M",
                    "address_list_name": "100mb"},
    )  # fmt: skip
    t2 = tariffs.create_tariff(
        db, ACTOR, {"name": "20 Мбіт", "rate_down": "20M", "rate_up": "20M",
                    "address_list_name": "20mb"},
    )  # fmt: skip
    r = routers.create_router(
        db, ACTOR, BOX,
        {"name": "R1", "rest_url": "https://192.0.2.1", "username": "dbilling", "password": "pw"},
    )  # fmt: skip
    (dhcp,) = routers.import_dhcp(db, ACTOR, BOX, r.id, ["defconf"], ros.factory)
    isp = routers.create_isp(db, ACTOR, r.id, {"name": "ISP2", "routing_table": "ISP2"})
    return World(
        room=room,
        room2=room2,
        tariff=t,
        tariff2=t2,
        router=r,
        dhcp=dhcp,
        isp=isp,
        probe=ipalloc.make_probe(BOX, ros.factory),
    )
