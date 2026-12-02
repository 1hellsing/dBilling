from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from dbilling.catalog import tariffs
from dbilling.catalog.common import ValidationFailed
from dbilling.hosts import schedule, service
from dbilling.models import AuditEvent, Host, ScheduledAction, SyncJob
from tests.conftest import FakeRouterOS, csrf_from, login_as
from tests.hosts_world import ACTOR, World, build_world

KYIV = ZoneInfo("Europe/Kyiv")
NOW = datetime(2026, 12, 2, 10, 0, tzinfo=UTC)  # 12:00 у Києві


@pytest.fixture
def world(db: Session, ros: FakeRouterOS) -> World:
    return build_world(db, ros)


def _host(db: Session, world: World, **overrides: str) -> Host:
    return service.create_host(db, ACTOR, world.host_data(**overrides), world.probe).host


def _plan(db: Session, h: Host, action: str, run_at: datetime, note: str = "") -> ScheduledAction:
    form = schedule.ScheduleForm(action=action, run_at=run_at, note=note)
    return schedule.create(db, ACTOR, h.id, form)


def _events(db: Session, action: str) -> list[AuditEvent]:
    return list(db.scalars(select(AuditEvent).where(AuditEvent.action == action)))


def _action(db: Session, action_id: int) -> ScheduledAction:
    a = db.get(ScheduledAction, action_id)
    assert a is not None
    return a


def _enabled(db: Session, host_id: int) -> bool:
    h = db.get(Host, host_id)
    assert h is not None
    return h.enabled


# --- форма ---


def test_parse_absolute_local_time() -> None:
    form = schedule.parse_form(
        {"action": "disable", "run_at": "2026-12-02T18:30", "note": " відпустка "}, KYIV, NOW
    )
    assert form.run_at == datetime(2026, 12, 2, 16, 30, tzinfo=UTC)
    assert form.note == "відпустка"


@pytest.mark.parametrize(
    ("value", "unit", "delta"),
    [
        ("15", "min", timedelta(minutes=15)),
        ("2", "hour", timedelta(hours=2)),
        ("3", "day", timedelta(days=3)),
    ],
)
def test_parse_relative(value: str, unit: str, delta: timedelta) -> None:
    form = schedule.parse_form(
        {"action": "enable", "after_value": value, "after_unit": unit}, KYIV, NOW
    )
    assert form.run_at == NOW + delta


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"action": "disable"}, "вкажіть дату"),
        ({"action": "disable", "run_at": "2026-12-03T10:00", "after_value": "1"}, "щось одне"),
        ({"action": "disable", "run_at": "2026-12-02T11:59"}, "минув"),
        ({"action": "disable", "run_at": "вчора"}, "некоректні"),
        ({"action": "disable", "after_value": "0"}, "більше нуля"),
        ({"action": "disable", "after_value": "-5"}, "більше нуля"),
        ({"action": "disable", "after_value": "9999", "after_unit": "day"}, "5 років"),
        ({"action": "reboot", "after_value": "1"}, "оберіть дію"),
        ({"action": "disable", "after_value": "1", "note": "x" * 256}, "255"),
    ],
)
def test_parse_errors(data: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationFailed) as exc:
        schedule.parse_form(data, KYIV, NOW)
    assert any(message in e for e in exc.value.errors)


# --- створення, скасування ---


def test_create_and_cancel(db: Session, world: World) -> None:
    h = _host(db, world)
    a = _plan(db, h, "disable", datetime.now(UTC) + timedelta(hours=1), "відпустка")
    assert a.status == "pending"
    (ev,) = _events(db, "schedule.create")
    assert ev.object_type == "host"
    assert ev.object_id == str(h.id)
    assert ev.details is not None
    assert ev.details["note"] == "відпустка"
    assert schedule.pending_for_host(db, h.id) == [a]

    schedule.cancel(db, ACTOR, a.id)
    assert a.status == "cancelled"
    assert a.executed_by == ACTOR.username
    assert _events(db, "schedule.cancel")
    with pytest.raises(ValidationFailed):
        schedule.cancel(db, ACTOR, a.id)


def test_archive_cancels_and_blocks(db: Session, world: World) -> None:
    h = _host(db, world)
    a = _plan(db, h, "disable", datetime.now(UTC) + timedelta(hours=1))
    service.archive_host(db, ACTOR, h.id)
    db.refresh(a)
    assert a.status == "cancelled"
    assert a.outcome == "хост перенесено в архів"
    (ev,) = _events(db, "host.delete")
    assert ev.details is not None
    assert ev.details["cancelled_schedules"] == [a.id]
    with pytest.raises(ValidationFailed):
        _plan(db, h, "enable", datetime.now(UTC) + timedelta(hours=1))


