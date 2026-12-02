from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from dbilling.catalog import routers, tariffs
from dbilling.hosts import service
from dbilling.models import AuditEvent, Host, Router, SyncJob
from dbilling.sync import jobs
from dbilling.sync import ros as rosmod
from dbilling.sync.apply import conntrack_script
from dbilling.sync.plan import HostSpec, RouterSpec, TariffSpec, make_plan
from dbilling.sync.runner import sync_due, sync_router
from tests.conftest import FakeRouterOS
from tests.hosts_world import ACTOR, BOX, World, build_world

LEASE, ARP, ALIST = rosmod.LEASE, rosmod.ARP, rosmod.ADDRESS_LIST
QUEUE, MANGLE = rosmod.SIMPLE_QUEUE, rosmod.MANGLE
QTYPE, QTREE = rosmod.QUEUE_TYPE, rosmod.QUEUE_TREE


@pytest.fixture
def world(db: Session, ros: FakeRouterOS) -> World:
    return build_world(db, ros)


def _host(db: Session, world: World, **overrides: str) -> Host:
    return service.create_host(db, ACTOR, world.host_data(**overrides), world.probe).host


def _sync(factory: sessionmaker[Session], fake: FakeRouterOS, world: World) -> Any:
    return sync_router(factory, world.router.id, BOX, fake.factory)


def _events(db: Session, *actions: str) -> list[AuditEvent]:
    db.expire_all()
    stmt = select(AuditEvent).where(AuditEvent.action.in_(actions)).order_by(AuditEvent.id)
    return list(db.scalars(stmt))


def _ours(fake: FakeRouterOS, path: str) -> list[dict[str, Any]]:
    return [i for i in fake.items(path) if str(i.get("comment", "")).startswith("dbl:")
            and i.get("comment") != "dbl:anchor"]  # fmt: skip


def _writes(fake: FakeRouterOS) -> list[str]:
    return [f"{r.method} {r.url.path}" for r in fake.requests if r.method != "GET"]


# --- порівняння значень RouterOS ---


@pytest.mark.parametrize(
    ("field", "a", "b"),
    [
        ("max-limit", "100M/20M", "100000000/20000000"),
        ("max-limit", "0/0", None),
        ("limit-at", "0", "0/0"),
        ("burst-time", "8s/8s", "00:00:08/8"),
        ("pcq-burst-time", "1m30s", "90s"),
        ("disabled", "false", None),
        ("passthrough", "yes", "true"),
        ("target", "1.2.3.4/32", "1.2.3.4"),
        ("mac-address", "aa:bb:cc:dd:ee:ff", "AA:BB:CC:DD:EE:FF"),
    ],
)
def test_normalize_equal(field: str, a: str, b: str | None) -> None:
    assert not rosmod.differs(field, a, b)


@pytest.mark.parametrize(
    ("field", "a", "b"),
    [
        ("max-limit", "100M/20M", "20M/100M"),
        ("burst-time", "8s/8s", "10s/10s"),
        ("disabled", "true", "false"),
        ("comment", "dbl:1:a", "dbl:1:b"),
    ],
)
def test_normalize_differs(field: str, a: str, b: str) -> None:
    assert rosmod.differs(field, a, b)


def test_owned_tags() -> None:
    def tag(path: str, **item: str) -> Any:
        t = rosmod.owned_tag(path, item, "ALLOW")
        return None if t is None else (str(t.owner), t.role)

    assert tag(LEASE, comment="dbl:5:pc-5") == ("host#5", "lease")
    assert tag(ALIST, comment="dbl:5:pc-5", list="ALLOW") == ("host#5", "allow")
    assert tag(ALIST, comment="dbl:5:pc-5", list="100mb") == ("host#5", "pcq")
    assert tag(MANGLE, comment="dbl:5:pc-5:isp") == ("host#5", "isp")
    assert tag(MANGLE, comment="dbl:t2:100 Мбіт:down") == ("tariff#2", "down")
    assert tag(rosmod.QUEUE_TYPE, name="dbl-t2-up") == ("tariff#2", "up")
    # Не наші: якір, чужі коментарі, динамічні записи.
    assert tag(MANGLE, comment="dbl:anchor") is None
    assert tag(LEASE, comment="User23_ISP2") is None
    assert tag(LEASE, comment="dbl:5:pc 5") is None
    assert tag(LEASE, comment="dbl:5:pc-5", dynamic="true") is None


# --- план (без мережі) ---

