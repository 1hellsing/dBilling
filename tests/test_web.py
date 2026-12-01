from datetime import UTC, datetime

from fastapi.testclient import TestClient

from dbilling.config import Settings
from dbilling.web.app import create_app
from tests.conftest import StubProbe


def _client(settings: Settings, probe: StubProbe) -> TestClient:
    return TestClient(create_app(settings, health_probe=probe))


def test_healthz_ok(settings: Settings) -> None:
    probe = StubProbe(last_beat=datetime.now(UTC))
    response = _client(settings, probe).get("/healthz")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["database"] == "ok"
    assert body["worker"] == "ok"


def test_healthz_503_when_database_down(settings: Settings) -> None:
    response = _client(settings, StubProbe(db_ok=False)).get("/healthz")
    assert response.status_code == 503
    assert response.json()["database"] == "fail"


def test_healthz_200_when_worker_missing(settings: Settings) -> None:
    # Відсутній worker не повинен перезапускати веб (healthcheck контейнера app).
    response = _client(settings, StubProbe(last_beat=None)).get("/healthz")
    assert response.status_code == 200
    assert response.json()["status"] == "degraded"


def test_index_renders_status(settings: Settings) -> None:
    probe = StubProbe(last_beat=datetime(2026, 12, 1, 10, 0, tzinfo=UTC))
    response = _client(settings, probe).get("/")
    assert response.status_code == 200
    assert "Стан системи" in response.text
    # 10:00 UTC = 12:00 за Києвом (зимовий час).
    assert "01.12.2026 12:00:00" in response.text


def test_stylesheet_link_is_root_relative(settings: Settings) -> None:
    # За nginx абсолютне http://-посилання блокується як mixed content на HTTPS-сторінці.
    client = _client(settings, StubProbe())
    html = client.get("/", headers={"Host": "dbilling.example:8443"}).text
    assert 'href="/static/css/app.css?v=' in html
    assert "http://" not in html


def test_static_css_served(settings: Settings) -> None:
    response = _client(settings, StubProbe()).get("/static/css/app.css")
    assert response.status_code == 200


def test_api_docs_disabled(settings: Settings) -> None:
    client = _client(settings, StubProbe())
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