def test_purge_removes_actions(db: Session, world: World) -> None:
    h = _host(db, world)
    _plan(db, h, "disable", datetime.now(UTC) + timedelta(hours=1))
    service.archive_host(db, ACTOR, h.id)
    service.purge_host(db, ACTOR, h.id)
    db.expire_all()
    assert db.scalars(select(ScheduledAction)).all() == []


# --- виконання ---


def test_run_due_disables_and_queues_sync(
    db: Session, db_factory: sessionmaker[Session], world: World
) -> None:
    h = _host(db, world)
    db.execute(delete(SyncJob))
    db.commit()
    now = datetime.now(UTC)
    due = _plan(db, h, "disable", now + timedelta(minutes=1), "відпустка")
    later = _plan(db, h, "enable", now + timedelta(days=1))

    assert schedule.run_due(db_factory, now) == 0  # ще не час
    assert schedule.run_due(db_factory, now + timedelta(minutes=2)) == 1
    db.expire_all()
    assert _enabled(db, h.id) is False
    assert _action(db, due.id).status == "done"
    assert _action(db, later.id).status == "pending"
    assert db.scalar(select(SyncJob)) is not None
    (ev,) = _events(db, "host.disable")
    assert ev.actor == "scheduler"
    assert ev.details is not None
    assert ev.details["schedule_id"] == due.id
    assert ev.details["scheduled_by"] == ACTOR.username

    assert schedule.run_due(db_factory, now + timedelta(days=2)) == 1
    db.expire_all()
    assert _enabled(db, h.id) is True


def test_run_due_without_change(
    db: Session, db_factory: sessionmaker[Session], world: World
) -> None:
    h = _host(db, world)
    a = _plan(db, h, "enable", datetime.now(UTC) + timedelta(minutes=1))
    schedule.run_due(db_factory, datetime.now(UTC) + timedelta(minutes=2))
    db.expire_all()
    done = _action(db, a.id)
    assert done.status == "done"
    assert done.outcome == "без змін: хост уже увімкнений"
    (ev,) = _events(db, "schedule.execute")
    assert ev.details is not None
    assert ev.details["changed"] is False
    assert not _events(db, "host.enable")


