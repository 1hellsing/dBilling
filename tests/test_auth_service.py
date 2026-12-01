from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from dbilling.auth import roles, service
from dbilling.auth.passwords import hash_password
from dbilling.auth.service import LoginError, SessionExpired, SessionInvalid
from dbilling.config import Settings
from dbilling.models import AuditEvent, UserSession
from tests.conftest import ADMIN_GROUP, VIEWER_GROUP, FakeDirectory, make_settings

NOW = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


def _login(
    db: Session,
    directory: FakeDirectory,
    username: str,
    password: str,
    *,
    settings: Settings | None = None,
    ip: str = "10.0.0.5",
    now: datetime = NOW,
) -> service.LoginOutcome:
    return service.login(
        db,
        settings=settings or make_settings(),
        directory=directory,
        username=username,
        password=password,
        ip=ip,
        user_agent="pytest",
        now=now,
    )


def _audit(db: Session) -> list[AuditEvent]:
    return list(db.scalars(select(AuditEvent).order_by(AuditEvent.id)))


def test_ldap_admin_login_creates_hashed_session(db: Session, directory: FakeDirectory) -> None:
    outcome = _login(db, directory, "ivan", "ivan-pass")
    assert outcome.ok
    assert outcome.token is not None
    sess = db.get(UserSession, service.hash_token(outcome.token))
    assert sess is not None
    assert sess.id != outcome.token
    assert sess.role == "admin"
    assert sess.auth_source == "ldap"
    assert sess.expires_at == NOW + timedelta(hours=12)
    events = _audit(db)
    assert [e.action for e in events] == ["auth.login"]
    assert events[0].actor == "ivan"
    assert events[0].actor_ip == "10.0.0.5"


def test_admin_role_wins_over_viewer(db: Session, directory: FakeDirectory) -> None:
    directory.add_user("both", "p", VIEWER_GROUP, ADMIN_GROUP)
    outcome = _login(db, directory, "both", "p")
    assert outcome.session is not None
    assert outcome.session.role == "admin"


@pytest.mark.parametrize(
    ("username", "password", "error"),
    [
        ("ivan", "wrong", LoginError.INVALID),
        ("nobody", "x", LoginError.INVALID),
        ("petro", "petro-pass", LoginError.NO_ROLE),
        ("ivan", "", LoginError.INVALID),
        ("   ", "x", LoginError.INVALID),
    ],
)
def test_login_failures_are_audited(
    db: Session, directory: FakeDirectory, username: str, password: str, error: LoginError
) -> None:
    outcome = _login(db, directory, username, password)
    assert outcome.error == error
    assert outcome.token is None
    events = _audit(db)
    assert [e.action for e in events] == ["auth.login_failed"]
    assert events[0].result == "error"
    assert events[0].details == {"reason": error.value}
    assert db.scalar(select(UserSession)) is None


def test_empty_password_never_reaches_directory(db: Session, directory: FakeDirectory) -> None:
    _login(db, directory, "ivan", "")
    assert directory.calls == 0


def test_directory_unavailable(db: Session, directory: FakeDirectory) -> None:
    directory.unavailable = True
    assert _login(db, directory, "ivan", "ivan-pass").error == LoginError.UNAVAILABLE


def test_rate_limit_per_user_and_ip(db: Session, directory: FakeDirectory) -> None:
    for i in range(5):
        _login(db, directory, "ivan", "wrong", now=NOW + timedelta(seconds=i))
    blocked = _login(db, directory, "IVAN", "ivan-pass", now=NOW + timedelta(minutes=1))
    assert blocked.error == LoginError.RATE_LIMITED
    # З іншої адреси той самий користувач входить.
    other_ip = _login(db, directory, "ivan", "ivan-pass", ip="10.0.0.9", now=NOW)
    assert other_ip.ok
    # Після вікна (15 хв) блокування знімається.
    later = _login(db, directory, "ivan", "ivan-pass", now=NOW + timedelta(minutes=20))
    assert later.ok


