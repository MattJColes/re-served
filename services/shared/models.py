"""Relational schema: restaurants, their tables, bookings and kitchen orders."""

import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    Engine,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
)
from sqlalchemy import Enum as SqlEnum
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def _now() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True)}


class BookingStatus(StrEnum):
    CONFIRMED = "confirmed"
    CANCELLED = "cancelled"


class OrderStatus(StrEnum):
    RECEIVED = "received"
    TICKETED = "ticketed"


class Restaurant(Base):
    __tablename__ = "restaurants"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(200))
    timezone: Mapped[str] = mapped_column(String(64), default="UTC")  # IANA name
    created_at: Mapped[datetime] = mapped_column(default=_now)


class Table(Base):
    __tablename__ = "tables"
    __table_args__ = (
        UniqueConstraint("restaurant_id", "label"),
        UniqueConstraint("id", "restaurant_id"),  # target of Booking's composite FK
        CheckConstraint("seats > 0"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    restaurant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("restaurants.id"), index=True)
    label: Mapped[str] = mapped_column(String(32))
    seats: Mapped[int]


class Booking(Base):
    __tablename__ = "bookings"
    __table_args__ = (
        # A retried POST /bookings with the same Idempotency-Key returns the original booking.
        UniqueConstraint("diner_sub", "idempotency_key"),
        UniqueConstraint("id", "restaurant_id"),  # target of Order's composite FK
        # The booked table must belong to the booked restaurant.
        ForeignKeyConstraint(["table_id", "restaurant_id"], ["tables.id", "tables.restaurant_id"]),
        CheckConstraint("ends_at > starts_at"),
        CheckConstraint("party_size > 0"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    restaurant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("restaurants.id"), index=True)
    table_id: Mapped[uuid.UUID] = mapped_column(index=True)
    diner_sub: Mapped[str] = mapped_column(String(64), index=True)  # Cognito sub
    party_size: Mapped[int]
    starts_at: Mapped[datetime]
    ends_at: Mapped[datetime]
    status: Mapped[BookingStatus] = mapped_column(
        SqlEnum(BookingStatus, native_enum=False, length=16), default=BookingStatus.CONFIRMED
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(default=_now)


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        # A linked booking must be at the same restaurant; a NULL booking_id skips the check.
        ForeignKeyConstraint(
            ["booking_id", "restaurant_id"], ["bookings.id", "bookings.restaurant_id"]
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    restaurant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("restaurants.id"), index=True)
    booking_id: Mapped[uuid.UUID | None]
    items: Mapped[list[dict[str, Any]]] = mapped_column(JSON)  # messages.OrderItem dumps
    status: Mapped[OrderStatus] = mapped_column(
        SqlEnum(OrderStatus, native_enum=False, length=16), default=OrderStatus.RECEIVED
    )
    created_at: Mapped[datetime] = mapped_column(default=_now)


def create_schema(engine: Engine) -> None:
    """Create any missing tables. shortcut: no migrations; adopt Alembic once the schema evolves."""
    Base.metadata.create_all(engine)
