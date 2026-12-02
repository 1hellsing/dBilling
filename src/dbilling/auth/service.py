"""Вхід, сесії, вихід."""

import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from dbilling import audit
from dbilling.auth.directory import (
    Directory,
    DirectoryUnavailable,
    InvalidCredentials,
    UnconfiguredDirectory,
)
from dbilling.auth.dn import normalize_login
from dbilling.auth.ldap import LdapConfig, LdapDirectory
from dbilling.auth.passwords import verify_password
from dbilling.auth.roles import resolve_role
from dbilling.config import Settings
from dbilling.models import ROLE_ADMIN, AuditEvent, UserSession

log = logging.getLogger(__name__)

SESSION_COOKIE = "dbl_session"
LAST_SEEN_UPDATE_SEC = 60
AUTH_LOCAL = "local"
AUTH_LDAP = "ldap"


class LoginError(StrEnum):
    INVALID = "invalid_credentials"
    NO_ROLE = "no_role"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "directory_unavailable"


@dataclass(frozen=True)
class LoginOutcome:
    error: LoginError | None = None
    token: str | None = None
    session: UserSession | None = None

    @property
    def ok(self) -> bool:
        return self.error is None


class SessionInvalid(Exception):
    """Сесії немає або її відкликано."""


class SessionExpired(Exception):
    """Минув максимальний строк сесії."""


def build_directory(settings: Settings) -> Directory:
    if not settings.ldap_configured:
        log.warning("LDAP не налаштовано: вхід доступний лише break-glass адміну")
        return UnconfiguredDirectory()
    return LdapDirectory(
        LdapConfig(
            servers=settings.ldap_server_list,
            base_dn=settings.ldap_base_dn,
            group_base_dn=settings.ldap_group_base_dn,
            bind_dn=settings.ldap_bind_dn,
            bind_password=settings.ldap_bind_password.get_secret_value(),
            ca_file=settings.ldap_ca_file,
            timeout_sec=settings.ldap_timeout_sec,
        )
    )


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _is_rate_limited(
    db: Session, settings: Settings, login: str, ip: str | None, now: datetime
) -> bool:
    since = now - timedelta(minutes=settings.login_window_min)
    base = (
        select(func.count())
        .select_from(AuditEvent)
        .where(AuditEvent.action == "auth.login_failed", AuditEvent.ts >= since)
    )
    if ip is not None:
        per_ip = db.scalar(base.where(AuditEvent.actor_ip == ip)) or 0
        if per_ip >= settings.login_max_failures_ip:
            return True
    ip_cond = AuditEvent.actor_ip.is_(None) if ip is None else AuditEvent.actor_ip == ip
    per_user_ip = db.scalar(base.where(func.lower(AuditEvent.actor) == login.lower(), ip_cond))
    return (per_user_ip or 0) >= settings.login_max_failures_user_ip


def _fail(
    db: Session, login: str, ip: str | None, error: LoginError, now: datetime, detail: str = ""
) -> LoginOutcome:
    details: dict[str, str] = {"reason": error.value}
    if detail:
        details["detail"] = detail[:500]
    audit.record(
        db,
        actor=login or "(порожньо)",
        actor_ip=ip,
        action="auth.login_failed",
        details=details,
        result="error",
        now=now,
    )
    db.commit()
    return LoginOutcome(error=error)


def login(
    db: Session,
    *,
    settings: Settings,
    directory: Directory,
    username: str,
    password: str,
    ip: str | None,
    user_agent: str | None,
    now: datetime | None = None,
) -> LoginOutcome:
    now = now or datetime.now(UTC)
    login_name = normalize_login(username)[:255]

    if not login_name or not password:
        return _fail(db, login_name, ip, LoginError.INVALID, now)
    if _is_rate_limited(db, settings, login_name, ip, now):
        return _fail(db, login_name, ip, LoginError.RATE_LIMITED, now)

    if settings.local_admin_enabled and login_name.lower() == settings.local_admin_username.lower():
        if not verify_password(password, settings.local_admin_password_hash.get_secret_value()):
            return _fail(db, login_name, ip, LoginError.INVALID, now, "local")
        username_out = settings.local_admin_username
        display_name = "Локальний адміністратор"
        role = ROLE_ADMIN
        source = AUTH_LOCAL
    else:
        try:
            user = directory.authenticate(login_name, password)
        except InvalidCredentials:
            return _fail(db, login_name, ip, LoginError.INVALID, now)
        except DirectoryUnavailable as exc:
            log.error("AD недоступний під час входу", extra={"ctx": {"error": str(exc)}})
            return _fail(db, login_name, ip, LoginError.UNAVAILABLE, now, str(exc))
        maybe_role = resolve_role(db, user.groups)
        if maybe_role is None:
            return _fail(db, user.username, ip, LoginError.NO_ROLE, now)
        username_out, display_name, role, source = (
            user.username,
            user.display_name,
            maybe_role,
            AUTH_LDAP,
        )

    token = secrets.token_urlsafe(32)
    sess = UserSession(
        id=hash_token(token),
        username=username_out,
        display_name=display_name[:255],
        role=role,
        auth_source=source,
        csrf_token=secrets.token_urlsafe(32),
        ip=ip,
        user_agent=(user_agent or "")[:512] or None,
        created_at=now,
        expires_at=now + timedelta(hours=settings.session_lifetime_hours),
        last_seen_at=now,
    )
    db.add(sess)
    audit.record(
        db,
        actor=username_out,
        actor_role=role,
        actor_ip=ip,
        action="auth.login",
        details={"source": source},
        now=now,
    )
    db.commit()
    return LoginOutcome(token=token, session=sess)


