"""Виробник за MAC у «Хости без IP» і хост без інтернету без профілю швидкості."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from dbilling.catalog.common import ValidationFailed
from dbilling.hosts import query, service
from dbilling.hosts.vendor import RANDOM, mac_vendor
from dbilling.models import AuditEvent, Host
from dbilling.sync import ros as rosmod
from dbilling.sync.runner import sync_router
from tests.conftest import FakeRouterOS, csrf_from, login_as
from tests.hosts_world import ACTOR, BOX, World, build_world
from tests.test_unknown_macs import _discover


def test_mac_vendor() -> None:
    assert mac_vendor("00:1B:21:00:00:01") == "Intel Corporate"
    assert mac_vendor("3c-22-fb-12-34-56") == "Apple, Inc."
    assert mac_vendor("DA:A1:19:00:00:01") == RANDOM  # локально призначений («приватний»)
    assert mac_vendor("14:88:17:96:63:22") == ""  # не зареєстрований в IEEE
    assert mac_vendor("не MAC") == ""


def test_unknown_macs_show_vendor(client: TestClient, db: Session, ros: FakeRouterOS) -> None:
    build_world(db, ros)
    login_as(client, "ivan", "ivan-pass")
    token = csrf_from(client.get("/hosts/new").text)
    ros.data["/rest/log"] = [
        _discover("defconf", "1:0:1b:21:aa:bb:cc"),
        _discover("defconf", "1:da:a1:19:0:0:1"),
        _discover("defconf", "1:14:88:17:96:63:99"),
    ]
    page = client.post("/hosts/new", data={"csrf_token": token, "op": "macs"}).text
    assert "<th>Виробник</th>" in page
    assert "Intel Corporate" in page
    assert "випадковий MAC</span>" in page
    assert '<span class="muted">невідомий</span>' in page


# --- хост без інтернету без профілю ---


@pytest.fixture
def world(db: Session, ros: FakeRouterOS) -> World:
    return build_world(db, ros)


def test_no_internet_host_without_tariff(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    with pytest.raises(ValidationFailed) as exc:
        service.create_host(db, ACTOR, world.host_data(tariff_id=""), world.probe)
    assert "оберіть профіль швидкості" in exc.value.errors[0]
    db.rollback()

    data = world.host_data(tariff_id="", no_internet=True)
    h = service.create_host(db, ACTOR, data, world.probe).host
    assert h.tariff is None
    created = db.scalars(select(AuditEvent).where(AuditEvent.action == "host.create")).one()
    assert created.after is not None
    assert created.after["tariff"] == ""

    sync_router(db_factory, world.router.id, BOX, ros.factory)
    db.refresh(h)
    assert h.sync_status == "ok"
    comment = f"dbl:{h.id}:buh-pc-01"
    assert ros.find(rosmod.ADDRESS_LIST, comment=comment)[0]["list"] == "NO-INTERNET-ACCESS"
    assert ros.find(rosmod.SIMPLE_QUEUE, comment=comment) == []

    # Повернути інтернет без профілю не можна.
    with pytest.raises(ValidationFailed):
        service.update_host(db, ACTOR, h.id, world.host_data(ip=h.ip, tariff_id=""), world.probe)
    db.rollback()

    # Список із сортуванням за швидкістю й запланована зміна швидкості працюють.
    found = query.search(db, query.HostFilter(sort="tariff"))
    assert [x.id for x in found.hosts] == [h.id]
    assert service.set_tariff(db, ACTOR, h.id, world.tariff.id)
    db.commit()
    assert h.tariff == world.tariff


def test_db_requires_tariff_for_internet_hosts(db: Session, world: World) -> None:
    h = service.create_host(db, ACTOR, world.host_data(), world.probe).host
    h.tariff = None
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()


def test_pages_render_host_without_tariff(client: TestClient, db: Session, world: World) -> None:
    data = world.host_data(tariff_id="", no_internet=True)
    h = service.create_host(db, ACTOR, data, world.probe).host
    login_as(client, "ivan", "ivan-pass")
    assert client.get(f"/hosts/{h.id}").status_code == 200
    listing = client.get("/hosts?sort=tariff")
    assert listing.status_code == 200
    assert "buh-pc-01" in listing.text
    form = client.get(f"/hosts/{h.id}/edit").text
    assert 'data-required-unless="no_internet"' in form
    # Через вебформу: зняти профіль у хоста без інтернету.
    h2 = service.create_host(
        db, ACTOR, world.host_data(hostname="cam-1", mac="14:88:17:96:63:30"), world.probe
    ).host
    page = client.get(f"/hosts/{h2.id}/edit").text
    payload = {**world.host_data(hostname="cam-1", mac="14:88:17:96:63:30", ip=h2.ip,
                                 tariff_id=""), "no_internet": "on",
               "csrf_token": csrf_from(page)}  # fmt: skip
    assert client.post(f"/hosts/{h2.id}/edit", data=payload).status_code == 303
    db.expire_all()
    saved = db.get(Host, h2.id)
    assert saved is not None
    assert (saved.no_internet, saved.tariff_id) == (True, None)
