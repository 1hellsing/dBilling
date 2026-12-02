from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from dbilling.hosts import service, unknown
from tests.conftest import FakeRouterOS, csrf_from, login_as
from tests.hosts_world import ACTOR, BOX, World, build_world

Entry = dict[str, str]


def _entry(message: str, time: str = "2026-12-02 13:44:04", topics: str = "dhcp,debug") -> Entry:
    return {".id": "*1", "time": time, "topics": topics, "message": message}


def _discover(server: str, cid: str, time: str = "2026-12-02 13:44:04") -> Entry:
    return _entry(f"{server} received discover id 536966595 from 0.0.0.0 '{cid}'", time)


def test_client_id_mac() -> None:
    assert unknown.client_id_mac("1:c0:47:e:23:72:c8") == "C0:47:0E:23:72:C8"
    assert unknown.client_id_mac("c0:47:0e:23:72:c8") == "C0:47:0E:23:72:C8"
    assert unknown.client_id_mac("ff:0:1:2:3:4:5:6:7:8") is None  # DUID
    assert unknown.client_id_mac("1:ff:ff:ff:ff:ff:ff") is None
    assert unknown.client_id_mac("3:c0:47:e:23:72:c8") is None


def test_parse_log_groups_and_orders() -> None:
    entries = [
        _discover("DHCP-2", "1:c0:47:e:23:72:c8", "13:44:04"),
        _entry("lease not found, no address to give from static-only pool"),
        _discover("DHCP-2", "1:aa:0:0:0:0:9", "13:44:06"),
        _entry("DHCP-2 received request id 1 from 0.0.0.0 '1:c0:47:e:23:72:c8'", "13:44:08"),
        _discover("DHCP-2", "1:bb:0:0:0:0:9", "13:44:09") | {"topics": "system,info"},
    ]
    seen = unknown.parse_log(entries)
    assert [(s.mac, s.count, s.last_seen) for s in seen] == [
        ("C0:47:0E:23:72:C8", 2, "13:44:08"),
        ("AA:00:00:00:00:09", 1, "13:44:06"),
    ]
    assert seen[0].server == "DHCP-2"


def test_find_unknown_skips_known_and_leased(db: Session, ros: FakeRouterOS) -> None:
    world: World = build_world(db, ros)
    service.create_host(db, ACTOR, world.host_data(mac="14:88:17:96:63:22"), world.probe)
    old = service.create_host(
        db, ACTOR, world.host_data(hostname="old-pc", mac="aa:00:00:00:00:07"), world.probe
    ).host
    service.archive_host(db, ACTOR, old.id)
    ros.data["/rest/log"] = [
        _discover("defconf", "1:14:88:17:96:63:22"),  # уже хост dBilling
        _discover("defconf", "1:aa:0:0:0:0:2"),  # має lease на роутері
        _discover("defconf", "1:aa:0:0:0:0:7"),  # хост в архіві
        _discover("other", "1:aa:0:0:0:0:8"),  # сервер не імпортовано в dBilling
        _discover("defconf", "1:c0:47:e:23:72:c8"),
    ]
    found = unknown.find_unknown(db, BOX, ros.factory)
    assert found.errors == []
    assert found.requests == 5
    assert [(c.mac, c.archived) for c in found.candidates] == [
        ("C0:47:0E:23:72:C8", ()),
        ("AA:00:00:00:00:07", ("old-pc",)),
    ]
    assert found.candidates[0].dhcp_server_id == world.dhcp.id


def test_find_unknown_router_down(db: Session, ros: FakeRouterOS) -> None:
    build_world(db, ros)
    ros.down = True
    found = unknown.find_unknown(db, BOX, ros.factory)
    assert found.candidates == []
    assert found.errors
    assert found.errors[0].startswith("R1: ")


def test_form_lists_and_picks_mac(client: TestClient, db: Session, ros: FakeRouterOS) -> None:
    world = build_world(db, ros)
    login_as(client, "ivan", "ivan-pass")
    token = csrf_from(client.get("/hosts/new").text)
    data = {"csrf_token": token, "hostname": "new-pc", "mac": "", "dhcp_server_id": ""}

    ros.data["/rest/log"] = []
    empty = client.post("/hosts/new", data={**data, "op": "macs"})
    assert empty.status_code == 200
    assert "немає запитів DHCP" in empty.text

    ros.data["/rest/log"] = [_discover("defconf", "1:c0:47:e:23:72:c8")]
    page = client.post("/hosts/new", data={**data, "op": "macs"})
    assert page.status_code == 200
    assert f'value="C0:47:0E:23:72:C8|{world.dhcp.id}"' in page.text
    assert 'value="new-pc"' in page.text  # введене не губиться

    picked = client.post(
        "/hosts/new", data={**data, "pick_mac": f"C0:47:0E:23:72:C8|{world.dhcp.id}"}
    )
    assert picked.status_code == 200
    assert 'name="mac" type="text" value="C0:47:0E:23:72:C8"' in picked.text
    assert f'<option value="{world.dhcp.id}" data-key="{world.router.id}" selected>' in picked.text
    assert "mac-picker" not in picked.text
