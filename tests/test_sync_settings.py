from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from dbilling.models import AuditEvent, SyncJob
from dbilling.settings_store import SyncConfig, load_sync, save_sync
from dbilling.sync import jobs
from dbilling.sync.runner import sync_router
from tests.conftest import FakeRouterOS, csrf_from, login_as
from tests.hosts_world import ACTOR, BOX, World, build_world


@pytest.fixture
def world(db: Session, ros: FakeRouterOS) -> World:
    return build_world(db, ros)


def _save(db: Session, **values: int) -> None:
    save_sync(db, SyncConfig(**values), actor="ivan", actor_role="admin", actor_ip=None)


def test_backoff_uses_settings() -> None:
    cfg = SyncConfig(retry_min_sec=10, retry_max_sec=50)
    assert [jobs.backoff(n, cfg).total_seconds() for n in (1, 2, 3, 4, 100)] == [
        10, 20, 40, 50, 50,
    ]  # fmt: skip


def test_retry_order_validated() -> None:
    with pytest.raises(ValueError, match="найдовший"):
        SyncConfig(retry_min_sec=100, retry_max_sec=50)


def test_full_check_interval_from_settings(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    now = datetime.now(UTC)
    sync_router(db_factory, world.router.id, BOX, ros.factory, now)
    assert jobs.due_router_ids(db, now + timedelta(seconds=299)) == []
    assert jobs.due_router_ids(db, now + timedelta(seconds=301)) == [world.router.id]
    _save(db, full_check_sec=3600)
    assert jobs.due_router_ids(db, now + timedelta(seconds=301)) == []
    assert jobs.due_router_ids(db, now + timedelta(seconds=3601)) == [world.router.id]


def test_retry_and_timeout_from_settings(
    db: Session, db_factory: sessionmaker[Session], ros: FakeRouterOS, world: World
) -> None:
    from dbilling.hosts import service

    _save(db, retry_min_sec=90, retry_max_sec=900, timeout_sec=7)
    service.create_host(db, ACTOR, world.host_data(), world.probe)
    timeouts: list[object] = []
    ros.on_request = lambda req: timeouts.append(req.extensions.get("timeout"))
    ros.down = True
    now = datetime.now(UTC)
    sync_router(db_factory, world.router.id, BOX, ros.factory, now)
    job = db.scalar(select(SyncJob))
    assert job is not None
    db.refresh(job)
    assert job.run_after == now + timedelta(seconds=90)
    assert timeouts
    assert all(t and t.get("connect") == 7 for t in timeouts)  # type: ignore[attr-defined]


def test_settings_page(client: TestClient, db: Session) -> None:
    login_as(client, "olena", "olena-pass")
    assert client.get("/settings/sync").status_code == 403
    client.cookies.clear()
    login_as(client, "ivan", "ivan-pass")
    page = client.get("/settings/sync")
    assert page.status_code == 200
    assert 'value="300"' in page.text
    form = {
        "csrf_token": csrf_from(page.text),
        "full_check_sec": "900",
        "retry_min_sec": "60",
        "retry_max_sec": "1200",
        "timeout_sec": "15",
    }
    saved = client.post("/settings/sync", data=form)
    assert saved.status_code == 303
    assert load_sync(db) == SyncConfig(
        full_check_sec=900, retry_min_sec=60, retry_max_sec=1200, timeout_sec=15
    )
    ev = db.scalar(select(AuditEvent).where(AuditEvent.object_id == "sync"))
    assert ev is not None
    assert ev.after == {"full_check_sec": 900, "retry_max_sec": 1200, "retry_min_sec": 60,
                        "timeout_sec": 15}  # fmt: skip

    bad = client.post("/settings/sync", data={**form, "full_check_sec": "5"})
    assert bad.status_code == 400
    assert "Повна перевірка роутерів: ціле число секунд від 30 до 86400" in bad.text
    order = client.post("/settings/sync", data={**form, "retry_max_sec": "10"})
    assert order.status_code == 400
    assert "найдовший інтервал повторів" in order.text
    assert load_sync(db).full_check_sec == 900
    assert "Синхронізація з MikroTik" in client.get("/settings").text


def test_routers_list_shows_sync_state(
    client: TestClient,
    db_factory: sessionmaker[Session],
    ros: FakeRouterOS,
    world: World,
) -> None:
    ros.down = True
    sync_router(db_factory, world.router.id, BOX, ros.factory)
    login_as(client, "ivan", "ivan-pass")
    page = client.get("/routers")
    assert "<th>Синхронізація</th>" in page.text
    assert "<th>Перевірка</th>" not in page.text
    assert '<span class="badge fail">помилка</span>' in page.text
    assert "connection refused" in page.text
    card = client.get(f"/routers/{world.router.id}")
    assert "<th>Інформація</th>" in card.text
