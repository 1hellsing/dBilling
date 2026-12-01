"""Конфігурація інфраструктури зі змінних оточення (префікс DBL_).

Тут лише те, що потрібно до старту застосунку: підключення до БД, секрети, логування.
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


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # значення беруться з оточення
