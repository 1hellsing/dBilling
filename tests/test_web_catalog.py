from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from dbilling.models import Building, DhcpServer, Floor, Isp, Room, Router, Tariff
from tests.conftest import FakeRouterOS, csrf_from, login_as


def _token(client: TestClient, path: str = "/") -> str:
    return csrf_from(client.get(path).text)


def test_viewer_reads_catalog_but_cannot_change(client: TestClient) -> None:
    login_as(client, "olena", "olena-pass")
    for path in ("/locations", "/tariffs", "/fields"):
        page = client.get(path)
        assert page.status_code == 200, path
        assert "Додати" not in page.text, path
    token = _token(client)
    assert (
        client.post("/locations/buildings", data={"csrf_token": token, "name": "X"}).status_code
        == 403
    )
    assert client.get("/tariffs/new").status_code == 403
    assert client.get("/routers").status_code == 403
    assert client.get("/settings").status_code == 403


def test_admin_builds_location_tree(client: TestClient, db: Session) -> None:
    login_as(client, "ivan", "ivan-pass")
    token = _token(client, "/locations")
    r = client.post(
        "/locations/buildings", data={"csrf_token": token, "name": "Головний", "address": "вул. 1"}
    )
    assert r.status_code == 303
    b = db.scalar(select(Building))
    assert b is not None
    r = client.post(
        "/locations/floors", data={"csrf_token": token, "building_id": str(b.id), "name": "2"}
    )
    assert r.headers["location"] == f"/locations#b{b.id}"
    f = db.scalar(select(Floor))
    assert f is not None
    client.post(
        "/locations/rooms", data={"csrf_token": token, "floor_id": str(f.id), "name": "201"}
    )
    assert db.scalar(select(Room.name)) == "201"

    dup = client.post(
        "/locations/rooms", data={"csrf_token": token, "floor_id": str(f.id), "name": "201"}
    )
    assert dup.status_code == 400
    assert "вже існує" in dup.text

    page = client.get("/locations").text
    assert "Головний" in page
    assert "201" in page
    assert 'data-confirm="Видалити будівлю' in page


def test_admin_creates_tariff_with_errors_shown(client: TestClient, db: Session) -> None:
    login_as(client, "ivan", "ivan-pass")
    token = _token(client, "/tariffs/new")
    bad = client.post(
        "/tariffs/new",
        data={
            "csrf_token": token,
            "name": "100",
            "rate_down": "x",
            "rate_up": "100M",
            "address_list_name": "100mb",
        },
    )
    assert bad.status_code == 400
    assert "некоректна швидкість" in bad.text
    assert 'value="100mb"' in bad.text  # введене не губиться
    ok = client.post(
        "/tariffs/new",
        data={
            "csrf_token": token,
            "name": "100 Мбіт",
            "rate_down": "100M",
            "rate_up": "50M",
            "address_list_name": "100mb",
            "priority": "8",
        },
    )
    assert ok.status_code == 303
    assert "50 Мбіт/с" in client.get("/tariffs").text
    t = db.scalar(select(Tariff))
    assert t is not None
    assert 'value="50M"' in client.get(f"/tariffs/{t.id}").text


def test_admin_router_flow(client: TestClient, db: Session, ros: FakeRouterOS) -> None:
    login_as(client, "ivan", "ivan-pass")
    token = _token(client, "/routers/new")
    created = client.post(
        "/routers/new",
        data={
            "csrf_token": token,
            "name": "core",
            "rest_url": "https://192.0.2.1",
            "username": "dbilling",
            "password": "pw",
            "verify_tls": "on",
            "enabled": "on",
            "queue_mode": "pcq",
            "allow_list_name": "ALLOW",
            "internal_list_name": "internal_networks",
            "mangle_anchor_comment": "dbl:anchor",
        },
    )
    assert created.status_code == 303
    router = db.scalar(select(Router))
    assert router is not None
    url = f"/routers/{router.id}"

    # Форма редагування не показує пароль.
    edit = client.get(f"{url}/edit").text
    assert 'name="password"' in edit
    assert "pw" not in edit.replace("password", "")

    checked = client.post(f"{url}/check", data={"csrf_token": token})
    assert checked.status_code == 200
    assert "RouterOS 7.16.2" in checked.text

    page = client.get(f"{url}/dhcp/import").text
    assert "defconf" in page
    assert "немає підмережі" in page
    key = "defconf|1.2.3.0/24"  # сервер|мережа: мереж у сервера може бути кілька
    assert f'name="range_{key}" value="1.2.3.1-1.2.3.254"' in page  # типово — уся підмережа
    bad = client.post(
        f"{url}/dhcp/import",
        data={"csrf_token": token, "names": [key], f"range_{key}": "1.2.3.10-1.2.4.5"},
    )
    assert bad.status_code == 400
    assert "в межах підмережі" in bad.text
    assert 'value="1.2.3.10-1.2.4.5"' in bad.text  # введене не губиться
    imported = client.post(
        f"{url}/dhcp/import",
        data={"csrf_token": token, "names": [key], f"range_{key}": " 1.2.3.10 - 1.2.3.200 "},
    )
    assert imported.status_code == 303
    dhcp = db.scalar(select(DhcpServer))
    assert dhcp is not None
    assert (dhcp.subnet, dhcp.alloc_start, dhcp.alloc_end) == (
        "1.2.3.0/24",
        "1.2.3.10",
        "1.2.3.200",
    )
    again = client.get(f"{url}/dhcp/import").text
    assert "вже додано" in again
    assert "1.2.3.10 – 1.2.3.200" in again

    isp_page = client.get(f"{url}/isp/new").text
    assert '<option value="ISP2"' in isp_page
    client.post(
        f"{url}/isp/new", data={"csrf_token": token, "name": "ISP2", "routing_table": "ISP2"}
    )
    assert db.scalar(select(Isp.routing_table)) == "ISP2"

    ros.down = True
    failed = client.post(f"{url}/check", data={"csrf_token": token})
    assert failed.status_code == 502
    assert "Не вдалося підключитися" in failed.text
    # ISP можна додати і без зв'язку з роутером — назву таблиці вводять вручну.
    offline = client.get(f"{url}/isp/new").text
    assert "введіть назву вручну" in offline
