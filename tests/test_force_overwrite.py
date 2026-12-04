"""Примусовий перезапис: чужі записи з IP чи MAC хоста переходять до dBilling."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from dbilling.catalog.common import ValidationFailed
from dbilling.hosts import service
from dbilling.models import AuditEvent, Host
from dbilling.sync import ros as rosmod
from dbilling.sync.plan import NOTE_FORCED, RouterSpec, TariffSpec, conntrack_targets, make_plan
from dbilling.sync.runner import sync_router
from tests.conftest import FakeRouterOS, csrf_from, login_as
from tests.hosts_world import ACTOR, BOX, World, build_world
from tests.test_sync import ALIST, ARP, LEASE, QUEUE, R, T, _spec, _state

OWNER = rosmod.Owner("host", 7)
T2 = TariffSpec(2, "20", rate_down=20_000_000, rate_up=20_000_000, list_name="20mb")
PCQ = RouterSpec(1, "R1", "pcq", "ALLOW", "internal_networks", "dbl:anchor")


def _foreign_world() -> dict[str, list[dict[str, Any]]]:
    """Хост 10.0.0.7 / 14:88:17:96:63:22, налаштований на роутері вручну."""
    return _state(
        lease=[{".id": "*L", "address": "10.0.0.50", "mac-address": "14:88:17:96:63:22",
                "server": "defconf", "rate-limit": "5M/5M", "comment": "Бухгалтерія"}],
        arp=[{".id": "*A", "address": "10.0.0.7", "mac-address": "14:88:17:96:63:22",
              "interface": "bridge"}],
        alist=[
            {".id": "*F", "list": "ALLOW", "address": "10.0.0.7", "comment": "вручну",
             "disabled": "false"},
            {".id": "*I", "list": "internal_networks", "address": "10.0.0.7"},
            {".id": "*B", "list": "blocked", "address": "10.0.0.7"},
        ],
        queue=[{".id": "*Q", "name": "buh", "target": "10.0.0.7/32", "max-limit": "5M/5M"}],
    )  # fmt: skip


def _by_id(plan: Any) -> dict[str | None, tuple[str, str]]:
    return {o.ros_id: (o.action, o.note) for o in plan.ops if o.ros_id}


def test_without_force_foreign_entries_are_a_conflict() -> None:
    plan = make_plan(R, {7: _spec()}, {1: T}, _foreign_world())
    assert plan.ops == []
    (error,) = plan.owner_errors[OWNER]
    assert "примусовий перезапис" in error
    assert plan.forced == set()


def test_force_takes_over_foreign_entries() -> None:
    plan = make_plan(R, {7: _spec(force_overwrite=True)}, {1: T}, _foreign_world())
    assert OWNER not in plan.owner_errors
    assert plan.forced == {OWNER}
    # Lease, ARP і черга — видаляються (у них чужі параметри), запис доступу — переймається.
    assert _by_id(plan) == {
        "*L": ("remove", NOTE_FORCED),
        "*A": ("remove", NOTE_FORCED),
        "*Q": ("remove", NOTE_FORCED),
        "*F": ("set", NOTE_FORCED),
    }
    adopt = next(o for o in plan.ops if o.ros_id == "*F")
    assert adopt.values == {"comment": "dbl:7:pc-7"}
    adds = sorted(o.path for o in plan.ops if o.action == "add")
    assert adds == sorted([LEASE, ARP, QUEUE])
    # Доступ не переривається: з'єднання не скидаються.
    assert conntrack_targets(plan.ops, "ALLOW") == []


def test_force_never_touches_other_lists_or_hosts() -> None:
    state = _foreign_world()
    state[ALIST].append({".id": "*O", "list": "ALLOW", "address": "10.0.0.7",
                         "comment": "dbl:8:other-pc"})  # fmt: skip
    hosts = {7: _spec(force_overwrite=True)}
    plan = make_plan(R, hosts, {1: T}, state)
    touched = {o.ros_id for o in plan.ops}
    assert not touched & {"*I", "*B"}  # internal_networks і сторонній список
    assert _by_id(plan)["*O"] == ("remove", "")  # хоста 8 немає в БД — його сміття


def test_force_keeps_own_entry_and_drops_foreign_duplicate() -> None:
    state = _state(alist=[
        {".id": "*1", "list": "ALLOW", "address": "10.0.0.7", "comment": "dbl:7:pc-7"},
        {".id": "*F", "list": "ALLOW", "address": "10.0.0.7", "comment": "вручну"},
    ])  # fmt: skip
    plan = make_plan(R, {7: _spec(force_overwrite=True)}, {1: T}, state)
    dup = next(o for o in plan.ops if o.ros_id == "*F")
    assert (dup.action, dup.duplicate, dup.note) == ("remove", True, NOTE_FORCED)
    assert all(o.ros_id != "*1" for o in plan.ops)
    assert conntrack_targets(plan.ops, "ALLOW") == []  # IP лишається в ALLOW


def test_force_pcq_moves_foreign_tariff_entry() -> None:
    state = _state(alist=[{".id": "*P", "list": "20mb", "address": "10.0.0.7"}])
    plan = make_plan(PCQ, {7: _spec(force_overwrite=True)}, {1: T, 2: T2}, state)
    op = next(o for o in plan.ops if o.ros_id == "*P")
    assert op.action == "set"
    assert op.values == {"list": "100mb", "comment": "dbl:7:pc-7"}


def test_force_no_internet_host_loses_foreign_allow() -> None:
    state = _state(alist=[{".id": "*F", "list": "ALLOW", "address": "10.0.0.7"}])
    plan = make_plan(R, {7: _spec(force_overwrite=True, no_internet=True)}, {1: T}, state)
    assert _by_id(plan)["*F"] == ("remove", NOTE_FORCED)
    assert conntrack_targets(plan.ops, "ALLOW") == [(OWNER, "pc-7", "10.0.0.7")]


def test_force_refuses_queue_shared_with_other_addresses() -> None:
    state = _state(queue=[{".id": "*Q", "name": "room", "target": "10.0.0.7/32,10.0.0.8/32"}])
    plan = make_plan(R, {7: _spec(force_overwrite=True)}, {1: T}, state)
    assert plan.ops == []
    (error,) = plan.owner_errors[OWNER]
    assert "інші адреси" in error
    assert plan.forced == set()


# --- з БД і роутером ---


@pytest.fixture
def world(db: Session, ros: FakeRouterOS) -> World:
    return build_world(db, ros)


def _sync(factory: sessionmaker[Session], ros: FakeRouterOS, world: World) -> None:
    sync_router(factory, world.router.id, BOX, ros.factory)


def test_create_with_force_takes_ip_of_manual_entry(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    # 1.2.3.2 на роутері вручну видано іншому MAC: без примусу — помилка.
    with pytest.raises(ValidationFailed):
        service.create_host(db, ACTOR, world.host_data(ip="1.2.3.2"), world.probe)
    db.rollback()
    data = world.host_data(ip="1.2.3.2", force_overwrite=True)
    result = service.create_host(db, ACTOR, data, world.probe)
    h = result.host
    assert h.force_overwrite
    assert result.notices == [service.NOTICE_ROUTER_FORCE]
    created = db.scalars(select(AuditEvent).where(AuditEvent.action == "host.create")).one()
    assert created.details is not None
    assert created.details["force_overwrite"] is True

    _sync(db_factory, ros, world)
    db.refresh(h)
    assert (h.sync_status, h.force_overwrite) == ("ok", False)
    assert ros.find(LEASE, address="1.2.3.2") == ros.find(LEASE, comment="dbl:1:buh-pc-01")
    (arp,) = ros.find(ARP, address="1.2.3.2")
    assert arp["comment"] == "dbl:1:buh-pc-01"
    applied = db.scalars(select(AuditEvent).where(AuditEvent.action == "sync.applied")).one()
    assert applied.router_ops is not None
    assert {o["id"] for o in applied.router_ops if o.get("note") == NOTE_FORCED} == {"*L1", "*A2"}


def test_card_button_resolves_conflict(
    client: TestClient,
    db: Session,
    db_factory: sessionmaker[Session],
    ros: FakeRouterOS,
    world: World,
) -> None:
    h = service.create_host(db, ACTOR, world.host_data(ip="1.2.3.3"), world.probe).host
    _sync(db_factory, ros, world)  # 1.2.3.3 вже в ALLOW вручну — конфлікт
    db.refresh(h)
    assert h.sync_status == "error"

    login_as(client, "ivan", "ivan-pass")
    card = client.get(f"/hosts/{h.id}").text
    assert f'action="/hosts/{h.id}/force-overwrite"' in card
    done = client.post(f"/hosts/{h.id}/force-overwrite", data={"csrf_token": csrf_from(card)})
    assert done.status_code == 303
    db.expire_all()
    assert db.get(Host, h.id).force_overwrite  # type: ignore[union-attr]
    assert "очікує примусового перезапису" in client.get(f"/hosts/{h.id}").text

    _sync(db_factory, ros, world)
    db.expire_all()
    h2 = db.get(Host, h.id)
    assert h2 is not None
    assert (h2.sync_status, h2.force_overwrite) == ("ok", False)
    (entry,) = ros.find(ALIST, list="ALLOW", address="1.2.3.3")
    assert (entry[".id"], entry["comment"]) == ("*F2", f"dbl:{h.id}:buh-pc-01")  # той самий
    actions = db.scalars(select(AuditEvent.action).where(AuditEvent.object_id == h.id)).all()
    assert "host.force_overwrite" in actions


def test_flag_survives_failed_takeover(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    data = world.host_data(ip="1.2.3.2", force_overwrite=True)
    h = service.create_host(db, ACTOR, data, world.probe).host
    ros.fail[("DELETE", "/rest/ip/dhcp-server/lease/*L1")] = "no such item"
    _sync(db_factory, ros, world)
    db.refresh(h)
    assert (h.sync_status, h.force_overwrite) == ("error", True)
    ros.fail.clear()
    _sync(db_factory, ros, world)
    db.refresh(h)
    assert (h.sync_status, h.force_overwrite) == ("ok", False)


def test_edit_with_force_only_queues_takeover(
    client: TestClient, db: Session, ros: FakeRouterOS, world: World
) -> None:
    h = service.create_host(db, ACTOR, world.host_data(), world.probe).host
    login_as(client, "ivan", "ivan-pass")
    page = client.get(f"/hosts/{h.id}/edit").text
    assert 'name="force_overwrite"' in page
    assert 'name="force_overwrite" checked' not in page
    data = {**world.host_data(ip=h.ip), "csrf_token": csrf_from(page), "force_overwrite": "on"}
    assert client.post(f"/hosts/{h.id}/edit", data=data).status_code == 303
    db.expire_all()
    assert db.get(Host, h.id).force_overwrite  # type: ignore[union-attr]
    actions = db.scalars(select(AuditEvent.action).where(AuditEvent.object_id == h.id)).all()
    assert "host.update" not in actions  # нічого, крім примусу, не змінилось
    assert "host.force_overwrite" in actions