def load_session(db: Session, token: str, now: datetime | None = None) -> UserSession:
    now = now or datetime.now(UTC)
    sess = db.get(UserSession, hash_token(token)) if token else None
    if sess is None or sess.revoked_at is not None:
        raise SessionInvalid
    if now >= sess.expires_at:
        sess.revoked_at = now
        sess.revoked_reason = "expired"
        audit.record(
            db,
            actor=sess.username,
            actor_role=sess.role,
            actor_ip=sess.ip,
            action="auth.session_expired",
            now=now,
        )
        db.commit()
        raise SessionExpired
    if (now - sess.last_seen_at).total_seconds() >= LAST_SEEN_UPDATE_SEC:
        sess.last_seen_at = now
        db.commit()
    return sess


def check_csrf(sess: UserSession, token: str | None) -> bool:
    return bool(token) and hmac.compare_digest(sess.csrf_token, token or "")


def logout(db: Session, sess: UserSession, ip: str | None, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    sess.revoked_at = now
    sess.revoked_reason = "logout"
    audit.record(
        db, actor=sess.username, actor_role=sess.role, actor_ip=ip, action="auth.logout", now=now
    )
    db.commit()


def active_sessions(db: Session, now: datetime | None = None) -> list[UserSession]:
    now = now or datetime.now(UTC)
    stmt = (
        select(UserSession)
        .where(UserSession.revoked_at.is_(None), UserSession.expires_at > now)
        .order_by(UserSession.created_at.desc())
    )
    return list(db.scalars(stmt))


PAST_PAGE_SIZE = 50


@dataclass(frozen=True)
class PastSessions:
    sessions: list[UserSession]
    total: int
    page: int
    pages: int


def past_sessions(db: Session, page: int = 1, now: datetime | None = None) -> PastSessions:
    """Завершені сесії (вихід, завершення адміністратором, закінчився час) — новіші першими."""
    now = now or datetime.now(UTC)
    where = or_(UserSession.revoked_at.is_not(None), UserSession.expires_at <= now)
    total = db.scalar(select(func.count()).select_from(UserSession).where(where)) or 0
    pages = max(1, (total + PAST_PAGE_SIZE - 1) // PAST_PAGE_SIZE)
    page = min(max(1, page), pages)
    ended = func.coalesce(UserSession.revoked_at, UserSession.expires_at)
    stmt = (
        select(UserSession)
        .where(where)
        .order_by(ended.desc(), UserSession.created_at.desc())
        .offset((page - 1) * PAST_PAGE_SIZE)
        .limit(PAST_PAGE_SIZE)
    )
    return PastSessions(list(db.scalars(stmt)), total, page, pages)


def revoke_session(
    db: Session,
    *,
    session_id: str,
    actor: str,
    actor_role: str | None,
    actor_ip: str | None,
    now: datetime | None = None,
) -> bool:
    now = now or datetime.now(UTC)
    sess = db.scalar(
        select(UserSession).where(UserSession.id == session_id, UserSession.revoked_at.is_(None))
    )
    if sess is None:
        return False
    sess.revoked_at = now
    sess.revoked_reason = "revoked"
    sess.revoked_by = actor
    audit.record(
        db,
        actor=actor,
        actor_role=actor_role,
        actor_ip=actor_ip,
        action="auth.session_revoked",
        object_type="user_session",
        object_id=session_id[:12],
        object_label=sess.username,
        now=now,
    )
    db.commit()
    return True
