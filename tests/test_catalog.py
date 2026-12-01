from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from dbilling.catalog import custom_fields, locations, routers, tariffs
from dbilling.catalog.common import Actor, ValidationFailed
from dbilling.crypto import SecretBox
from dbilling.models import AuditEvent, DhcpServer, Floor, Room, Router
from tests.conftest import FakeRouterOS

ACTOR = Actor(username="ivan", role="admin", ip="10.0.0.5")
BOX = SecretBox("s" * 32)


def _audit(db: Session) -> list[AuditEvent]:
    return list(db.scalars(select(AuditEvent).order_by(AuditEvent.id)))


# --- локації ---


def test_location_tree_and_audit(db: Session) -> None:
    b = locations.create_building(
        db, ACTOR, name=" Головний ", address="вул. Шевченка, 1", notes=""
    )
    assert b.name == "Головний"
    f1 = locations.create_floor(db, ACTOR, building_id=b.id, name="1", sort_order=1)
    locations.create_floor(db, ACTOR, building_id=b.id, name="Цоколь", sort_order=0)
    r = locations.create_room(db, ACTOR, floor_id=f1.id, name="101", notes="бухгалтерія")
    assert locations.room_label(r) == "Головний / 1 / 101"

    tree = locations.list_buildings(db)
    assert [f.name for f in tree[0].floors] == ["Цоколь", "1"]

    with pytest.raises(ValidationFailed, match="вже існує"):
        locations.create_room(db, ACTOR, floor_id=f1.id, name="101", notes="")
    with pytest.raises(ValidationFailed, match="вже існує"):
        locations.create_floor(db, ACTOR, building_id=b.id, name="1", sort_order=0)
    with pytest.raises(ValidationFailed, match="порожнім"):
        locations.create_building(db, ACTOR, name="  ", address="", notes="")
    with pytest.raises(ValidationFailed, match="не знайдено"):
        locations.create_room(db, ACTOR, floor_id=999, name="x", notes="")

    locations.update_room(db, ACTOR, r.id, name="102", notes="бухгалтерія")
    ev = _audit(db)[-1]
    assert ev.action == "room.update"
    assert ev.before == {"name": "101"}
    assert ev.after == {"name": "102"}

    # Збереження без змін не пише подію.
    count = len(_audit(db))
    locations.update_room(db, ACTOR, r.id, name="102", notes="бухгалтерія")
    assert len(_audit(db)) == count


def test_building_delete_cascades(db: Session) -> None:
    b = locations.create_building(db, ACTOR, name="B", address="", notes="")
    f = locations.create_floor(db, ACTOR, building_id=b.id, name="1", sort_order=0)
    locations.create_room(db, ACTOR, floor_id=f.id, name="1", notes="")
    locations.delete_building(db, ACTOR, b.id)
    assert db.scalar(select(Floor)) is None
    assert db.scalar(select(Room)) is None
    assert _audit(db)[-1].action == "building.delete"


# --- профілі швидкості ---


def _tariff(**over: Any) -> dict[str, Any]:
    data = {
        "name": "100 Мбіт",
        "rate_down": "100M",
        "rate_up": "100M",
        "address_list_name": "100mb",
    }
    data.update(over)
    return data


def test_tariff_create_parses_rates(db: Session) -> None:
    t = tariffs.create_tariff(
        db, ACTOR,
        _tariff(burst_limit_down="150M", burst_threshold_down="80M", burst_time_sec="8",
                limit_at_down="", priority="5"),
    )  # fmt: skip
    assert t.rate_down == 100_000_000
    assert t.burst_limit_down == 150_000_000
    assert t.limit_at_down == 0
    assert t.priority == 5
    assert tariffs.form_values(t)["rate_up"] == "100M"
    assert tariffs.form_values(t)["limit_at_up"] == ""


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"rate_down": "0"}, "більше 0"),
        ({"rate_down": "abc"}, "некоректна швидкість"),
        ({"limit_at_down": "200M"}, "не може перевищувати"),
        (
            {"burst_limit_down": "50M", "burst_threshold_down": "40M", "burst_time_sec": "8"},
            "більше основної",
        ),
        ({"burst_limit_down": "150M", "burst_time_sec": "8"}, "Поріг burst"),
        ({"burst_limit_down": "150M", "burst_threshold_down": "80M"}, "Час burst"),
        ({"address_list_name": "100 mb"}, "Address-list"),
        ({"priority": "9"}, "Пріоритет"),
    ],
)
def test_tariff_validation(db: Session, over: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationFailed) as exc:
        tariffs.create_tariff(db, ACTOR, _tariff(**over))
    assert message in " ".join(exc.value.errors)


