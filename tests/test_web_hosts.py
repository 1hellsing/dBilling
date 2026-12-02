import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from dbilling.hosts import service
from dbilling.models import Host
from tests.conftest import FakeRouterOS, csrf_from, login_as
from tests.hosts_world import ACTOR, World, build_world


@pytest.fixture
def world(db: Session, ros: FakeRouterOS) -> World:
    return build_world(db, ros)


def _host(db: Session, world: World, **overrides: str) -> Host:
    return service.create_host(db, ACTOR, world.host_data(**overrides), world.probe).host


def test_viewer_sees_hosts_but_cannot_change(client: TestClient, db: Session, world: World) -> None:
    h = _host(db, world)
    login_as(client, "olena", "olena-pass")
    page = client.get("/hosts")
    assert page.status_code == 200
    assert "buh-pc-01" in page.text
    assert "1.2.3.4" in page.text
    assert "Додати хост" not in page.text
    card = client.get(f"/hosts/{h.id}")
    assert card.status_code == 200
    assert "Петренко Олена Іванівна" in card.text
    assert "Додано хост" in card.text  # історія видна і переглядачу
    assert "Змінити" not in card.text
    token = csrf_from(card.text)
    assert client.get("/hosts/new").status_code == 403
    assert client.post(f"/hosts/{h.id}/disable", data={"csrf_token": token}).status_code == 403
    assert client.post("/hosts/new", data={"csrf_token": token}).status_code == 403


def test_admin_creates_host_via_form(client: TestClient, db: Session, world: World) -> None:
    login_as(client, "ivan", "ivan-pass")
    form = client.get("/hosts/new")
    assert form.status_code == 200
    # Єдиний DHCP-сервер обрано одразу.
    assert f'value="{world.dhcp.id}" data-key="{world.router.id}" selected' in form.text
    data = {"csrf_token": csrf_from(form.text), **world.host_data()}

    suggested = client.post("/hosts/new", data={**data, "op": "suggest"})
    assert suggested.status_code == 200
    assert "Вільний IP: 1.2.3.4" in suggested.text
    assert 'name="ip" type="text" value="1.2.3.4"' in suggested.text
    assert db.scalar(select(Host.id)) is None  # підбір нічого не зберігає

    bad = client.post("/hosts/new", data={**data, "mac": "12345"})
    assert bad.status_code == 400
    assert "MAC" in bad.text
    assert 'value="buh-pc-01"' in bad.text  # введене не губиться

    saved = client.post("/hosts/new", data=data)
    assert saved.status_code == 303
    h = db.scalar(select(Host))
    assert h is not None
    assert saved.headers["location"] == f"/hosts/{h.id}"
    card = client.get(saved.headers["location"]).text
    assert "1.2.3.4" in card
    assert "14:88:17:96:63:22" in card

    found = client.get("/hosts", params={"q": "1488.1796"})
    assert "buh-pc-01" in found.text
    assert "Знайдено: 1" in found.text


def test_router_down_notice_on_card(
    client: TestClient, db: Session, world: World, ros: FakeRouterOS
) -> None:
    login_as(client, "ivan", "ivan-pass")
    token = csrf_from(client.get("/hosts/new").text)
    ros.down = True
    saved = client.post("/hosts/new", data={"csrf_token": token, **world.host_data()})
    assert saved.status_code == 303
    assert saved.headers["location"].endswith("?n=unchecked")
    card = client.get(saved.headers["location"]).text
    assert "IP перевірено лише за базою" in card
    # Довільний текст через URL не показується — лише відомі коди.
    h = db.scalar(select(Host))
    assert h is not None
    assert "evil" not in client.get(f"/hosts/{h.id}?n=evil").text


def test_edit_enable_disable_archive(client: TestClient, db: Session, world: World) -> None:
    h = _host(db, world)
    login_as(client, "ivan", "ivan-pass")
    edit = client.get(f"/hosts/{h.id}/edit")
    assert edit.status_code == 200
    assert 'value="1.2.3.4"' in edit.text
    token = csrf_from(edit.text)
    data = {"csrf_token": token, **world.host_data(ip="1.2.3.4", hostname="buh-pc-77")}
    assert client.post(f"/hosts/{h.id}/edit", data=data).status_code == 303
    db.refresh(h)
    assert h.hostname == "buh-pc-77"

    assert client.post(f"/hosts/{h.id}/disable", data={"csrf_token": token}).status_code == 303
    db.refresh(h)
    assert not h.enabled
    card = client.get(f"/hosts/{h.id}").text
    assert "Хост вимкнено" in card
    assert "Увімкнути" in card

    assert client.post(f"/hosts/{h.id}/delete", data={"csrf_token": token}).status_code == 303
    assert "buh-pc-77" not in client.get("/hosts").text
    archived = client.get("/hosts", params={"state": "archived"}).text
    assert "buh-pc-77" in archived
    card = client.get(f"/hosts/{h.id}").text
    assert "Відновити з архіву" in card
    assert client.get(f"/hosts/{h.id}/edit").status_code == 303

    host_id = h.id
    assert client.post(f"/hosts/{host_id}/purge", data={"csrf_token": token}).status_code == 303
    db.expire_all()
    assert db.scalar(select(Host.id)) is None
    assert client.get(f"/hosts/{host_id}").headers["location"] == "/hosts"


