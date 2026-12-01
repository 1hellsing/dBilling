import os
import re
from collections.abc import Iterator
from datetime import datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from dbilling.auth.directory import DirectoryUnavailable, DirectoryUser, InvalidCredentials
from dbilling.auth.dn import normalize_dn
from dbilling.auth.passwords import hash_password
from dbilling.config import Settings
from dbilling.db import make_session_factory
from dbilling.models import Base, RoleMapping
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


@pytest.fixture
def client(
    web_settings: Settings, db_factory: sessionmaker[Session], directory: FakeDirectory
) -> TestClient:
    app = create_app(
        web_settings, session_factory=db_factory, health_probe=StubProbe(), directory=directory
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
