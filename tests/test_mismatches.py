"""Сторінка «Невідповідності»: lease на роутері без хоста в dBilling."""

from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from dbilling.catalog.common import ValidationFailed
from dbilling.hosts import mismatch, service
from dbilling.models import AuditEvent
from dbilling.sync import ros as rosmod
from dbilling.sync.runner import sync_router
from dbilling.web.routes.mismatches import import_link
from tests.conftest import FakeRouterOS, csrf_from, login_as
from tests.hosts_world import ACTOR, BOX, World, build_world

LEASE, ARP, ALIST = rosmod.LEASE, rosmod.ARP, rosmod.ADDRESS_LIST
QUEUE, MANGLE = rosmod.SIMPLE_QUEUE, rosmod.MANGLE
INTEL = "00:1B:21:AA:BB:CC"


def _add_buh(ros: FakeRouterOS) -> None:
    """ПК бухгалтерії, налаштований на роутері вручну (динамічний lease)."""
    ros.items(LEASE).append({
        ".id": "*D1", "address": "1.2.3.160", "mac-address": INTEL, "server": "defconf",
        "host-name": "Buh PC #1", "status": "bound", "last-seen": "1m5s", "dynamic": "true",
    })  # fmt: skip
    ros.items(QUEUE).extend([
        {".id": "*Q1", "name": "buh", "target": "1.2.3.160/32", "max-limit": "10M/10M"},
        {".id": "*Q2", "name": "room", "target": "1.2.3.160/32,1.2.3.161/32"},
    ])  # fmt: skip
    ros.items(MANGLE).append({".id": "*M9", "chain": "prerouting", "action": "mark-routing",
                              "src-address": "1.2.3.160", "comment": "buh via ISP2"})  # fmt: skip
    ros.items(ALIST).extend([
        {".id": "*F9", "list": "ALLOW", "address": "1.2.3.160"},
        {".id": "*F10", "list": "internal_networks", "address": "1.2.3.160"},
        {".id": "*F11", "list": "ALLOW", "address": "1.2.3.160", "dynamic": "true"},
    ])  # fmt: skip
    # Lease іншого, не імпортованого сервера — не показується.
    guest = {".id": "*G1", "address": "10.20.0.5", "mac-address": "AA:00:00:00:00:77",
             "server": "guests", "dynamic": "true"}  # fmt: skip
    ros.items(LEASE).append(guest)


@pytest.fixture
def world(db: Session, ros: FakeRouterOS) -> World:
    w = build_world(db, ros)
    _add_buh(ros)
    return w


def _by_ip(report: mismatch.Report) -> dict[str, mismatch.Mismatch]:
    return {m.ip: m for m in report.items}


