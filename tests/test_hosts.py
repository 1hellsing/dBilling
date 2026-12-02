from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from dbilling import audit
from dbilling.catalog import custom_fields, locations, routers, tariffs
from dbilling.catalog.common import ValidationFailed
from dbilling.hosts import query, service
from dbilling.hosts.values import normalize_mac, search_terms
from dbilling.models import AuditEvent, CustomField, Host
from tests.conftest import FakeRouterOS
from tests.hosts_world import ACTOR, World, build_world


@pytest.fixture
def world(db: Session, ros: FakeRouterOS) -> World:
    return build_world(db, ros)


def _create(db: Session, world: World, **overrides: Any) -> service.SaveResult:
    return service.create_host(db, ACTOR, world.host_data(**overrides), world.probe)


def _events(db: Session, action: str) -> list[AuditEvent]:
    stmt = select(AuditEvent).where(AuditEvent.action == action).order_by(AuditEvent.id)
    return list(db.scalars(stmt))


def _find(db: Session, **kw: Any) -> list[str]:
    return [h.hostname for h in query.search(db, query.HostFilter(**kw)).hosts]


# --- значення ---


@pytest.mark.parametrize(
    "raw",
    [
        "14:88:17:96:63:22",
        "14-88-17-96-63-22",
        "148817966322",
        "1488.1796.6322",
        " 14 88 17 96 63 22 ",
    ],
)
def test_normalize_mac_formats(raw: str) -> None:
    assert normalize_mac(raw) == "14:88:17:96:63:22"


@pytest.mark.parametrize("raw", ["", "14:88:17:96:63", "zz:88:17:96:63:22", "01:00:5e:00:00:01",
                                 "ff:ff:ff:ff:ff:ff", "00:00:00:00:00:00"])  # fmt: skip
def test_normalize_mac_rejects(raw: str) -> None:
    with pytest.raises(ValueError, match=r"\w"):
        normalize_mac(raw)


def test_search_terms_mac_variants() -> None:
    assert search_terms("14-88-17 Петренко") == [["14-88-17", "148817"], ["петренко"]]
    assert search_terms("1.2.3") == [["1.2.3"]]  # IP не перетворюється на MAC
    assert search_terms("1488.1796") == [["1488.1796", "14881796"]]  # формат Cisco
    assert search_terms("Олен’ка") == [["олен'ка"]]


# --- створення і IP ---


def test_create_assigns_lowest_ip_free_in_db_and_on_router(db: Session, world: World) -> None:
    # .1 — шлюз, .2 — lease/ARP іншого ПК, .3 — у ALLOW на роутері.
    result = _create(db, world)
    h = result.host
    assert (h.ip, h.mac, h.router_id) == ("1.2.3.4", "14:88:17:96:63:22", world.router.id)
    assert h.enabled
    assert h.sync_status == "pending"
    assert h.created_by == "ivan"
    assert result.notices == []
    assert "головний корпус" in h.search_text
    assert "148817966322" in h.search_text

    (ev,) = _events(db, "host.create")
    assert ev.object_id == str(h.id)
    assert ev.object_label == "buh-pc-01"
    assert ev.after is not None
    assert ev.after["location"] == "Головний корпус / 1 / 101 Бухгалтерія"
    assert ev.after["tariff"] == "100 Мбіт"
    assert ev.details == {"host_ip": "1.2.3.4", "host_mac": "14:88:17:96:63:22"}

    second = _create(db, world, hostname="pc-2", mac="14:88:17:96:63:23").host
    assert second.ip == "1.2.3.5"


def test_router_unreachable_checks_only_db(db: Session, world: World, ros: FakeRouterOS) -> None:
    ros.down = True
    result = _create(db, world)
    assert result.host.ip == "1.2.3.2"
    assert result.notices == [service.NOTICE_UNCHECKED]
    (ev,) = _events(db, "host.create")
    assert ev.details is not None
    assert "не виконано" in ev.details["router_check"]