def test_tariff_unique(db: Session) -> None:
    tariffs.create_tariff(db, ACTOR, _tariff())
    with pytest.raises(ValidationFailed) as exc:
        tariffs.create_tariff(db, ACTOR, _tariff())
    assert len(exc.value.errors) == 2


# --- додаткові поля ---


def test_custom_field_lifecycle(db: Session) -> None:
    f = custom_fields.create_field(
        db, ACTOR,
        {"key": "dept", "label": "Відділ", "type": "select", "options": "IT\nБухгалтерія\nIT\n"},
    )  # fmt: skip
    assert f.options == ["IT", "Бухгалтерія"]
    with pytest.raises(ValidationFailed, match="вже існує"):
        custom_fields.create_field(db, ACTOR, {"key": "dept", "label": "X", "type": "text"})
    with pytest.raises(ValidationFailed, match="хоча б один варіант"):
        custom_fields.create_field(db, ACTOR, {"key": "x", "label": "X", "type": "select"})
    with pytest.raises(ValidationFailed, match="Ключ"):
        custom_fields.create_field(db, ACTOR, {"key": "Bad Key", "label": "X", "type": "text"})

    # Ключ і тип не змінюються, навіть якщо їх передати.
    changes = {"key": "other", "type": "text", "label": "Підрозділ", "options": "IT\nHR"}
    custom_fields.update_field(db, ACTOR, f.id, {**changes, "required": True})
    assert (f.key, f.type, f.label, f.options, f.required) == (
        "dept",
        "select",
        "Підрозділ",
        ["IT", "HR"],
        True,
    )
    custom_fields.set_active(db, ACTOR, f.id, False)
    assert not f.active
    assert [x.key for x in custom_fields.list_fields(db, active_only=True)] == []


# --- роутери ---


def _router(**over: Any) -> dict[str, Any]:
    data = {"name": "core", "rest_url": "https://192.0.2.1", "username": "dbilling",
            "password": "router-secret", "verify_tls": True, "queue_mode": "pcq"}  # fmt: skip
    data.update(over)
    return data


def test_router_password_encrypted_and_never_audited(db: Session) -> None:
    r = routers.create_router(db, ACTOR, BOX, _router())
    assert r.password_enc != "router-secret"
    assert BOX.decrypt(r.password_enc) == "router-secret"
    routers.update_router(db, ACTOR, BOX, r.id, _router(password="", queue_mode="simple"))
    assert BOX.decrypt(r.password_enc) == "router-secret"  # порожній пароль — без змін
    routers.update_router(db, ACTOR, BOX, r.id, _router(password="new-secret"))
    assert BOX.decrypt(r.password_enc) == "new-secret"
    for ev in _audit(db):
        dumped = repr((ev.before, ev.after, ev.details))
        assert "secret" not in dumped
        assert "password_enc" not in dumped
    assert _audit(db)[-1].after == {"password": "змінено", "queue_mode": "pcq"}


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"rest_url": "http://192.0.2.1"}, "https://"),
        ({"password": ""}, "обов'язковий"),
        ({"ca_pem": "not a cert"}, "PEM"),
        ({"allow_list_name": "bad name"}, "Address-list доступу"),
        ({"mangle_anchor_comment": 'a"b'}, "лапок"),
        ({"sync_interval_sec": "5"}, "Інтервал"),
    ],
)
def test_router_validation(db: Session, over: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationFailed) as exc:
        routers.create_router(db, ACTOR, BOX, _router(**over))
    assert message in " ".join(exc.value.errors)


