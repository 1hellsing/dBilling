from datetime import datetime

from sqlalchemy import CheckConstraint, Identity, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from dbilling.models.base import Base, UtcDateTime

ROLE_ADMIN = "admin"
ROLE_VIEWER = "viewer"
ROLES = (ROLE_ADMIN, ROLE_VIEWER)


class RoleMapping(Base):
    """Група AD → роль у dBilling."""

    __tablename__ = "role_mapping"
    __table_args__ = (CheckConstraint("role IN ('admin', 'viewer')", name="role"),)

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    # DN як ввів адміністратор (для показу) і нормалізований (для порівняння).
    group_dn: Mapped[str] = mapped_column(String(1024))
    group_dn_norm: Mapped[str] = mapped_column(String(1024), unique=True)
    role: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    created_by: Mapped[str] = mapped_column(String(255))


class UserSession(Base):
    """Сесія користувача. У cookie — випадковий токен, тут — лише його SHA-256."""

    __tablename__ = "user_session"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(String(255), index=True)
    display_name: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))
    auth_source: Mapped[str] = mapped_column(String(16))  # ldap | local
    csrf_token: Mapped[str] = mapped_column(String(64))
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime())
    last_seen_at: Mapped[datetime] = mapped_column(UtcDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    revoked_reason: Mapped[str | None] = mapped_column(String(32))  # logout|expired|revoked
    revoked_by: Mapped[str | None] = mapped_column(String(255))