@pytest.mark.parametrize(
    ("ip", "message"),
    [
        ("10.0.0.5", "поза підмережею"),
        ("1.2.3.1", "шлюз"),
        ("1.2.3.0", "адреса мережі"),
        ("1.2.3.255", "broadcast"),
        ("1.2.3.2", "інший пристрій"),
        ("1.2.3.300", "некоректна"),
    ],
)
def test_manual_ip_rejected(db: Session, world: World, ip: str, message: str) -> None:
    with pytest.raises(ValidationFailed, match=message):
        _create(db, world, ip=ip)
    assert db.scalar(select(Host.id)) is None


def test_manual_ip_excluded_and_taken(db: Session, world: World) -> None:
    routers.update_dhcp(db, ACTOR, world.dhcp.id, {
        "subnet": "1.2.3.0/24", "gateway": "1.2.3.1", "alloc_start": "1.2.3.10",
        "alloc_end": "1.2.3.20", "excluded": "1.2.3.10-1.2.3.11", "enabled": True,
    })  # fmt: skip
    with pytest.raises(ValidationFailed, match="виключеннях"):
        _create(db, world, ip="1.2.3.11")
    assert _create(db, world).host.ip == "1.2.3.12"  # автопризначення — з діапазону
    with pytest.raises(ValidationFailed, match="вже має хост «buh-pc-01»"):
        _create(db, world, hostname="x", mac="02:00:00:00:00:09", ip="1.2.3.12")
    # Поза діапазоном, але в підмережі — можна.
    assert _create(db, world, hostname="y", mac="02:00:00:00:00:0a", ip="1.2.3.200").host.ip


def test_same_pc_on_router_is_warning_not_error(db: Session, world: World) -> None:
    # Записи роутера з тим самим MAC (той самий ПК, напр. після Ubilling) не блокують.
    result = _create(db, world, mac="AA:00:00:00:00:02", ip="1.2.3.2")
    assert result.host.ip == "1.2.3.2"
    assert result.notices == [service.NOTICE_ROUTER_WARN]
    (ev,) = _events(db, "host.create")
    assert ev.details is not None
    assert any("lease defconf" in w for w in ev.details["router_warnings"])

    only_list = _create(db, world, hostname="pc3", mac="02:00:00:00:00:03", ip="1.2.3.3")
    assert only_list.notices == [service.NOTICE_ROUTER_WARN]


def test_auto_ip_warns_about_foreign_entries_for_mac(db: Session, world: World) -> None:
    result = _create(db, world, mac="aa:00:00:00:00:02")
    assert result.host.ip == "1.2.3.4"
    assert result.notices == [service.NOTICE_ROUTER_WARN]


def test_no_free_ip(db: Session, world: World) -> None:
    routers.update_dhcp(db, ACTOR, world.dhcp.id, {
        "subnet": "1.2.3.0/24", "gateway": "1.2.3.1", "alloc_start": "1.2.3.2",
        "alloc_end": "1.2.3.4", "excluded": "", "enabled": True,
    })  # fmt: skip
    _create(db, world)
    with pytest.raises(ValidationFailed, match="немає вільних IP"):
        _create(db, world, hostname="b", mac="02:00:00:00:00:01")


def test_validation_errors_are_collected(db: Session, world: World) -> None:
    with pytest.raises(ValidationFailed) as exc:
        _create(db, world, hostname="bad name", mac="xx", owner_name=" ", room_id="")
    text = " ".join(exc.value.errors)
    for part in ("Hostname", "MAC", "ПІБ", "Кабінет"):
        assert part in text


def test_isp_must_belong_to_same_router(db: Session, world: World, ros: FakeRouterOS) -> None:
    from tests.hosts_world import BOX

    other = routers.create_router(db, ACTOR, BOX, {
        "name": "R2", "rest_url": "https://192.0.2.2", "username": "u", "password": "p",
    })  # fmt: skip
    foreign_isp = routers.create_isp(db, ACTOR, other.id, {"name": "X", "routing_table": "ISP1"})
    with pytest.raises(ValidationFailed, match="іншому роутеру"):
        _create(db, world, isp_id=str(foreign_isp.id))
    assert _create(db, world, isp_id=str(world.isp.id)).host.isp_id == world.isp.id


