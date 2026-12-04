"""Довідники: локації, профілі швидкості, додаткові поля, роутери, DHCP-сервери, ISP."""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    ForeignKey,
    Identity,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from dbilling.models.base import Base, JsonDoc, UtcDateTime

# --- Локації ---


class Building(Base):
    __tablename__ = "building"

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), unique=True)
    address: Mapped[str] = mapped_column(String(255), default="")
    notes: Mapped[str] = mapped_column(Text, default="")

    floors: Mapped[list["Floor"]] = relationship(
        back_populates="building",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="Floor.sort_order, Floor.name",
    )


class Floor(Base):
    __tablename__ = "floor"
    __table_args__ = (UniqueConstraint("building_id", "name"),)

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    building_id: Mapped[int] = mapped_column(
        ForeignKey("building.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(64))
    sort_order: Mapped[int] = mapped_column(Integer, default=0)

    building: Mapped[Building] = relationship(back_populates="floors")
    rooms: Mapped[list["Room"]] = relationship(
        back_populates="floor",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="Room.name",
    )


class Room(Base):
    __tablename__ = "room"
    __table_args__ = (UniqueConstraint("floor_id", "name"),)

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    floor_id: Mapped[int] = mapped_column(ForeignKey("floor.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    notes: Mapped[str] = mapped_column(Text, default="")

    floor: Mapped[Floor] = relationship(back_populates="rooms")


# --- Профілі швидкості ---


class Tariff(Base):
    """Профіль швидкості. Швидкості — біт/с (як у RouterOS)."""

    __tablename__ = "tariff"
    __table_args__ = (
        CheckConstraint("rate_down > 0 AND rate_up > 0", name="rates_positive"),
        CheckConstraint("priority BETWEEN 1 AND 8", name="priority_range"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    rate_down: Mapped[int] = mapped_column(BigInteger)
    rate_up: Mapped[int] = mapped_column(BigInteger)
    limit_at_down: Mapped[int] = mapped_column(BigInteger, default=0)
    limit_at_up: Mapped[int] = mapped_column(BigInteger, default=0)
    burst_limit_down: Mapped[int] = mapped_column(BigInteger, default=0)
    burst_limit_up: Mapped[int] = mapped_column(BigInteger, default=0)
    burst_threshold_down: Mapped[int] = mapped_column(BigInteger, default=0)
    burst_threshold_up: Mapped[int] = mapped_column(BigInteger, default=0)
    burst_time_sec: Mapped[int] = mapped_column(Integer, default=0)
    priority: Mapped[int] = mapped_column(Integer, default=8)
    # Address-list для режиму PCQ (напр. "100mb").
    address_list_name: Mapped[str] = mapped_column(String(63), unique=True)
    # Сумарне обмеження черги тарифу в PCQ (0 — без обмеження).
    total_limit_down: Mapped[int] = mapped_column(BigInteger, default=0)
    total_limit_up: Mapped[int] = mapped_column(BigInteger, default=0)
    notes: Mapped[str] = mapped_column(Text, default="")


# --- Додаткові поля ---

FIELD_TYPES = ("text", "number", "date", "select", "bool")


class CustomField(Base):
    __tablename__ = "custom_field"
    __table_args__ = (
        CheckConstraint(
            "type IN ('text', 'number', 'date', 'select', 'bool')", name="type_allowed"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    # Ключ у host.custom; незмінний після створення.
    key: Mapped[str] = mapped_column(String(32), unique=True)
    label: Mapped[str] = mapped_column(String(128))
    type: Mapped[str] = mapped_column(String(16))
    options: Mapped[list[str]] = mapped_column(JsonDoc, default=list)
    required: Mapped[bool] = mapped_column(Boolean, default=False)
    searchable: Mapped[bool] = mapped_column(Boolean, default=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)


# --- Роутери ---

QUEUE_MODES = ("simple", "pcq")


class Router(Base):
    __tablename__ = "router"
    __table_args__ = (
        CheckConstraint("queue_mode IN ('simple', 'pcq')", name="queue_mode_allowed"),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    rest_url: Mapped[str] = mapped_column(String(255))
    username: Mapped[str] = mapped_column(String(64))
    # Пароль зашифровано ключем, похідним від DBL_SECRET_KEY (див. crypto.py).
    password_enc: Mapped[str] = mapped_column(Text)
    verify_tls: Mapped[bool] = mapped_column(Boolean, default=True)
    ca_pem: Mapped[str] = mapped_column(Text, default="")
    queue_mode: Mapped[str] = mapped_column(String(16), default="simple")
    allow_list_name: Mapped[str] = mapped_column(String(63), default="ALLOW")
    internal_list_name: Mapped[str] = mapped_column(String(63), default="internal_networks")
    # Сюди dBilling додає IP хостів «без виходу в інтернет»; блокує їх правило firewall роутера.
    no_internet_list_name: Mapped[str] = mapped_column(String(63), default="NO-INTERNET-ACCESS")
    mangle_anchor_comment: Mapped[str] = mapped_column(String(128), default="dbl:anchor")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_check_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    last_check_ok: Mapped[bool | None] = mapped_column(Boolean)
    last_check_info: Mapped[dict[str, Any] | None] = mapped_column(JsonDoc)
    # Остання синхронізація: ok | partial (є помилки окремих об'єктів) | error.
    last_sync_at: Mapped[datetime | None] = mapped_column(UtcDateTime())
    last_sync_status: Mapped[str | None] = mapped_column(String(16))
    last_sync_error: Mapped[str | None] = mapped_column(Text)

    dhcp_servers: Mapped[list["DhcpServer"]] = relationship(
        back_populates="router",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="DhcpServer.ros_name",
    )
    isps: Mapped[list["Isp"]] = relationship(
        back_populates="router",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="Isp.name",
    )


class DhcpServer(Base):
    """Мережа, яку обслуговує DHCP-сервер RouterOS.

    Один сервер (наприклад, на bridge з кількома IP) може обслуговувати кілька мереж —
    тоді в dBilling кілька записів з тим самим ros_name і різними підмережами.
    """

    __tablename__ = "dhcp_server"
    __table_args__ = (
        UniqueConstraint(
            "router_id", "ros_name", "subnet", name="uq_dhcp_server_router_ros_name_subnet"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    router_id: Mapped[int] = mapped_column(ForeignKey("router.id", ondelete="CASCADE"), index=True)
    ros_name: Mapped[str] = mapped_column(String(64))
    interface: Mapped[str] = mapped_column(String(64), default="")
    subnet: Mapped[str] = mapped_column(String(64))  # CIDR
    gateway: Mapped[str] = mapped_column(String(64), default="")
    alloc_start: Mapped[str] = mapped_column(String(64))
    alloc_end: Mapped[str] = mapped_column(String(64))
    # Виключення з автопризначення: по одному IP або діапазону "a-b" в рядку.
    excluded: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)

    router: Mapped[Router] = relationship(back_populates="dhcp_servers")


class Isp(Base):
    __tablename__ = "isp"
    __table_args__ = (UniqueConstraint("router_id", "name"),)

    id: Mapped[int] = mapped_column(Integer, Identity(), primary_key=True)
    router_id: Mapped[int] = mapped_column(ForeignKey("router.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    routing_table: Mapped[str] = mapped_column(String(64))

    router: Mapped[Router] = relationship(back_populates="isps")