R = RouterSpec(1, "R1", "simple", "ALLOW", "internal_networks", "dbl:anchor")
T = TariffSpec(1, "100", rate_down=100_000_000, rate_up=50_000_000, list_name="100mb")


def _spec(**kw: Any) -> HostSpec:
    base: dict[str, Any] = {"id": 7, "hostname": "pc-7", "router_id": 1, "ip": "10.0.0.7",
                                "mac": "14:88:17:96:63:22", "enabled": True, "archived": False,
                                "server": "defconf", "interface": "bridge", "tariff_id": 1,
                                "routing_table": None}  # fmt: skip
    base.update(kw)
    return HostSpec(**base)


def _state(**paths: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    state: dict[str, list[dict[str, Any]]] = {p: [] for p in rosmod.PATHS}
    names = {"lease": LEASE, "arp": ARP, "alist": ALIST, "queue": QUEUE, "mangle": MANGLE}
    for key, items in paths.items():
        state[names[key]] = items
    return state


def test_plan_new_host_simple_mode() -> None:
    plan = make_plan(R, {7: _spec()}, {1: T}, _state())
    adds = {(o.path, o.values.get("list", "")) for o in plan.ops}
    assert adds == {(LEASE, ""), (ARP, ""), (ALIST, "ALLOW"), (QUEUE, "")}
    queue = next(o for o in plan.ops if o.path == QUEUE)
    assert queue.values["max-limit"] == "50000000/100000000"  # upload/download
    assert queue.values["target"] == "10.0.0.7/32"
    assert queue.values["name"] == "dbl-7-pc-7"
    assert {o.values["comment"] for o in plan.ops} == {"dbl:7:pc-7"}


def test_plan_conflict_with_foreign_lease_leaves_host_alone() -> None:
    foreign = {".id": "*9", "address": "10.0.0.99", "mac-address": "14:88:17:96:63:22",
               "server": "defconf", "dynamic": "false", "comment": "Ubilling"}  # fmt: skip
    ours = {".id": "*10", "list": "ALLOW", "address": "10.0.0.7", "comment": "dbl:7:pc-7",
            "disabled": "true"}  # fmt: skip
    plan = make_plan(R, {7: _spec()}, {1: T}, _state(lease=[foreign], alist=[ours]))
    assert plan.ops == []  # навіть свій запис доступу не чіпаємо
    (error,) = plan.owner_errors[rosmod.Owner("host", 7)]
    assert "Ubilling" in error
    assert "вручну" in error


def test_plan_replaces_dynamic_lease() -> None:
    dyn = {".id": "*9", "address": "10.0.0.150", "mac-address": "14:88:17:96:63:22",
           "server": "defconf", "dynamic": "true"}  # fmt: skip
    plan = make_plan(R, {7: _spec()}, {1: T}, _state(lease=[dyn]))
    lease_ops = [(o.action, o.ros_id) for o in plan.ops if o.path == LEASE]
    assert lease_ops == [("remove", "*9"), ("add", None)]


def test_plan_without_anchor_skips_isp_rule() -> None:
    plan = make_plan(R, {7: _spec(routing_table="ISP2")}, {1: T}, _state())
    assert not any(o.path == MANGLE for o in plan.ops)
    assert "правила-якоря" in plan.owner_errors[rosmod.Owner("host", 7)][0]
    assert plan.router_errors


def test_plan_removes_objects_of_unknown_and_archived_hosts() -> None:
    items = [
        {".id": "*1", "address": "10.0.0.8", "mac-address": "02:00:00:00:00:08",
         "server": "defconf", "comment": "dbl:8:old-pc"},
        {".id": "*2", "address": "10.0.0.9", "mac-address": "02:00:00:00:00:09",
         "server": "defconf", "comment": "dbl:99:ghost"},
    ]  # fmt: skip
    hosts = {8: _spec(id=8, hostname="old-pc", archived=True)}
    plan = make_plan(R, hosts, {1: T}, _state(lease=items))
    assert [(o.action, o.ros_id, o.owner_label) for o in plan.ops] == [
        ("remove", "*1", "old-pc"),
        ("remove", "*2", "ghost"),
    ]


# --- повна синхронізація з БД і фейковим роутером ---


def test_sync_creates_objects_and_is_idempotent(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    h = _host(db, world, isp_id=str(world.isp.id))
    assert db.scalar(select(SyncJob.reason)) == "host"

    result = _sync(db_factory, ros, world)
    assert result is not None
    assert (result.status, result.error) == ("ok", None)
    lease = ros.find(LEASE, comment="dbl:1:buh-pc-01")
    assert lease[0]["address"] == "1.2.3.4"
    assert lease[0]["mac-address"] == "14:88:17:96:63:22"
    assert ros.find(ARP, comment="dbl:1:buh-pc-01")[0]["interface"] == "bridge"
    assert ros.find(ALIST, comment="dbl:1:buh-pc-01")[0]["disabled"] == "false"
    assert ros.find(QUEUE, comment="dbl:1:buh-pc-01")[0]["max-limit"] == "100000000/100000000"
    rule = ros.find(MANGLE, comment="dbl:1:buh-pc-01:isp")[0]
    assert rule["new-routing-mark"] == "ISP2"
    assert rule["dst-address-list"] == "!internal_networks"
    # Правило стоїть одразу після якоря.
    assert [i[".id"] for i in ros.items(MANGLE)].index(rule[".id"]) == 2

    db.refresh(h)
    assert h.sync_status == "ok"
    assert h.synced_at is not None
    assert db.scalar(select(SyncJob.id)) is None
    (ev,) = _events(db, "sync.applied")
    assert ev.object_id == str(h.id)
    assert ev.actor == "reconciler"
    assert ev.router_ops is not None
    assert {op["path"] for op in ev.router_ops} == {LEASE, ARP, ALIST, QUEUE, MANGLE}
    assert ev.details is not None
    assert ev.details["host_ip"] == "1.2.3.4"

    # Повторний прохід нічого не змінює і не пише в журнал.
    writes_before = len(_writes(ros))
    again = _sync(db_factory, ros, world)
    assert again is not None
    assert again.ops == 0
    assert len(_writes(ros)) == writes_before
    assert len(_events(db, "sync.applied", "drift.corrected")) == 1


def test_values_as_routeros_returns_them_are_not_drift(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    _host(db, world)
    _sync(db_factory, ros, world)
    q = ros.find(QUEUE, comment="dbl:1:buh-pc-01")[0]
    q.update({"max-limit": "100M/100M", "burst-time": "00:00:00/0s", "limit-at": "0/0",
              "target": "1.2.3.4", "disabled": "no"})  # fmt: skip
    del q["burst-limit"]
    ros.find(LEASE, comment="dbl:1:buh-pc-01")[0]["mac-address"] = "14:88:17:96:63:22".lower()
    result = _sync(db_factory, ros, world)
    assert result is not None
    assert result.ops == 0


def test_drift_is_corrected_and_logged(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    h = _host(db, world)
    _sync(db_factory, ros, world)
    # Хтось на роутері змінив MAC у lease і видалив запис доступу.
    lease = ros.find(LEASE, comment="dbl:1:buh-pc-01")[0]
    lease["mac-address"] = "02:00:00:00:00:99"
    allow = ros.find(ALIST, comment="dbl:1:buh-pc-01")[0]
    ros.items(ALIST).remove(allow)
    # І додав «наш» запис для неіснуючого хоста.
    ros.items(ARP).append({".id": "*Z", "address": "1.2.3.77", "mac-address": "02:00:00:00:00:77",
                           "interface": "bridge", "comment": "dbl:77:ghost"})  # fmt: skip

    _sync(db_factory, ros, world)
    assert lease["mac-address"] == "14:88:17:96:63:22"
    assert ros.find(ALIST, comment="dbl:1:buh-pc-01")
    assert not ros.find(ARP, comment="dbl:77:ghost")

    events = _events(db, "drift.corrected")
    by_object = {ev.object_id: ev for ev in events}
    host_ev = by_object[str(h.id)]
    assert host_ev.router_ops is not None
    set_op = next(op for op in host_ev.router_ops if op["op"] == "set")
    assert set_op["before"] == {"mac-address": "02:00:00:00:00:99"}
    assert set_op["values"] == {"mac-address": "14:88:17:96:63:22"}
    assert any(op["op"] == "add" and op["path"] == ALIST for op in host_ev.router_ops)
    ghost = by_object["77"]
    assert ghost.object_label == "ghost"
    assert ghost.router_ops is not None
    assert ghost.router_ops[0]["op"] == "remove"


def test_disable_and_archive_drop_connections(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    h = _host(db, world)
    _sync(db_factory, ros, world)
    service.set_enabled(db, ACTOR, h.id, False)
    _sync(db_factory, ros, world)
    allow = ros.find(ALIST, comment="dbl:1:buh-pc-01")[0]
    assert allow["disabled"] == "true"
    assert ros.find(LEASE, comment="dbl:1:buh-pc-01")  # lease, ARP і швидкість лишаються
    assert ros.scripts == [conntrack_script("1.2.3.4")]
    (ev,) = _events(db, "sync.applied")[-1:]
    assert ev.router_ops is not None
    assert ev.router_ops[-1]["op"] == "conntrack"

    service.set_enabled(db, ACTOR, h.id, True)
    _sync(db_factory, ros, world)
    assert allow["disabled"] == "false"
    assert len(ros.scripts) == 1  # увімкнення з'єднань не скидає

    service.archive_host(db, ACTOR, h.id)
    _sync(db_factory, ros, world)
    for path in (LEASE, ARP, ALIST, QUEUE):
        assert _ours(ros, path) == []
    assert len(ros.scripts) == 2
    db.refresh(h)
    assert h.sync_status == "ok"


def test_conntrack_script_is_exact_match() -> None:
    script = conntrack_script("10.1.2.3")
    assert 'src-address~"^10[.]1[.]2[.]3(:|\\$)"' in script
    assert script.startswith("/ip firewall connection remove [find where ")


def test_foreign_conflict_sets_error_once(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    h = _host(db, world)
    ros.items(LEASE).append({".id": "*U", "address": "1.2.3.200", "mac-address": h.mac,
                             "server": "defconf", "comment": "Ubilling user 5"})  # fmt: skip
    result = _sync(db_factory, ros, world)
    assert result is not None
    assert result.status == "partial"
    db.refresh(h)
    assert h.sync_status == "error"
    assert h.sync_error is not None
    assert "Ubilling user 5" in h.sync_error
    assert _ours(ros, LEASE) == []
    _sync(db_factory, ros, world)
    assert len(_events(db, "sync.error")) == 2  # хост і роутер — по одному разу
    # Після прибирання чужого запису все синхронізується.
    ros.items(LEASE).remove(ros.find(LEASE, comment="Ubilling user 5")[0])
    _sync(db_factory, ros, world)
    db.refresh(h)
    assert h.sync_status == "ok"
    assert db.scalar(select(Host.sync_error).where(Host.id == h.id)) is None
    assert _events(db, "sync.restored")


def test_router_api_error_marks_host(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    h = _host(db, world)
    ros.fail[("PUT", "/rest/queue/simple")] = "invalid value for argument max-limit"
    result = _sync(db_factory, ros, world)
    assert result is not None
    assert result.status == "partial"
    db.refresh(h)
    assert h.sync_status == "error"
    assert h.sync_error is not None
    assert "max-limit" in h.sync_error
    (ev,) = _events(db, "sync.applied")
    assert ev.result == "error"
    assert ros.find(LEASE, comment="dbl:1:buh-pc-01")  # інші об'єкти створено


def test_router_down_retries_with_backoff(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    h = _host(db, world)
    ros.down = True
    now = datetime.now(UTC)
    result = sync_router(db_factory, world.router.id, BOX, ros.factory, now)
    assert result is not None
    assert result.status == "error"
    job = db.scalar(select(SyncJob))
    assert job is not None
    db.refresh(job)
    assert job.attempts == 1
    assert job.run_after == now + timedelta(seconds=30)
    db.refresh(h)
    assert h.sync_status == "pending"
    sync_router(db_factory, world.router.id, BOX, ros.factory, now)
    assert len(_events(db, "sync.error")) == 1  # та сама помилка не повторюється в журналі
    # Поки не минула затримка і інтервал — роутер не синхронізується.
    assert jobs.due_router_ids(db, now + timedelta(seconds=10)) == []
    later = now + timedelta(seconds=301)
    assert jobs.due_router_ids(db, later) == [world.router.id]

    ros.down = False
    sync_due(db_factory, BOX, ros.factory, later)
    db.refresh(h)
    assert h.sync_status == "ok"
    assert _events(db, "sync.restored")
    r = db.get(Router, world.router.id)
    assert r is not None
    db.refresh(r)
    assert (r.last_sync_status, r.last_sync_error) == ("ok", None)


def test_host_changed_during_sync_stays_pending(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    h = _host(db, world)
    changed = False

    def change_host(request: httpx.Request) -> None:
        nonlocal changed
        if not changed and request.method == "PUT":
            changed = True
            with db_factory() as other:
                host = other.get(Host, h.id)
                assert host is not None
                service.set_enabled(other, ACTOR, host.id, False)

    ros.on_request = change_host
    _sync(db_factory, ros, world)
    db.refresh(h)
    assert h.sync_status == "pending"  # зміна під час синхронізації не загубилась
    assert db.scalar(select(SyncJob.id)) is not None
    ros.on_request = None
    _sync(db_factory, ros, world)
    db.refresh(h)
    assert h.sync_status == "ok"
    assert ros.find(ALIST, comment="dbl:1:buh-pc-01")[0]["disabled"] == "true"


def test_pcq_mode_and_mangle_order(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    a = _host(db, world, isp_id=str(world.isp.id))
    b = _host(db, world, hostname="pc-b", mac="02:00:00:00:00:0b", tariff_id=str(world.tariff2.id))
    _sync(db_factory, ros, world)
    assert len(_ours(ros, QUEUE)) == 2

    form = {**routers.router_snapshot(world.router), "queue_mode": "pcq", "password": ""}
    routers.update_router(db, ACTOR, BOX, world.router.id, form)
    db.refresh(a)
    assert a.sync_status == "pending"
    _sync(db_factory, ros, world)

    assert _ours(ros, QUEUE) == []
    pcq = {
        (i["list"], i["address"]) for i in ros.items(ALIST) if i.get("list") in ("100mb", "20mb")
    }
    assert pcq == {("100mb", a.ip), ("20mb", b.ip)}
    types = {i["name"]: i for i in ros.items(QTYPE)}
    t1 = world.tariff.id
    assert types[f"dbl-t{t1}-down"]["pcq-classifier"] == "dst-address"
    assert types[f"dbl-t{t1}-up"]["pcq-rate"] == "100000000"
    trees = {i["name"] for i in ros.items(QTREE)}
    assert len(trees) == 4
    comments = [i.get("comment", "") for i in ros.items(MANGLE)]
    anchor = comments.index("dbl:anchor")
    t2 = world.tariff2.id
    assert comments[anchor:] == [
        "dbl:anchor",
        f"dbl:t{t1}:100 Мбіт:down",
        f"dbl:t{t1}:100 Мбіт:up",
        f"dbl:t{t2}:20 Мбіт:down",
        f"dbl:t{t2}:20 Мбіт:up",
        f"dbl:{a.id}:buh-pc-01:isp",
        "після якоря",
    ]
    assert _events(db, "sync.applied")
    assert not _events(db, "drift.corrected")

    # Хтось переставив правило — наступна перевірка повертає порядок і пише drift.
    items = ros.items(MANGLE)
    rule = next(i for i in items if i.get("comment") == f"dbl:{a.id}:buh-pc-01:isp")
    items.remove(rule)
    items.insert(0, rule)
    _sync(db_factory, ros, world)
    assert [i.get("comment") for i in ros.items(MANGLE)][anchor:] == comments[anchor:]
    (drift,) = _events(db, "drift.corrected")
    assert drift.router_ops is not None
    assert drift.router_ops[0]["op"] == "move"

    # Перейменування профілю — це зміна в dBilling, а не drift.
    tariffs.update_tariff(db, ACTOR, t1, {**tariffs.form_values(world.tariff), "name": "Швидкий"})
    _sync(db_factory, ros, world)
    assert f"dbl:t{t1}:Швидкий:down" in [i.get("comment") for i in ros.items(MANGLE)]
    assert len(_events(db, "drift.corrected")) == 1
    tariff_ev = [e for e in _events(db, "sync.applied") if e.object_type == "tariff"]
    assert tariff_ev


def test_due_routers_and_disabled_router(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    now = datetime.now(UTC)
    assert jobs.due_router_ids(db, now) == [world.router.id]  # ще не синхронізувався
    sync_router(db_factory, world.router.id, BOX, ros.factory, now)
    assert jobs.due_router_ids(db, now + timedelta(seconds=10)) == []
    _host(db, world)  # запит у черзі — синхронізувати одразу
    assert jobs.due_router_ids(db, datetime.now(UTC)) == [world.router.id]

    form = {**routers.router_snapshot(world.router), "enabled": False, "password": ""}
    routers.update_router(db, ACTOR, BOX, world.router.id, form)
    assert jobs.due_router_ids(db, datetime.now(UTC)) == []
    assert sync_router(db_factory, world.router.id, BOX, ros.factory) is None