def test_router_check_success_and_failure(db: Session, ros: FakeRouterOS) -> None:
    r = routers.create_router(db, ACTOR, BOX, _router())
    info = routers.check_router(db, ACTOR, BOX, r.id, ros.factory)
    assert info.version.startswith("7.16")
    assert r.last_check_ok
    assert r.last_check_info is not None
    assert r.last_check_info["identity"] == "core-router"

    ros.down = True
    with pytest.raises(ValidationFailed, match="Не вдалося підключитися"):
        routers.check_router(db, ACTOR, BOX, r.id, ros.factory)
    assert r.last_check_ok is False
    ev = _audit(db)[-1]
    assert (ev.action, ev.result) == ("router.check", "error")


def test_router_check_wrong_secret_key(db: Session, ros: FakeRouterOS) -> None:
    r = routers.create_router(db, ACTOR, BOX, _router())
    with pytest.raises(ValidationFailed, match="DBL_SECRET_KEY"):
        routers.check_router(db, ACTOR, SecretBox("other" * 8), r.id, ros.factory)


def test_dhcp_import_and_edit(db: Session, ros: FakeRouterOS) -> None:
    r = routers.create_router(db, ACTOR, BOX, _router())
    created = routers.import_dhcp(db, ACTOR, BOX, r.id, ["defconf"], ros.factory)
    d = created[0]
    assert (d.ros_name, d.interface, d.subnet, d.gateway) == (
        "defconf",
        "bridge",
        "1.2.3.0/24",
        "1.2.3.1",
    )
    assert (d.alloc_start, d.alloc_end) == ("1.2.3.1", "1.2.3.254")
    # Повторний імпорт не дублює.
    routers.import_dhcp(db, ACTOR, BOX, r.id, ["defconf"], ros.factory)
    assert len(db.scalars(select(DhcpServer)).all()) == 1
    # Сервер без підмережі не імпортується.
    with pytest.raises(ValidationFailed, match="підмережу"):
        routers.import_dhcp(db, ACTOR, BOX, r.id, ["guests"], ros.factory)

    routers.update_dhcp(
        db, ACTOR, d.id,
        {"subnet": "1.2.3.0/24", "gateway": "1.2.3.1", "alloc_start": "1.2.3.10",
         "alloc_end": "1.2.3.140", "excluded": "1.2.3.50\n1.2.3.60-1.2.3.70", "enabled": True},
    )  # fmt: skip
    assert d.alloc_start == "1.2.3.10"


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"subnet": "1.2.3.0/33"}, "Підмережа"),
        ({"gateway": "10.0.0.1"}, "Шлюз: поза підмережею"),
        ({"alloc_start": "1.2.3.200", "alloc_end": "1.2.3.100"}, "початок більший"),
        ({"alloc_end": "1.2.4.5"}, "в межах підмережі"),
        ({"alloc_start": "1.2.3.0"}, "в межах підмережі"),
        ({"excluded": "1.2.3.9-1.2.3.1"}, "навпаки"),
        ({"excluded": "10.0.0.5"}, "поза підмережею"),
        ({"excluded": "abc"}, "некоректна IPv4"),
    ],
)
def test_dhcp_validation(over: dict[str, Any], message: str) -> None:
    data = {"subnet": "1.2.3.0/24", "gateway": "1.2.3.1", "alloc_start": "1.2.3.10",
            "alloc_end": "1.2.3.100", **over}  # fmt: skip
    with pytest.raises(ValidationFailed) as exc:
        routers._parse_dhcp(data)
    assert message in " ".join(exc.value.errors)


def test_isp(db: Session) -> None:
    r = routers.create_router(db, ACTOR, BOX, _router())
    isp = routers.create_isp(db, ACTOR, r.id, {"name": "ISP2", "routing_table": "ISP2"})
    with pytest.raises(ValidationFailed, match="вже існує"):
        routers.create_isp(db, ACTOR, r.id, {"name": "ISP2", "routing_table": "ISP1"})
    with pytest.raises(ValidationFailed, match="Таблиця"):
        routers.create_isp(db, ACTOR, r.id, {"name": "X", "routing_table": "bad table"})
    routers.update_isp(db, ACTOR, isp.id, {"name": "Резервний", "routing_table": "ISP2"})
    assert _audit(db)[-1].after == {"name": "Резервний"}
    routers.delete_router(db, ACTOR, r.id)
    assert db.scalar(select(Router)) is None
