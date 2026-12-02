import os
import re
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from dbilling.auth.directory import DirectoryUnavailable, DirectoryUser, InvalidCredentials
from dbilling.auth.dn import normalize_dn
from dbilling.auth.passwords import hash_password
from dbilling.config import Settings
from dbilling.db import make_session_factory
from dbilling.models import Base, RoleMapping
from dbilling.routeros.client import RouterConnection, RouterOsClient
from dbilling.web.app import create_app

TEST_SECRET = "x" * 32

ADMIN_GROUP = "CN=dBilling-Admins,OU=Groups,DC=corp,DC=local"
VIEWER_GROUP = "CN=dBilling-Viewers,OU=Groups,DC=corp,DC=local"
LOCAL_ADMIN_PASSWORD = "break-glass-password-123"


def make_settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"db_password": "test", "secret_key": TEST_SECRET}
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


@pytest.fixture
def settings() -> Settings:
    return make_settings()


class StubProbe:
    def __init__(self, db_ok: bool = True, last_beat: datetime | None = None) -> None:
        self.db_ok = db_ok
        self.last_beat = last_beat

    def database_ok(self) -> bool:
        return self.db_ok

    def worker_last_beat(self) -> datetime | None:
        return self.last_beat


class FakeDirectory:
    """Каталог у пам'яті: login → (пароль, користувач)."""

    def __init__(self) -> None:
        self.users: dict[str, tuple[str, DirectoryUser]] = {}
        self.groups: set[str] = {normalize_dn(ADMIN_GROUP), normalize_dn(VIEWER_GROUP)}
        self.unavailable = False
        self.calls = 0

    def add_user(self, login: str, password: str, *groups: str, display: str = "") -> None:
        self.users[login.lower()] = (
            password,
            DirectoryUser(
                username=login,
                display_name=display or login,
                dn=f"CN={login},OU=Users,DC=corp,DC=local",
                groups=frozenset(normalize_dn(g) for g in groups),
            ),
        )

    def authenticate(self, login: str, password: str) -> DirectoryUser:
        self.calls += 1
        if self.unavailable:
            raise DirectoryUnavailable("недоступний")
        entry = self.users.get(login.lower())
        if entry is None or entry[0] != password:
            raise InvalidCredentials("невірно")
        return entry[1]

    def group_exists(self, dn: str) -> bool:
        if self.unavailable:
            raise DirectoryUnavailable("недоступний")
        return normalize_dn(dn) in self.groups


@pytest.fixture
def db_factory() -> sessionmaker[Session]:
    engine = create_engine(
        "sqlite+pysqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_conn: Any, _record: Any) -> None:
        # Як у PostgreSQL: зовнішні ключі й ON DELETE CASCADE працюють.
        dbapi_conn.execute("PRAGMA foreign_keys=ON")

    Base.metadata.create_all(engine)
    return make_session_factory(engine)


@pytest.fixture
def db(db_factory: sessionmaker[Session]) -> Iterator[Session]:
    with db_factory() as session:
        yield session


def add_mapping(db: Session, group_dn: str, role: str) -> None:
    from datetime import UTC

    db.add(
        RoleMapping(
            group_dn=group_dn,
            group_dn_norm=normalize_dn(group_dn),
            role=role,
            created_at=datetime.now(UTC),
            created_by="test",
        )
    )
    db.commit()


@pytest.fixture
def directory(db: Session) -> FakeDirectory:
    add_mapping(db, ADMIN_GROUP, "admin")
    add_mapping(db, VIEWER_GROUP, "viewer")
    d = FakeDirectory()
    d.add_user("ivan", "ivan-pass", ADMIN_GROUP, display="Іван Адмінович")
    d.add_user("olena", "olena-pass", VIEWER_GROUP, display="Олена Переглядач")
    d.add_user("petro", "petro-pass", "CN=Other,DC=corp,DC=local")
    return d


@pytest.fixture
def web_settings() -> Settings:
    return make_settings(local_admin_password_hash=hash_password(LOCAL_ADMIN_PASSWORD))


class FakeRouterOS:
    """REST API RouterOS у пам'яті (httpx.MockTransport)."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {
            "/rest/system/resource": {
                "version": "7.16.2 (stable)",
                "board-name": "CCR2004",
                "uptime": "10d",
            },
            "/rest/system/identity": {"name": "core-router"},
            "/rest/ip/dhcp-server": [
                {
                    ".id": "*1",
                    "name": "defconf",
                    "interface": "bridge",
                    "address-pool": "dhcp",
                    "disabled": "false",
                },
                {
                    ".id": "*2",
                    "name": "guests",
                    "interface": "vlan20",
                    "address-pool": "nopool",
                    "disabled": "true",
                },
            ],
            "/rest/ip/pool": [{"name": "dhcp", "ranges": "1.2.3.150-1.2.3.250"}],
            "/rest/ip/dhcp-server/network": [{"address": "1.2.3.0/24", "gateway": "1.2.3.1"}],
            "/rest/routing/table": [{"name": "main"}, {"name": "ISP2"}, {"name": "ISP1"}],
            # Чужі (не dBilling) записи: .1 — шлюз, .2 — інший ПК, .3 — лише в address-list.
            "/rest/ip/dhcp-server/lease": [
                {"address": "1.2.3.2", "mac-address": "aa:00:00:00:00:02", "server": "defconf"},
            ],
            "/rest/ip/arp": [
                {"address": "1.2.3.1", "mac-address": "AA:00:00:00:00:01", "interface": "bridge"},
                {"address": "1.2.3.2", "mac-address": "AA:00:00:00:00:02", "interface": "bridge"},
            ],
            "/rest/ip/firewall/address-list": [
                {"list": "internal_networks", "address": "1.2.3.0/24"},
                {"list": "ALLOW", "address": "1.2.3.3"},
                {"list": "blocked", "address": "example.com"},
            ],
        }
        self.down = False
        self.status = 200
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self._handle)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": self.status, "message": "fail"})
        if request.url.path not in self.data:
            return httpx.Response(400, json={"error": 400, "message": "no such command"})
        return httpx.Response(200, json=self.data[request.url.path])

    def factory(self, conn: RouterConnection) -> RouterOsClient:
        return RouterOsClient(conn, transport=self.transport)


@pytest.fixture
def ros() -> FakeRouterOS:
    return FakeRouterOS()


@pytest.fixture
def client(
    web_settings: Settings,
    db_factory: sessionmaker[Session],
    directory: FakeDirectory,
    ros: FakeRouterOS,
) -> TestClient:
    app = create_app(
        web_settings,
        session_factory=db_factory,
        health_probe=StubProbe(),
        directory=directory,
        router_client_factory=ros.factory,
    )
    return TestClient(app, base_url="https://testserver", follow_redirects=False)


_CSRF_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


def csrf_from(html: str) -> str:
    match = _CSRF_RE.search(html)
    assert match, "у сторінці немає csrf_token"
    return match.group(1)


def login_as(client: TestClient, username: str, password: str, next_url: str = "/") -> int:
    page = client.get("/login")
    response = client.post(
        "/login",
        data={
            "username": username,
            "password": password,
            "csrf_token": csrf_from(page.text),
            "next": next_url,
        },
    )
    code: int = response.status_code
    return code


@pytest.fixture
def pg_url() -> str:
    """URL тестової PostgreSQL. БД буде очищено! Без змінної тест пропускається."""
    url = os.environ.get("DBL_TEST_DATABASE_URL")
    if not url:
        pytest.skip("DBL_TEST_DATABASE_URL не задано")
    database = make_url(url).database or ""
    assert "test" in database, "ім'я тестової БД має містити 'test'"
    return url