def test_mac_unique_among_active(db: Session, world: World) -> None:
    first = _create(db, world).host
    with pytest.raises(ValidationFailed, match="вже має хост «buh-pc-01»"):
        _create(db, world, hostname="dup", mac="148817966322")
    service.archive_host(db, ACTOR, first.id)
    again = _create(db, world, hostname="new-pc").host  # MAC і IP звільнились
    assert again.ip == first.ip
    with pytest.raises(ValidationFailed, match="вже має хост «new-pc»"):
        service.restore_host(db, ACTOR, first.id, world.probe)


# --- зміни ---


def test_update_records_only_changes(db: Session, world: World) -> None:
    h = _create(db, world).host
    data = world.host_data(ip=h.ip)
    assert service.update_host(db, ACTOR, h.id, data, world.probe).notices == []
    assert _events(db, "host.update") == []

    h.sync_status = "ok"
    db.commit()
    data["owner_name"] = "Іваненко Петро"
    service.update_host(db, ACTOR, h.id, data, world.probe)
    (ev,) = _events(db, "host.update")
    assert ev.before == {"owner_name": "Петренко Олена Іванівна"}
    assert ev.after == {"owner_name": "Іваненко Петро"}
    assert h.sync_status == "ok"  # ПІБ на роутер не впливає

    data.update(hostname="buh-pc-02", tariff_id=str(world.tariff2.id), room_id=str(world.room2.id))
    service.update_host(db, ACTOR, h.id, data, world.probe)
    ev = _events(db, "host.update")[-1]
    assert ev.after == {"hostname": "buh-pc-02", "location": "Головний корпус / 1 / 102",
                        "tariff": "20 Мбіт"}  # fmt: skip
    assert h.sync_status == "pending"
    assert "102" in h.search_text
    assert "20 мбіт" in h.search_text


def test_update_ip_rules(db: Session, world: World, ros: FakeRouterOS) -> None:
    a = _create(db, world).host
    b = _create(db, world, hostname="b", mac="02:00:00:00:00:0b").host
    with pytest.raises(ValidationFailed, match="вже має хост «buh-pc-01»"):
        service.update_host(db, ACTOR, b.id, world.host_data(hostname="b", mac=b.mac, ip=a.ip),
                            world.probe)  # fmt: skip
    # Незмінний IP не перевіряється на роутері (навіть якщо той недоступний).
    ros.down = True
    result = service.update_host(
        db, ACTOR, b.id, world.host_data(hostname="b2", mac=b.mac, ip=b.ip), world.probe
    )
    assert result.notices == []
    # Вручну — інший вільний; порожній IP — знову найменший вільний.
    ros.down = False
    data = world.host_data(hostname="b2", mac=b.mac, ip="1.2.3.50")
    assert service.update_host(db, ACTOR, b.id, data, world.probe).host.ip == "1.2.3.50"
    data["ip"] = ""
    assert service.update_host(db, ACTOR, b.id, data, world.probe).host.ip == "1.2.3.5"


def test_enable_disable_archive_restore_purge(db: Session, world: World) -> None:
    h = _create(db, world).host
    service.set_enabled(db, ACTOR, h.id, False)
    service.set_enabled(db, ACTOR, h.id, False)  # повтор — без події
    (ev,) = _events(db, "host.disable")
    assert (ev.before, ev.after) == ({"enabled": True}, {"enabled": False})
    service.set_enabled(db, ACTOR, h.id, True)
    assert len(_events(db, "host.enable")) == 1

    service.archive_host(db, ACTOR, h.id)
    assert h.archived
    assert h.deleted_by == "ivan"
    with pytest.raises(ValidationFailed, match="архіві"):
        service.set_enabled(db, ACTOR, h.id, False)
    with pytest.raises(ValidationFailed, match="архіві"):
        service.update_host(db, ACTOR, h.id, world.host_data(), world.probe)

    # Поки хост в архіві, його IP зайняли — при відновленні призначається новий.
    other = _create(db, world, hostname="other", mac="02:00:00:00:00:0c").host
    assert other.ip == h.ip
    restored = service.restore_host(db, ACTOR, h.id, world.probe)
    assert not h.archived
    assert restored.notices == [service.NOTICE_IP_CHANGED]
    assert h.ip == "1.2.3.5"
    (ev,) = _events(db, "host.restore")
    assert ev.details is not None
    assert ev.details["ip_changed"] == {"from": "1.2.3.4", "to": "1.2.3.5"}

    with pytest.raises(ValidationFailed, match="лише хост з архіву"):
        service.purge_host(db, ACTOR, h.id)
    service.archive_host(db, ACTOR, h.id)
    service.purge_host(db, ACTOR, h.id)
    assert db.get(Host, h.id) is None
    (ev,) = _events(db, "host.purge")
    assert ev.before is not None
    assert ev.before["hostname"] == "buh-pc-01"