def test_run_due_archived_and_failure(
    db: Session,
    db_factory: sessionmaker[Session],
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    h1 = _host(db, world)
    h2 = _host(db, world, hostname="pc-2", mac="14:88:17:96:63:23")
    soon = datetime.now(UTC) + timedelta(minutes=1)
    a1 = _plan(db, h1, "disable", soon)
    a2 = _plan(db, h2, "disable", soon)
    h1.deleted_at = datetime.now(UTC)  # в архіві в обхід archive_host
    db.commit()

    def boom(*_args: Any, **_kw: Any) -> None:
        raise RuntimeError("БД недоступна")

    monkeypatch.setattr(service, "set_enabled", boom)
    assert schedule.run_due(db_factory, soon + timedelta(minutes=1)) == 2
    db.expire_all()
    r1, r2 = _action(db, a1.id), _action(db, a2.id)
    assert (r1.status, r1.outcome) == ("cancelled", "хост в архіві")
    assert r2.status == "failed"
    assert "БД недоступна" in (r2.outcome or "")
    (ev,) = [e for e in _events(db, "schedule.execute") if e.result == "error"]
    assert ev.actor == "scheduler"


# --- веб ---


def test_web_schedule_flow(client: TestClient, db: Session, world: World) -> None:
    h = _host(db, world)
    login_as(client, "ivan", "ivan-pass")
    card = client.get(f"/hosts/{h.id}")
    assert "Запланованих дій немає" in card.text
    token = csrf_from(card.text)

    bad = client.post(f"/hosts/{h.id}/schedule", data={"csrf_token": token, "action": "disable"})
    assert bad.status_code == 400
    assert "вкажіть дату й час" in bad.text

    ok = client.post(
        f"/hosts/{h.id}/schedule",
        data={
            "csrf_token": token,
            "action": "disable",
            "after_value": "2",
            "after_unit": "hour",
            "note": "відпустка",
        },
    )
    assert ok.status_code == 303
    card = client.get(ok.headers["location"])
    assert "Дію заплановано." in card.text
    assert "відпустка" in card.text
    (a,) = schedule.pending_for_host(db, h.id)

    listing = client.get("/hosts", params={"state": "scheduled"})
    assert "Знайдено: 1" in listing.text
    assert "Є заплановані дії" in listing.text
    page = client.get("/schedule")
    assert page.status_code == 200
    assert "buh-pc-01" in page.text
    assert f"/schedule/{a.id}/cancel" in page.text

    cancel = client.post(f"/schedule/{a.id}/cancel", data={"csrf_token": token, "back": "host"})
    assert cancel.status_code == 303
    assert cancel.headers["location"] == f"/hosts/{h.id}#schedule"
    again = client.post(f"/schedule/{a.id}/cancel", data={"csrf_token": token})
    assert again.status_code == 400
    assert "Знайдено: 0" in client.get("/hosts", params={"state": "scheduled"}).text
    done = client.get("/schedule", params={"status": "cancelled", "host_id": str(h.id)})
    assert "скасовано вручну" in done.text


def test_viewer_sees_but_cannot_schedule(client: TestClient, db: Session, world: World) -> None:
    h = _host(db, world)
    a = _plan(db, h, "disable", datetime.now(UTC) + timedelta(hours=1))
    login_as(client, "olena", "olena-pass")
    page = client.get("/schedule")
    assert page.status_code == 200
    assert "buh-pc-01" in page.text
    assert "/cancel" not in page.text
    card = client.get(f"/hosts/{h.id}")
    assert "Запланувати</legend>" not in card.text
    token = csrf_from(card.text)
    assert client.post(f"/schedule/{a.id}/cancel", data={"csrf_token": token}).status_code == 403
    assert client.post(f"/hosts/{h.id}/schedule", data={"csrf_token": token}).status_code == 403


# --- зміна швидкості ---


def test_parse_set_tariff_needs_tariff() -> None:
    data = {"action": "set_tariff", "after_value": "1", "after_unit": "hour"}
    with pytest.raises(ValidationFailed) as exc:
        schedule.parse_form(data, KYIV, NOW)
    assert exc.value.errors == ["оберіть новий профіль швидкості"]
    form = schedule.parse_form({**data, "tariff_id": "5"}, KYIV, NOW)
    assert (form.action, form.tariff_id) == ("set_tariff", 5)
    # Для увімкнення профіль ігнорується.
    assert (
        schedule.parse_form({**data, "action": "enable", "tariff_id": "5"}, KYIV, NOW).tariff_id
        is None
    )


def test_run_due_sets_tariff(db: Session, db_factory: sessionmaker[Session], world: World) -> None:
    h = _host(db, world)
    db.execute(delete(SyncJob))
    db.commit()
    soon = datetime.now(UTC) + timedelta(minutes=1)
    form = schedule.ScheduleForm("set_tariff", soon, "на час звіту", tariff_id=world.tariff2.id)
    a = schedule.create(db, ACTOR, h.id, form)
    (created,) = _events(db, "schedule.create")
    assert created.details is not None
    assert created.details["tariff"] == world.tariff2.name

    # Профіль із запланованою зміною видалити не можна.
    with pytest.raises(ValidationFailed) as exc:
        tariffs.delete_tariff(db, ACTOR, world.tariff2.id)
    assert "заплановано зміну швидкості" in exc.value.errors[0]

    assert schedule.run_due(db_factory, soon + timedelta(minutes=1)) == 1
    db.expire_all()
    host = db.get(Host, h.id)
    assert host is not None
    assert host.tariff_id == world.tariff2.id
    assert host.sync_status == "pending"
    assert db.scalar(select(SyncJob)) is not None
    done = _action(db, a.id)
    assert done.status == "done"
    assert done.outcome == f"Профіль швидкості змінено на «{world.tariff2.name}»"
    (ev,) = _events(db, "host.update")[-1:]
    assert ev.actor == "scheduler"
    assert ev.after == {"tariff": world.tariff2.name}
    assert ev.details is not None
    assert ev.details["schedule_id"] == a.id

    # Повторна така сама зміна — без змін.
    again = schedule.create(db, ACTOR, h.id, form)
    schedule.run_due(db_factory, soon + timedelta(minutes=2))
    db.expire_all()
    assert (_action(db, again.id).outcome or "").startswith("без змін")


def test_web_schedule_tariff(client: TestClient, db: Session, world: World) -> None:
    h = _host(db, world)
    login_as(client, "ivan", "ivan-pass")
    card = client.get(f"/hosts/{h.id}")
    assert 'data-show-if="sched_action=set_tariff"' in card.text
    assert "— поточний" in card.text
    token = csrf_from(card.text)
    base = {"csrf_token": token, "action": "set_tariff", "after_value": "1", "after_unit": "day"}
    bad = client.post(f"/hosts/{h.id}/schedule", data=base)
    assert bad.status_code == 400
    assert "оберіть новий профіль швидкості" in bad.text
    ok = client.post(f"/hosts/{h.id}/schedule", data={**base, "tariff_id": str(world.tariff2.id)})
    assert ok.status_code == 303
    card = client.get(ok.headers["location"]).text
    assert ">швидкість</span> " + world.tariff2.name in card
    assert world.tariff2.name in client.get("/schedule").text
