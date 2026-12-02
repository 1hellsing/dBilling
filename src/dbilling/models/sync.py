"""Черга синхронізації з MikroTik."""

from datetime import datetime

from sqlalchemy import ForeignKey, Identity, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from dbilling.models.base import Base, BigIntPK, UtcDateTime

# Чому потрібна синхронізація. Від причини залежить, як у журналі позначаються зміни
# об'єктів профілів (PCQ): після зміни в dBilling — sync, після періодичної перевірки — drift.
SYNC_REASONS = ("host", "tariff", "router", "manual")


class SyncJob(Base):
    """Запит на синхронізацію роутера.

    Ставиться в тій самій транзакції, що й зміна в БД, тому не губиться.
    Worker синхронізує роутер повністю (це ідемпотентно), після чого видаляє
    всі виконані запити цього роутера.
    """

    __tablename__ = "sync_job"

    id: Mapped[int] = mapped_column(BigIntPK, Identity(), primary_key=True)
    router_id: Mapped[int] = mapped_column(ForeignKey("router.id", ondelete="CASCADE"), index=True)
    reason: Mapped[str] = mapped_column(String(16))
    host_id: Mapped[int | None] = mapped_column(Integer)  # для довідки, без FK
    tariff_id: Mapped[int | None] = mapped_column(Integer)
    requested_by: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    # Повтори при недоступному роутері — з наростаючою затримкою.
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    run_after: Mapped[datetime] = mapped_column(UtcDateTime())
