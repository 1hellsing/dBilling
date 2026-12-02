from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from dbilling.auth.service import SESSION_COOKIE, past_sessions
from dbilling.config import Settings
from dbilling.models import AuditEvent, RoleMapping, UserSession
from dbilling.web.app import create_app
from tests.conftest import (
    ADMIN_GROUP,
    LOCAL_ADMIN_PASSWORD,
    FakeDirectory,
    StubProbe,
    csrf_from,
    login_as,
)


def _actions(db: Session) -> list[str]:
    return [e.action for e in db.scalars(select(AuditEvent).order_by(AuditEvent.id))]


def test_anonymous_redirected_to_login_with_next(client: TestClient) -> None:
    response = client.get("/settings/roles")
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=%2Fsettings%2Froles"
    # Корінь — без next.
    assert client.get("/").headers["location"] == "/login"


def test_login_success_sets_secure_cookie_and_redirects_to_next(client: TestClient) -> None:
    page = client.get("/login")
    response = client.post(
        "/login",
        data={
            "username": "CORP\\ivan",
            "password": "ivan-pass",
            "csrf_token": csrf_from(page.text),
            "next": "/settings/roles",
        },
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/settings/roles"
    cookie = next(
        h for h in response.headers.get_list("set-cookie") if h.startswith(SESSION_COOKIE)
    )
    assert "HttpOnly" in cookie
    assert "Secure" in cookie
    assert "Max-Age=43200" in cookie

    page = client.get("/")
    assert page.status_code == 200
    assert "Іван Адмінович" in page.text
    assert page.headers["cache-control"] == "no-store"


def test_login_rejects_open_redirect(client: TestClient) -> None:
    page = client.get("/login")
    response = client.post(
        "/login",
        data={
            "username": "ivan",
            "password": "ivan-pass",
            "csrf_token": csrf_from(page.text),
            "next": "//evil.example/",
        },
    )
    assert response.headers["location"] == "/"


def test_login_without_csrf_cookie_rejected(client: TestClient) -> None:
    response = client.post(
        "/login", data={"username": "ivan", "password": "ivan-pass", "csrf_token": "x"}
    )
    assert response.status_code == 400
    assert SESSION_COOKIE not in response.cookies


def test_wrong_password_shows_error(client: TestClient) -> None:
    assert login_as(client, "ivan", "wrong") == 401
    assert client.get("/").status_code == 303


def test_user_without_role_denied(client: TestClient) -> None:
    page = client.get("/login")
    response = client.post(
        "/login",
        data={"username": "petro", "password": "petro-pass", "csrf_token": csrf_from(page.text)},
    )
    assert response.status_code == 403
    assert "не входить до жодної групи" in response.text


def test_directory_unavailable_message(client: TestClient, directory: FakeDirectory) -> None:
    directory.unavailable = True
    assert login_as(client, "ivan", "ivan-pass") == 503


def test_local_admin_login_works_without_directory(
    client: TestClient, directory: FakeDirectory
) -> None:
    directory.unavailable = True
    assert login_as(client, "dbilling-admin", LOCAL_ADMIN_PASSWORD) == 303
    assert client.get("/settings/roles").status_code == 200
    assert directory.calls == 0


def test_viewer_cannot_open_admin_pages(client: TestClient) -> None:
    login_as(client, "olena", "olena-pass")
    assert client.get("/settings/roles").status_code == 403
    assert client.get("/settings/sessions").status_code == 403
    html = client.get("/").text
    assert "/settings/roles" not in html


def test_logout_requires_csrf_and_revokes_session(client: TestClient, db: Session) -> None:
    login_as(client, "ivan", "ivan-pass")
    assert client.post("/logout", data={"csrf_token": "bad"}).status_code == 403
    token = csrf_from(client.get("/").text)
    response = client.post("/logout", data={"csrf_token": token})
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    sess = db.scalar(select(UserSession))
    assert sess is not None
    assert sess.revoked_reason == "logout"
    assert "auth.logout" in _actions(db)


def test_cross_origin_post_rejected(client: TestClient) -> None:
    login_as(client, "ivan", "ivan-pass")
    token = csrf_from(client.get("/").text)
    response = client.post(
        "/logout", data={"csrf_token": token}, headers={"Origin": "https://evil.example"}
    )
    assert response.status_code == 403
    same = client.post(
        "/logout", data={"csrf_token": token}, headers={"Origin": "https://testserver"}
    )
    assert same.status_code == 303


def test_expired_session_redirects_with_reason(client: TestClient, db: Session) -> None:
    login_as(client, "ivan", "ivan-pass")
    sess = db.scalar(select(UserSession))
    assert sess is not None
    sess.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    db.commit()
    response = client.get("/settings/roles")
    assert response.status_code == 303
    assert "reason=expired" in response.headers["location"]
    assert "Сесія завершилась" in client.get(response.headers["location"]).text
    assert "auth.session_expired" in _actions(db)


def test_admin_manages_role_mappings(client: TestClient, db: Session) -> None:
    login_as(client, "ivan", "ivan-pass")
    token = csrf_from(client.get("/settings/roles").text)

    missing = client.post(
        "/settings/roles",
        data={"group_dn": "CN=Nope,DC=corp,DC=local", "role": "viewer", "csrf_token": token},
    )
    assert missing.status_code == 400
    assert "не знайдено" in missing.text

    duplicate = client.post(
        "/settings/roles",
        data={"group_dn": ADMIN_GROUP.lower(), "role": "viewer", "csrf_token": token},
    )
    assert duplicate.status_code == 400

    mapping = db.scalar(select(RoleMapping).where(RoleMapping.role == "viewer"))
    assert mapping is not None
    mapping_id = mapping.id
    deleted = client.post(f"/settings/roles/{mapping_id}/delete", data={"csrf_token": token})
    assert deleted.status_code == 303
    db.expire_all()
    assert db.get(RoleMapping, mapping_id) is None
    assert "role_mapping.delete" in _actions(db)


def test_admin_revokes_other_session(
    client: TestClient,
    db_factory: sessionmaker[Session],
    directory: FakeDirectory,
    web_settings: Settings,
) -> None:
    other = TestClient(
        create_app(
            web_settings,
            session_factory=db_factory,
            health_probe=StubProbe(),
            directory=directory,
        ),
        base_url="https://testserver",
        follow_redirects=False,
    )
    login_as(other, "olena", "olena-pass")
    assert other.get("/").status_code == 200

    login_as(client, "ivan", "ivan-pass")
    page = client.get("/settings/sessions")
    assert "Олена Переглядач" in page.text
    with db_factory() as db:
        olena = db.scalar(select(UserSession).where(UserSession.username == "olena"))
        assert olena is not None
        olena_id = olena.id
    response = client.post(
        f"/settings/sessions/{olena_id}/revoke", data={"csrf_token": csrf_from(page.text)}
    )
    assert response.status_code == 303
    assert other.get("/").status_code == 303

    # Завершена сесія — у «Минулих», активною лишається лише своя.
    page = client.get("/settings/sessions")
    active, past = page.text.split("<h2>Минулі</h2>")
    assert "Олена Переглядач" not in active
    assert "Олена Переглядач" in past
    assert "завершено адміністратором" in past
    assert "ivan" in past.split("завершено адміністратором")[1][:200]

    # Сесія, у якої минув час (без явного завершення), теж минула.
    with db_factory() as db:
        mine = db.scalar(select(UserSession).where(UserSession.username == "ivan"))
        assert mine is not None
        later = mine.expires_at + timedelta(minutes=1)
        found = past_sessions(db, now=later)
        assert found.total == 2
        assert {x.username for x in found.sessions} == {"ivan", "olena"}