def test_catalog_pages_show_host_usage(client: TestClient, db: Session, world: World) -> None:
    _host(db, world)
    login_as(client, "ivan", "ivan-pass")
    assert f'href="/hosts?tariff_id={world.tariff.id}">1</a>' in client.get("/tariffs").text
    assert (
        f'href="/hosts?room_id={world.room.id}">Хости кабінету: 1' in client.get("/locations").text
    )
    token = csrf_from(client.get("/tariffs").text)
    refused = client.post(f"/tariffs/{world.tariff.id}/delete", data={"csrf_token": token})
    assert refused.status_code == 400
    assert "прив&#39;язано хостів — 1" in refused.text
    refused = client.post(f"/routers/{world.router.id}/delete", data={"csrf_token": token})
    assert refused.status_code == 400
    assert "прив&#39;язано хостів" in refused.text


def test_hosts_list_sort_and_bad_params(client: TestClient, db: Session, world: World) -> None:
    _host(db, world)
    _host(db, world, hostname="aaa", mac="02:00:00:00:00:01", ip="1.2.3.100")
    login_as(client, "olena", "olena-pass")
    page = client.get("/hosts", params={"sort": "ip", "desc": "1"}).text
    assert page.index("aaa") < page.index("buh-pc-01")
    weird = client.get("/hosts", params={"sort": "x;drop", "room_id": "abc", "page": "-1"})
    assert weird.status_code == 200


def test_sync_buttons_and_router_records(
    client: TestClient, db: Session, world: World, ros: FakeRouterOS
) -> None:
    from dbilling.models import SyncJob
    from dbilling.sync.runner import sync_router
    from tests.hosts_world import BOX

    h = _host(db, world)
    ros.items("/ip/dhcp-server/lease").append(
        {
            ".id": "*U",
            "address": "1.2.3.99",
            "mac-address": h.mac,
            "server": "defconf",
            "comment": "Ubilling",
        }
    )
    login_as(client, "ivan", "ivan-pass")
    card = client.get(f"/hosts/{h.id}")
    token = csrf_from(card.text)
    assert "Записи на роутері" in card.text

    queued = client.post(f"/hosts/{h.id}/sync", data={"csrf_token": token})
    assert queued.headers["location"] == f"/hosts/{h.id}?n=sync_requested"
    assert db.scalar(select(SyncJob.reason).where(SyncJob.reason == "manual")) == "manual"

    from sqlalchemy.orm import sessionmaker

    factory = sessionmaker(bind=db.get_bind(), expire_on_commit=False)
    sync_router(factory, world.router.id, BOX, ros.factory)
    card = client.get(f"/hosts/{h.id}").text
    assert "Ubilling" in card  # причина помилки синхронізації

    records = client.get(f"/hosts/{h.id}/router").text
    assert "чужий" in records
    assert "1.2.3.99" in records

    page = client.get(f"/routers/{world.router.id}").text
    assert "з помилками" in page
    assert f"/hosts?router_id={world.router.id}&amp;sync=error" in page
    r = client.post(f"/routers/{world.router.id}/sync", data={"csrf_token": token})
    assert r.headers["location"] == f"/routers/{world.router.id}?queued=1"
    assert "поставлено в чергу" in client.get(r.headers["location"]).text
    assert "з помилками" in client.get("/").text


def test_viewer_cannot_request_sync(client: TestClient, db: Session, world: World) -> None:
    h = _host(db, world)
    login_as(client, "olena", "olena-pass")
    card = client.get(f"/hosts/{h.id}")
    assert "Синхронізувати" not in card.text
    token = csrf_from(card.text)
    assert client.post(f"/hosts/{h.id}/sync", data={"csrf_token": token}).status_code == 403
    assert client.get(f"/hosts/{h.id}/router").status_code == 200