def test_custom_fields(db: Session, world: World) -> None:
    custom_fields.create_field(db, ACTOR, {"key": "inv", "label": "Інв. номер", "type": "text",
                                           "required": True})  # fmt: skip
    custom_fields.create_field(db, ACTOR, {"key": "ram", "label": "RAM, ГБ", "type": "number"})
    custom_fields.create_field(db, ACTOR, {"key": "os", "label": "ОС", "type": "select",
                                           "options": "Windows 11\nLinux"})  # fmt: skip
    custom_fields.create_field(db, ACTOR, {"key": "wifi", "label": "Wi-Fi", "type": "bool"})
    custom_fields.create_field(db, ACTOR, {"key": "since", "label": "З", "type": "date"})

    with pytest.raises(ValidationFailed) as exc:
        _create(db, world, cf_ram="багато", cf_os="DOS", cf_since="31.02.2025")
    assert set(exc.value.errors) == {
        "Інв. номер: обов'язкове поле",
        "RAM, ГБ: очікується число",
        "ОС: значення не з переліку",
        "З: очікується дата",
    }
    h = _create(db, world, cf_inv="INV-0042", cf_ram="16", cf_os="Linux", cf_wifi="on",
                cf_since="01.09.2024").host  # fmt: skip
    assert h.custom == {"inv": "INV-0042", "ram": 16, "os": "Linux", "wifi": True,
                        "since": "2024-09-01"}  # fmt: skip
    assert "inv-0042" in h.search_text
    assert _find(db, q="INV-0042") == ["buh-pc-01"]

    # Значення вимкненого поля зберігається; варіант, прибраний зі списку, лишається допустимим.
    field = db.scalar(select(CustomField).where(CustomField.key == "inv"))
    assert field is not None
    custom_fields.set_active(db, ACTOR, field.id, False)
    assert _find(db, q="INV-0042") == []  # неактивні поля не шукаються
    os_field = db.scalar(select(CustomField).where(CustomField.key == "os"))
    assert os_field is not None
    custom_fields.update_field(db, ACTOR, os_field.id, {"label": "ОС", "options": "Windows 11"})
    service.update_host(db, ACTOR, h.id, world.host_data(ip=h.ip, cf_os="Linux", cf_ram="8,0"),
                        world.probe)  # fmt: skip
    assert h.custom == {"inv": "INV-0042", "ram": 8, "os": "Linux"}


# --- пошук ---