def test_find_lists_leases_without_hosts(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    h = service.create_host(db, ACTOR, world.host_data(), world.probe).host
    sync_router(db_factory, world.router.id, BOX, ros.factory)  # lease хоста — dBilling
    report = mismatch.find(db, BOX, ros.factory)
    assert report.errors == []
    items = _by_ip(report)
    assert set(items) == {"1.2.3.2", "1.2.3.160"}  # без хоста dBilling і guests
    assert h.ip not in items

    buh = items["1.2.3.160"]
    assert (buh.mac, buh.vendor, buh.hostname) == (INTEL, "Intel Corporate", "Buh PC #1")
    assert (buh.status, buh.last_seen, buh.dynamic) == ("bound", "1m5s", True)
    assert buh.queues == ["buh", "room (і інші адреси)"]
    assert buh.arp == []
    assert buh.mangle == ["prerouting mark-routing «buh via ISP2»"]
    assert buh.lists == ["ALLOW", "ALLOW (динамічний)"]  # internal_networks не показується
    assert buh.dhcp_server_id == world.dhcp.id

    manual = items["1.2.3.2"]
    assert (manual.dynamic, manual.arp, manual.random_mac) == (False, ["статичний"], True)


def test_import_link_prefills_host_form(
    client: TestClient, db: Session, ros: FakeRouterOS, world: World
) -> None:
    buh = _by_ip(mismatch.find(db, BOX, ros.factory))["1.2.3.160"]
    link = import_link(buh)
    params = {k: v[0] for k, v in parse_qs(urlsplit(link).query).items()}
    assert params == {"mac": INTEL, "ip": "1.2.3.160", "force_overwrite": "1",
                      "dhcp_server_id": str(world.dhcp.id), "hostname": "Buh-PC-1"}  # fmt: skip
    login_as(client, "ivan", "ivan-pass")
    form = client.get(link).text
    assert f'value="{INTEL}"' in form
    assert 'value="1.2.3.160"' in form
    assert 'value="Buh-PC-1"' in form
    assert 'name="force_overwrite" checked' in form
    assert 'name="no_internet" checked' not in form


def test_suggest_hostname() -> None:
    assert mismatch.suggest_hostname("Buh PC #1") == "Buh-PC-1"
    assert mismatch.suggest_hostname("Бухгалтерія") == ""
    assert len(mismatch.suggest_hostname("x" * 100)) == 63


def test_delete_removes_device_records(db: Session, ros: FakeRouterOS, world: World) -> None:
    result = mismatch.delete(
        db, ACTOR, BOX, ros.factory, world.router.id, "1.2.3.160", INTEL, "defconf"
    )
    assert result.errors == []
    assert result.skipped == ["simple queue «room» обмежує й інші адреси"]
    ids = {path: {i[".id"] for i in ros.items(path)} for path in (LEASE, QUEUE, MANGLE, ALIST)}
    assert "*D1" not in ids[LEASE]
    assert ids[QUEUE] == {"*Q2"}  # спільна черга лишилась
    assert "*M9" not in ids[MANGLE]
    assert {"*M2"} <= ids[MANGLE]  # якір на місці
    assert "*F9" not in ids[ALIST]
    assert {"*F1", "*F2", "*F10", "*F11"} <= ids[ALIST]  # інші IP, internal, динамічний
    assert "*L1" in ids[LEASE]  # інший пристрій не зачеплено
    assert any("1[.]2[.]3[.]160" in s for s in ros.scripts)  # з'єднання скинуто (був у ALLOW)

    ev = db.scalars(select(AuditEvent).where(AuditEvent.action == "mismatch.delete")).one()
    assert ev.details is not None
    assert ev.details["host_mac"] == INTEL
    assert ev.router_ops is not None
    assert {o["id"] for o in ev.router_ops if o["op"] == "remove"} == {"*D1", "*Q1", "*M9", "*F9"}

    assert "1.2.3.160" not in _by_ip(mismatch.find(db, BOX, ros.factory))


def test_delete_refuses_dbilling_host_and_missing_lease(
    db: Session, ros: FakeRouterOS, world: World
) -> None:
    service.create_host(db, ACTOR, world.host_data(mac=INTEL), world.probe)
    with pytest.raises(ValidationFailed) as exc:
        mismatch.delete(db, ACTOR, BOX, ros.factory, world.router.id, "1.2.3.160", INTEL,
                        "defconf")  # fmt: skip
    assert "уже має хост" in exc.value.errors[0]
    with pytest.raises(ValidationFailed) as exc:
        mismatch.delete(db, ACTOR, BOX, ros.factory, world.router.id, "1.2.3.99",
                        "AA:00:00:00:00:99", "defconf")  # fmt: skip
    assert "вже немає lease" in exc.value.errors[0]
    assert ros.find(QUEUE, name="buh")


def test_page_and_delete_button(client: TestClient, ros: FakeRouterOS, world: World) -> None:
    login_as(client, "olena", "olena-pass")
    page = client.get("/mismatches")
    assert page.status_code == 200
    assert "Intel Corporate" in page.text
    assert 'action="/mismatches/delete"' not in page.text  # переглядач лише бачить
    client.post("/logout", data={"csrf_token": csrf_from(page.text)})

    login_as(client, "ivan", "ivan-pass")
    page = client.get("/mismatches")
    assert 'href="/mismatches"' in page.text
    assert "Внести в БД" in page.text
    data = {"csrf_token": csrf_from(page.text), "router_id": str(world.router.id),
            "ip": "1.2.3.160", "mac": INTEL, "server": "defconf"}  # fmt: skip
    done = client.post("/mismatches/delete", data=data)
    assert done.status_code == 303
    after = client.get(done.headers["location"]).text
    assert "з роутера прибрано записів — 4" in after
    assert "Не прибрано: simple queue «room» обмежує й інші адреси." in after
    assert "1.2.3.160" not in after.split("Знайдено")[1]


def test_page_is_wide_and_sortable(client: TestClient, ros: FakeRouterOS, world: World) -> None:
    never = {".id": "*N1", "address": "1.2.3.170", "mac-address": "00:1B:21:00:00:02",
             "server": "defconf", "last-seen": "never", "status": "waiting"}  # fmt: skip
    ros.items(LEASE).append(never)
    login_as(client, "olena", "olena-pass")
    page = client.get("/mismatches").text
    assert '<main class="content wide">' in page
    assert "data-sortable" in page
    assert page.count("data-sort-col") == 11
    assert 'data-sort="16909216"' in page  # 1.2.3.160 як число — IP сортуються правильно
    assert 'data-sort="65">1m5s' in page  # last-seen у секундах
    assert 'data-sort="">never' in page  # «ніколи» — у кінець
    assert '<main class="content ">' in client.get("/hosts").text  # інші сторінки — як були
