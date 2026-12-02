"""Налаштування з БД (редагуються в UI)."""

from datetime import UTC, datetime
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from dbilling import audit
from dbilling.models import AppSetting

KEY_LOGGING = "logging"
KEY_SYNC = "sync"

Protocol = Literal["udp", "tcp"]
LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]
SyslogFacility = Literal[
    "user", "daemon", "auth", "local0", "local1", "local2", "local3", "local4", "local5",
    "local6", "local7",
]  # fmt: skip

_HOST_PATTERN = r"^[A-Za-z0-9.\-:\[\]]*$"


class LoggingConfig(BaseModel):
    """Зовнішнє логування та зберігання журналу."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    gelf_enabled: bool = False
    gelf_host: str = Field(default="", max_length=255, pattern=_HOST_PATTERN)
    gelf_port: int = Field(default=12201, ge=1, le=65535)
    gelf_protocol: Protocol = "udp"

    syslog_enabled: bool = False
    syslog_host: str = Field(default="", max_length=255, pattern=_HOST_PATTERN)
    syslog_port: int = Field(default=514, ge=1, le=65535)
    syslog_protocol: Protocol = "udp"
    syslog_facility: SyslogFacility = "local0"

    # Події журналу відправляються завжди; технічні логи — від цього рівня.
    app_log_level: LogLevel = "WARNING"
    # Ім'я джерела в Graylog (поле host / HOSTNAME).
    source: str = Field(default="dbilling", min_length=1, max_length=64, pattern=r"^[\w.\-]+$")

    # 0 — зберігати журнал безстроково.
    audit_retention_days: int = Field(default=0, ge=0, le=36500)

    @model_validator(mode="after")
    def _hosts_required(self) -> Self:
        if self.gelf_enabled and not self.gelf_host:
            raise ValueError("для GELF потрібно вказати адресу сервера")
        if self.syslog_enabled and not self.syslog_host:
            raise ValueError("для Syslog потрібно вказати адресу сервера")
        return self


class SyncConfig(BaseModel):
    """Як часто dBilling звертається до роутерів MikroTik."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    # Повна перевірка кожного увімкненого роутера (зміни з UI йдуть одразу, без очікування).
    full_check_sec: int = Field(default=300, ge=30, le=86400)
    # Після помилки повтор через retry_min_sec, далі вдвічі довше, але не більше retry_max_sec.
    retry_min_sec: int = Field(default=30, ge=5, le=3600)
    retry_max_sec: int = Field(default=600, ge=5, le=86400)
    # Скільки чекати на відповідь роутера під час синхронізації.
    timeout_sec: int = Field(default=20, ge=5, le=120)

    @model_validator(mode="after")
    def _retry_order(self) -> Self:
        if self.retry_max_sec < self.retry_min_sec:
            raise ValueError("найдовший інтервал повторів не може бути меншим за перший")
        return self


def load_sync(db: Session) -> SyncConfig:
    row = db.get(AppSetting, KEY_SYNC)
    if row is None:
        return SyncConfig()
    try:
        return SyncConfig.model_validate(row.value)
    except ValidationError:
        return SyncConfig()


def load_logging(db: Session) -> tuple[LoggingConfig, datetime | None]:
    row = db.get(AppSetting, KEY_LOGGING)
    if row is None:
        return LoggingConfig(), None
    try:
        return LoggingConfig.model_validate(row.value), row.updated_at
    except ValidationError:
        # Пошкоджене значення не повинно ламати застосунок — працюємо з типовим.
        return LoggingConfig(), row.updated_at


def logging_version(db: Session) -> datetime | None:
    return db.scalar(select(AppSetting.updated_at).where(AppSetting.key == KEY_LOGGING))


def save_logging(
    db: Session,
    cfg: LoggingConfig,
    *,
    actor: str,
    actor_role: str | None,
    actor_ip: str | None,
    now: datetime | None = None,
) -> None:
    before, _ = load_logging(db)
    _save(db, KEY_LOGGING, "Журнал і логування", before, cfg, actor, actor_role, actor_ip, now)


def save_sync(
    db: Session,
    cfg: SyncConfig,
    *,
    actor: str,
    actor_role: str | None,
    actor_ip: str | None,
    now: datetime | None = None,
) -> None:
    before = load_sync(db)
    _save(db, KEY_SYNC, "Синхронізація з MikroTik", before, cfg, actor, actor_role, actor_ip, now)


def _save(
    db: Session,
    key: str,
    label: str,
    before: BaseModel,
    cfg: BaseModel,
    actor: str,
    actor_role: str | None,
    actor_ip: str | None,
    now: datetime | None,
) -> None:
    now = now or datetime.now(UTC)
    row = db.get(AppSetting, key)
    value = cfg.model_dump()
    if row is None:
        db.add(AppSetting(key=key, value=value, updated_at=now, updated_by=actor))
    else:
        row.value = value
        row.updated_at = now
        row.updated_by = actor
    old = before.model_dump()
    changed = {k for k in value if value[k] != old.get(k)}
    audit.record(
        db,
        actor=actor,
        actor_role=actor_role,
        actor_ip=actor_ip,
        action="settings.update",
        object_type="setting",
        object_id=key,
        object_label=label,
        before={k: old.get(k) for k in sorted(changed)},
        after={k: value[k] for k in sorted(changed)},
        now=now,
    )
    db.commit()