def test_rate_limit_per_ip(db: Session, directory: FakeDirectory) -> None:
    settings = make_settings(login_max_failures_ip=3)
    for name in ("a", "b", "c"):
        _login(db, directory, name, "wrong", settings=settings)
    assert _login(db, directory, "ivan", "ivan-pass", settings=settings).error == (
        LoginError.RATE_LIMITED
    )


def test_local_admin(db: Session, directory: FakeDirectory) -> None:
    settings = make_settings(local_admin_password_hash=hash_password("local-secret-123"))
    ok = _login(db, directory, "DBilling-Admin", "local-secret-123", settings=settings)
    assert ok.session is not None
    assert ok.session.auth_source == "local"
    assert ok.session.role == "admin"
    bad = _login(db, directory, "dbilling-admin", "nope", settings=settings)
    assert bad.error == LoginError.INVALID
    assert directory.calls == 0


def test_local_admin_disabled_without_hash(db: Session, directory: FakeDirectory) -> None:
    outcome = _login(db, directory, "dbilling-admin", "anything")
    assert outcome.error == LoginError.INVALID
    assert directory.calls == 1


def test_session_expiry_is_absolute(db: Session, directory: FakeDirectory) -> None:
    outcome = _login(db, directory, "ivan", "ivan-pass")
    assert outcome.token is not None
    # Активність не продовжує сесію.
    service.load_session(db, outcome.token, now=NOW + timedelta(hours=11, minutes=59))
    with pytest.raises(SessionExpired):
        service.load_session(db, outcome.token, now=NOW + timedelta(hours=12))
    sess = db.get(UserSession, service.hash_token(outcome.token))
    assert sess is not None
    assert sess.revoked_reason == "expired"
    with pytest.raises(SessionInvalid):
        service.load_session(db, outcome.token, now=NOW + timedelta(hours=12, seconds=1))
    assert _audit(db)[-1].action == "auth.session_expired"


def test_unknown_token_invalid(db: Session) -> None:
    with pytest.raises(SessionInvalid):
        service.load_session(db, "nope", now=NOW)
    with pytest.raises(SessionInvalid):
        service.load_session(db, "", now=NOW)


def test_check_csrf(db: Session, directory: FakeDirectory) -> None:
    outcome = _login(db, directory, "ivan", "ivan-pass")
    assert outcome.session is not None
    assert service.check_csrf(outcome.session, outcome.session.csrf_token)
    assert not service.check_csrf(outcome.session, "x")
    assert not service.check_csrf(outcome.session, None)


def test_role_mapping_validation(db: Session, directory: FakeDirectory) -> None:
    def add(group_dn: str, role: str) -> None:
        roles.add_mapping(
            db,
            group_dn=group_dn,
            role=role,
            actor="ivan",
            actor_role="admin",
            actor_ip=None,
            directory=directory,
        )

    with pytest.raises(roles.RoleMappingError, match="вже задано"):
        add(" cn=dbilling-admins, ou=Groups,dc=corp,dc=local ", "viewer")
    with pytest.raises(roles.RoleMappingError, match="некоректний DN"):
        add("not a dn", "viewer")
    with pytest.raises(roles.RoleMappingError, match="невідома роль"):
        add(ADMIN_GROUP, "root")
    with pytest.raises(roles.RoleMappingError, match="не знайдено"):
        add("CN=X,DC=corp,DC=local", "viewer")


def test_resolve_role(db: Session, directory: FakeDirectory) -> None:
    from dbilling.auth.dn import normalize_dn

    assert roles.resolve_role(db, {normalize_dn(VIEWER_GROUP)}) == "viewer"
    assert roles.resolve_role(db, {normalize_dn(VIEWER_GROUP), normalize_dn(ADMIN_GROUP)}) == (
        "admin"
    )
    assert roles.resolve_role(db, set()) is None
