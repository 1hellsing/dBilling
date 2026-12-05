"""Хости (ПК, яким надається доступ)."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    Text,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from dbilling.models.base import Base, JsonDoc, UtcDateTime
from dbilling.models.catalog import DhcpServer, Isp, Room, Router, Tariff

BINDING_MODES = ("mac", "opt82", "mac_opt82")
SYNC_STATUSES = ("ok", "pending", "error")

_ACTIVE = text("deleted_at IS NULL")


class Host(Base):
    __tablename__ = "host"
    __table_args__ = (
        CheckConstraint(
            "binding_mode IN ('mac', 'opt82', 'mac_opt82')", name="binding_mode_allowed"
        ),
        CheckConstraint("sync_status IN ('ok', 'pending', 'error')", name="sync_status_allowed"),
        # Профіль швидкості необов'язковий лише для хоста без виходу в інтернет.
        CheckConstraint("no_internet OR tariff_id IS NOT NULL", name="tariff_required"),
        # MAC і IP унікальні лише серед неархівних хостів: архівування звільняє адресу.
        Index(
            "uq_host_mac_active", "mac", unique=True, postgresql_where=_ACTIVE, sqlite_where=_ACTIVE
        ),
        Index(
            "uq_host_router_ip_active",
            "router_id",
            "ip",
            unique=True,
            postgresql_where=_ACTIVE,
            sqlite_where=_ACTIVE,
        ),
        # Пошук підрядком (LIKE '%...%') по нормалізованому рядку.
        Index(
            "ix_host_search_trgm",
            "search_text",
            postgresql_using="gin",
            postgresql_ops={"search_text": "gin_trgm_ops"},
        ),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    hostname: Mapped[str] = mapped_column(String(63))
    mac: Mapped[str] = mapped_column(String(17))  # AA:BB:CC:DD:EE:FF
    # router_id дублює dhcp_server.router_id: потрібен для унікальності IP у межах роутера.
    router_id: Mapped[int] = mapped_column(ForeignKey("router.id"), index=True)
    dhcp_server_id: Mapped[int] = mapped_column(ForeignKey("dhcp_server.id"), index=True)
    ip: Mapped[str] = mapped_column(String(15))
    ip_num: Mapped[int] = mapped_column(BigInteger)  # для сортування
    room_id: Mapped[int] = mapped_column(ForeignKey("room.id"), index=True)
    owner_name: Mapped[str] = mapped_column(String(255))
    tariff_id: Mapped[int | None] = mapped_column(ForeignKey("tariff.id"), index=True)
    isp_id: Mapped[int | None] = mapped_column(ForeignKey("isp.id"), index=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    custom: Mapped[dict[str, Any]] = mapped_column(JsonDoc, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # Пристрій лише для локальної мережі (принтер, камера): без черги швидкості й ISP,
    # IP додається в address-list заборони інтернету роутера.
    no_internet: Mapped[bool] = mapped_column(Boolean, default=False)
    # Наступна синхронізація перейме або видалить чужі записи з IP чи MAC хоста
    # (DHCP lease, ARP, simple queue, address-list); після успіху скидається.
    force_overwrite: Mapped[bool] = mapped_column(Boolean, default=False)

    # Option 82 — закладка на майбутнє, поки лише "mac".
    binding_mode: Mapped[str] = mapped_column(String(16), default="mac")
    opt82_remote_id: Mapped[str] = mapped_column(String(255), default="")
    opt82_circuit_id: Mapped[str] = mapped_column(String(255), default="")

    sync_status: Mapped[str] = mapped_column(String(16), default="pending")
    sync_error: Mapped[str | None] = mapped_column(Text)
    synced_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    # Зростає з кожною зміною, що потребує синхронізації: worker позначає хост
    # синхронізованим, лише якщо за час його роботи хост не змінили ще раз.
    sync_rev: Mapped[int] = mapped_column(Integer, default=0)

    # Нижній регістр: hostname, IP, MAC, ПІБ, примітки, локація, профіль, ISP, додаткові поля.
    search_text: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(UtcDateTime())
    created_by: Mapped[str] = mapped_column(String(255))
    updated_at: Mapped[datetime] = mapped_column(UtcDateTime())
    updated_by: Mapped[str] = mapped_column(String(255))
    deleted_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    deleted_by: Mapped[str | None] = mapped_column(String(255))

    router: Mapped[Router] = relationship()
    dhcp_server: Mapped[DhcpServer] = relationship()
    room: Mapped[Room] = relationship()
    tariff: Mapped[Tariff | None] = relationship()
    isp: Mapped[Isp | None] = relationship()

    @property
    def archived(self) -> bool:
        return self.deleted_at is not None
