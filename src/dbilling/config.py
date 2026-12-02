"""Конфігурація інфраструктури зі змінних оточення (префікс DBL_).

Тут лише те, що потрібно до старту застосунку: підключення до БД і AD, секрети, логування.
Налаштування, які змінюються в UI, зберігаються в БД.
"""

from functools import lru_cache
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DBL_", extra="ignore", frozen=True)

    db_host: str = "localhost"
    db_port: int = Field(default=5432, ge=1, le=65535)
    db_name: str = "dbilling"
    db_user: str = "dbilling"
    db_password: SecretStr

    secret_key: SecretStr = Field(min_length=32)

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    timezone: str = "Europe/Kyiv"

    worker_heartbeat_sec: float = Field(default=15, gt=0)
    worker_stale_after_sec: float = Field(default=60, gt=0)
    # Як часто worker перевіряє чергу синхронізації.
    sync_poll_sec: float = Field(default=2, gt=0)

    # Каталог резервних копій усередині контейнера app (лише читання) — для сторінки «Стан».
    # Не DBL_BACKUP_DIR: та змінна задає шлях на хості для docker compose.
    backup_status_dir: str = "/backups"
    # Копія вважається застарілою, якщо остання старша за стільки годин.
    backup_stale_after_hours: float = Field(default=26, gt=0)

    # --- AD / LDAPS ---
    # Контролери домену через кому: "dc1.corp.local,dc2.corp.local:636". Лише LDAPS.
    ldap_servers: str = ""
    ldap_base_dn: str = ""
    # Де шукати групи; порожньо = ldap_base_dn.
    ldap_group_base_dn: str = ""
    ldap_bind_dn: str = ""
    ldap_bind_password: SecretStr = SecretStr("")
    # CA-сертифікат AD CS (PEM) для перевірки сертифікатів DC.
    ldap_ca_file: str = "/etc/dbilling/ldap/ca.crt"
    ldap_timeout_sec: float = Field(default=5, gt=0)

    # --- Сесії та вхід ---
    session_lifetime_hours: float = Field(default=12, gt=0)
    cookie_secure: bool = True
    login_window_min: int = Field(default=15, gt=0)
    login_max_failures_user_ip: int = Field(default=5, gt=0)
    login_max_failures_ip: int = Field(default=20, gt=0)

    # --- Break-glass локальний адміністратор (вимкнений, поки хеш порожній) ---
    local_admin_username: str = "dbilling-admin"
    local_admin_password_hash: SecretStr = SecretStr("")

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"невідомий часовий пояс: {value}") from exc
        return value

    @property
    def database_url(self) -> URL:
        # URL.create сам екранує спецсимволи в паролі.
        return URL.create(
            drivername="postgresql+psycopg",
            username=self.db_user,
            password=self.db_password.get_secret_value(),
            host=self.db_host,
            port=self.db_port,
            database=self.db_name,
        )

    @property
    def ldap_server_list(self) -> list[str]:
        return [s.strip() for s in self.ldap_servers.split(",") if s.strip()]

    @property
    def ldap_configured(self) -> bool:
        return bool(self.ldap_server_list and self.ldap_base_dn and self.ldap_bind_dn)

    @property
    def local_admin_enabled(self) -> bool:
        return bool(self.local_admin_password_hash.get_secret_value())


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # значення беруться з оточення