def test_search_and_filters(db: Session, world: World) -> None:
    a = _create(db, world, notes="Принтер поруч").host
    b = _create(db, world, hostname="Sklad-PC", mac="02:00:00:00:AB:CD",
                owner_name="Олександр Ткач", room_id=str(world.room2.id),
                tariff_id=str(world.tariff2.id), isp_id=str(world.isp.id)).host  # fmt: skip
    assert _find(db, q="14-88-17") == ["buh-pc-01"]
    assert _find(db, q="9663") == ["buh-pc-01"]
    assert _find(db, q="ab:cd") == ["Sklad-PC"]
    assert _find(db, q="02-00-00-00-ab") == ["Sklad-PC"]
    assert _find(db, q="ПЕТРЕНКО олена") == ["buh-pc-01"]
    assert _find(db, q="sklad") == ["Sklad-PC"]
    assert _find(db, q="бухгалтерія принтер") == ["buh-pc-01"]
    assert _find(db, q="isp2") == ["Sklad-PC"]
    assert _find(db, q="1.2.3.") == ["buh-pc-01", "Sklad-PC"]
    assert _find(db, q="100%") == []  # спецсимволи LIKE екрануються

    assert _find(db, room_id=world.room2.id) == ["Sklad-PC"]
    assert _find(db, tariff_id=world.tariff.id) == ["buh-pc-01"]
    assert _find(db, isp="none") == ["buh-pc-01"]
    assert _find(db, isp=str(world.isp.id)) == ["Sklad-PC"]
    assert _find(db, sort="ip", desc=True) == ["Sklad-PC", "buh-pc-01"]

    service.set_enabled(db, ACTOR, b.id, False)
    assert _find(db, state="enabled") == ["buh-pc-01"]
    assert _find(db, state="disabled") == ["Sklad-PC"]
    service.archive_host(db, ACTOR, a.id)
    assert _find(db) == ["Sklad-PC"]
    assert _find(db, state="archived") == ["buh-pc-01"]
    assert _find(db, state="all") == ["buh-pc-01", "Sklad-PC"]

    params = query.HostFilter(q="x", sort="ip", desc=True).as_params(with_sort=False)
    assert params == {"q": "x"}


def test_paging(db: Session, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(query, "PAGE_SIZE", 2)
    for i in range(5):
        _create(db, world, hostname=f"pc-{i}", mac=f"02:00:00:00:00:1{i}")
    page = query.search(db, query.HostFilter(sort="ip"), page=3)
    assert (page.total, page.pages, page.page) == (5, 3, 3)
    assert [h.hostname for h in page.hosts] == ["pc-4"]
    assert query.search(db, query.HostFilter(), page=99).page == 3


def test_catalog_rename_reindexes_hosts(db: Session, world: World) -> None:
    h = _create(db, world, isp_id=str(world.isp.id)).host
    locations.update_room(db, ACTOR, world.room.id, name="105 Каса", notes="")
    tariffs.update_tariff(db, ACTOR, world.tariff.id, {**tariffs.form_values(world.tariff),
                                                       "name": "Швидкий"})  # fmt: skip
    routers.update_isp(db, ACTOR, world.isp.id, {"name": "Київстар", "routing_table": "ISP2"})
    b = world.room.floor.building
    locations.update_building(db, ACTOR, b.id, name="Корпус Б", address="", notes="")
    db.refresh(h)
    for word in ("105 каса", "швидкий", "київстар", "корпус б"):
        assert word in h.search_text
    assert "бухгалтерія" not in h.search_text


def test_catalog_delete_blocked_by_hosts(db: Session, world: World) -> None:
    h = _create(db, world, isp_id=str(world.isp.id)).host
    cases: list[Callable[[], None]] = [
        lambda: locations.delete_room(db, ACTOR, world.room.id),
        lambda: locations.delete_floor(db, ACTOR, world.room.floor_id),
        lambda: locations.delete_building(db, ACTOR, world.room.floor.building_id),
        lambda: tariffs.delete_tariff(db, ACTOR, world.tariff.id),
        lambda: routers.delete_isp(db, ACTOR, world.isp.id),
        lambda: routers.delete_dhcp(db, ACTOR, world.dhcp.id),
        lambda: routers.delete_router(db, ACTOR, world.router.id),
    ]
    for delete in cases:
        with pytest.raises(ValidationFailed, match=r"прив'язано хостів — 1$"):
            delete()
    service.archive_host(db, ACTOR, h.id)
    with pytest.raises(ValidationFailed, match="з них в архіві — 1"):
        locations.delete_room(db, ACTOR, world.room.id)
    service.purge_host(db, ACTOR, h.id)
    locations.delete_room(db, ACTOR, world.room.id)  # тепер можна
    locations.delete_room(db, ACTOR, world.room2.id)
    routers.delete_router(db, ACTOR, world.router.id)


def test_audit_log_fields_have_host_ip_and_mac(db: Session, world: World) -> None:
    _create(db, world)
    (ev,) = _events(db, "host.create")
    fields = audit._log_fields(ev)
    assert fields["host_ip"] == "1.2.3.4"
    assert fields["host_mac"] == "14:88:17:96:63:22"
