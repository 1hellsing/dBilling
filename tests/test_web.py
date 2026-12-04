from datetime import UTC, datetime

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from dbilling.config import Settings
from dbilling.web.app import create_app
from tests.conftest import FakeDirectory, StubProbe, login_as


def _client(settings: Settings, db_factory: sessionmaker[Session], probe: StubProbe) -> TestClient:
    app = create_app(
        settings, session_factory=db_factory, health_probe=probe, directory=FakeDirectory()
    )
    return TestClient(app, base_url="https://testserver", follow_redirects=False)


def test_healthz_ok(settings: Settings, db_factory: sessionmaker[Session]) -> None:
    probe = StubProbe(last_beat=datetime.now(UTC))
    response = _client(settings, db_factory, probe).get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body == {**body, "status": "ok", "database": "ok", "worker": "ok"}


def test_healthz_503_when_database_down(
    settings: Settings, db_factory: sessionmaker[Session]
) -> None:
    response = _client(settings, db_factory, StubProbe(db_ok=False)).get("/healthz")
    assert response.status_code == 503
    assert response.json()["database"] == "fail"


def test_healthz_200_when_worker_missing(
    settings: Settings, db_factory: sessionmaker[Session]
) -> None:
    # Відсутній worker не повинен перезапускати веб (healthcheck контейнера app).
    response = _client(settings, db_factory, StubProbe(last_beat=None)).get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "degraded"


def test_index_renders_status_for_logged_in_user(client: TestClient) -> None:
    assert login_as(client, "olena", "olena-pass") == 303
    response = client.get("/")
    assert response.status_code == 200
    assert "Стан системи" in response.text
    assert "Олена Переглядач" in response.text


def test_stylesheet_link_is_root_relative(client: TestClient) -> None:
    # За nginx абсолютне http://-посилання блокується як mixed content на HTTPS-сторінці.
    html = client.get("/login", headers={"Host": "dbilling.example:8443"}).text
    assert 'href="/static/css/app.css?v=' in html
    assert "http://" not in html


def test_static_css_served(client: TestClient) -> None:
    assert client.get("/static/css/app.css").status_code == 200


def test_favicon(client: TestClient) -> None:
    html = client.get("/login").text
    assert 'rel="icon" href="/static/img/favicon.ico?v=' in html
    assert 'rel="apple-touch-icon" href="/static/img/apple-touch-icon.png?v=' in html
    for path in ("/favicon.ico", "/static/img/icon-192.png", "/static/img/apple-touch-icon.png"):
        r = client.get(path)  # без входу: іконка потрібна і на сторінці логіну
        assert r.status_code == 200, path
        assert r.headers["content-type"].startswith("image/"), path
        assert "no-store" not in r.headers.get("cache-control", ""), path


def test_api_docs_disabled(client: TestClient) -> None:
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
