"""Хости «без виходу в інтернет»: без черги й ISP, IP у списку заборони інтернету."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from dbilling.catalog import routers
from dbilling.catalog.common import ValidationFailed
from dbilling.hosts import service
from dbilling.models import AuditEvent, Host
from dbilling.sync import ros as rosmod
from dbilling.sync.apply import conntrack_script
from dbilling.sync.plan import HostSpec, RouterSpec, TariffSpec, make_plan
from dbilling.sync.runner import sync_router
from tests.conftest import FakeRouterOS, csrf_from, login_as
from tests.hosts_world import ACTOR, BOX, World, build_world

LEASE, ARP, ALIST = rosmod.LEASE, rosmod.ARP, rosmod.ADDRESS_LIST
QUEUE, MANGLE = rosmod.SIMPLE_QUEUE, rosmod.MANGLE
NOINET = "NO-INTERNET-ACCESS"


@pytest.fixture
def world(db: Session, ros: FakeRouterOS) -> World:
    return build_world(db, ros)


def _host(db: Session, world: World, **overrides: Any) -> Host:
    return service.create_host(db, ACTOR, world.host_data(**overrides), world.probe).host


def _sync(factory: sessionmaker[Session], fake: FakeRouterOS, world: World) -> Any:
    return sync_router(factory, world.router.id, BOX, fake.factory)


def _lists(fake: FakeRouterOS, comment: str) -> dict[str, str]:
    return {i["list"]: i["disabled"] for i in fake.find(ALIST, comment=comment)}


# --- план ---

R = RouterSpec(1, "R1", "simple", "ALLOW", "internal_networks", "dbl:anchor")
T = TariffSpec(1, "100", rate_down=100_000_000, rate_up=50_000_000, list_name="100mb")


def _spec(**kw: Any) -> HostSpec:
    base: dict[str, Any] = {"id": 7, "hostname": "cam-7", "router_id": 1, "ip": "10.0.0.7",
                            "mac": "14:88:17:96:63:22", "enabled": True, "archived": False,
                            "server": "defconf", "interface": "bridge", "tariff_id": 1,
                            "routing_table": "ISP2", "no_internet": True}  # fmt: skip
    base.update(kw)
    return HostSpec(**base)


def _state(**paths: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    state: dict[str, list[dict[str, Any]]] = {p: [] for p in rosmod.PATHS}
    for key, items in paths.items():
        state[{"alist": ALIST, "mangle": MANGLE}[key]] = items
    return state


@pytest.mark.parametrize("mode", ["simple", "pcq"])
def test_plan_no_internet_host(mode: str) -> None:
    r = RouterSpec(1, "R1", mode, "ALLOW", "internal_networks", "dbl:anchor")
    anchor = {".id": "*1", "chain": "prerouting", "comment": "dbl:anchor"}
    plan = make_plan(r, {7: _spec()}, {1: T}, _state(mangle=[anchor]))
    adds = {(o.path, o.values.get("list", "")) for o in plan.ops}
    # Без черги, без PCQ-списку й об'єктів профілю, без mangle ISP.
    assert adds == {(LEASE, ""), (ARP, ""), (ALIST, "ALLOW"), (ALIST, NOINET)}
    assert plan.owner_errors == {}


def test_plan_without_tariff_still_works_for_no_internet() -> None:
    plan = make_plan(R, {7: _spec(tariff_id=99)}, {}, _state())
    assert plan.owner_errors == {}
    assert (ALIST, NOINET) in {(o.path, o.values.get("list", "")) for o in plan.ops}


def test_plan_foreign_no_internet_entry_is_conflict() -> None:
    foreign = {".id": "*5", "list": NOINET, "address": "10.0.0.7"}
    plan = make_plan(R, {7: _spec()}, {1: T}, _state(alist=[foreign]))
    assert plan.ops == []
    assert "address-list" in plan.owner_errors[rosmod.Owner("host", 7)][0]
    # Звичайному хосту чужий запис у списку заборони не заважає.
    plan = make_plan(R, {7: _spec(no_internet=False, routing_table=None)}, {1: T},
                     _state(alist=[foreign]))  # fmt: skip
    assert plan.owner_errors == {}


def test_owned_tag_roles() -> None:
    item = {"list": NOINET, "comment": "dbl:7:cam-7"}
    tag = rosmod.owned_tag(ALIST, item, "ALLOW", NOINET)
    assert tag is not None
    assert tag.role == "noinet"
    tag = rosmod.owned_tag(ALIST, {**item, "list": "100mb"}, "ALLOW", NOINET)
    assert tag is not None
    assert tag.role == "pcq"


# --- синхронізація ---


def test_sync_toggles_no_internet(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    h = _host(db, world, isp_id=str(world.isp.id), no_internet=True)
    assert h.no_internet is True
    _sync(db_factory, ros, world)
    comment = f"dbl:{h.id}:buh-pc-01"
    assert _lists(ros, comment) == {"ALLOW": "false", NOINET: "false"}
    assert ros.find(LEASE, comment=comment)
    assert ros.find(ARP, comment=comment)
    assert ros.find(QUEUE, comment=comment) == []
    assert ros.find(MANGLE, comment=f"{comment}:isp") == []
    db.refresh(h)
    assert h.sync_status == "ok"
    first_scripts = len(ros.scripts)  # новий хост: скидання з'єднань нешкідливе

    # Інтернет дозволили: з'являються черга й ISP, запис заборони зникає.
    data = world.host_data(isp_id=str(world.isp.id), ip=h.ip, no_internet=False)
    service.update_host(db, ACTOR, h.id, data, world.probe)
    _sync(db_factory, ros, world)
    assert _lists(ros, comment) == {"ALLOW": "false"}
    assert ros.find(QUEUE, comment=comment)
    assert ros.find(MANGLE, comment=f"{comment}:isp")
    assert len(ros.scripts) == first_scripts  # дозвіл з'єднань не скидає

    # Знову заборонили: відкриті з'єднання скидаються.
    service.update_host(db, ACTOR, h.id, {**data, "no_internet": True}, world.probe)
    _sync(db_factory, ros, world)
    assert _lists(ros, comment) == {"ALLOW": "false", NOINET: "false"}
    assert ros.find(QUEUE, comment=comment) == []
    assert ros.scripts[first_scripts:] == [conntrack_script(h.ip)]
    (ev,) = db.scalars(
        select(AuditEvent).where(AuditEvent.action == "host.update").order_by(AuditEvent.id.desc())
    ).all()[:1]
    assert ev.after == {"no_internet": True}


def test_router_list_name_is_used_and_validated(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    h = _host(db, world, no_internet=True)
    form = {**routers.router_snapshot(world.router), "password": "",
            "no_internet_list_name": "LOCAL-ONLY"}  # fmt: skip
    routers.update_router(db, ACTOR, BOX, world.router.id, form)
    _sync(db_factory, ros, world)
    assert _lists(ros, f"dbl:{h.id}:buh-pc-01") == {"ALLOW": "false", "LOCAL-ONLY": "false"}

    with pytest.raises(ValidationFailed) as exc:
        routers.update_router(
            db, ACTOR, BOX, world.router.id, {**form, "no_internet_list_name": "ALLOW"}
        )
    assert "мають різнитися" in exc.value.errors[0]


# --- веб ---


def test_web_form_card_and_filter(client: TestClient, db: Session, world: World) -> None:
    login_as(client, "ivan", "ivan-pass")
    form = client.get("/hosts/new")
    assert 'name="no_internet"' in form.text
    data = {"csrf_token": csrf_from(form.text), **world.host_data(), "no_internet": "on"}
    saved = client.post("/hosts/new", data=data)
    assert saved.status_code == 303
    h = db.scalar(select(Host))
    assert h is not None
    assert h.no_internet is True
    card = client.get(saved.headers["location"]).text
    assert "без інтернету" in card
    assert NOINET in card

    edit = client.get(f"/hosts/{h.id}/edit").text
    assert 'name="no_internet" checked' in edit
    # Знята галочка — інтернет дозволено.
    data = {"csrf_token": csrf_from(edit), **world.host_data(ip=h.ip)}
    assert client.post(f"/hosts/{h.id}/edit", data=data).status_code == 303
    db.refresh(h)
    assert h.no_internet is False

    h.no_internet = True
    db.commit()
    assert "Знайдено: 1" in client.get("/hosts", params={"state": "no_internet"}).text
    h.no_internet = False
    db.commit()
    assert "Знайдено: 0" in client.get("/hosts", params={"state": "no_internet"}).text
