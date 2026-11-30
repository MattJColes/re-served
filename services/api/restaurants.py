"""Restaurant setup and table availability."""

import logging
import re
import uuid
from datetime import UTC, date, datetime, time, timedelta
from itertools import batched
from typing import Annotated
from zoneinfo import available_timezones

from fastapi import APIRouter, Query
from pydantic import AfterValidator, BaseModel, Field, ValidationError, field_validator
from redis import Redis, RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from services.api.deps import ClientsDep, PrincipalDep, SessionDep, StaffRestaurantDep, utc
from services.api.errors import ApiError, not_found
from services.shared.models import Booking, BookingStatus, Restaurant, Table

logger = logging.getLogger(__name__)
router = APIRouter()

SEATING = timedelta(minutes=90)
FIRST_SEATING, CLOSING = time(17, 0), time(22, 0)
AVAILABILITY_TTL_S = 300
BOOKING_HORIZON = timedelta(days=90)  # how far ahead diners can look and book


# Names reach diners' emails and staff spreadsheets: letters, digits, spaces and &'.,-() only.
_SAFE_TEXT = r"^[\p{L}\p{M}\p{N} &'.,()\-]+$"
_DOMAIN_LIKE = re.compile(r"[^\W_]\.[^\W\d_]{2,}")  # "example.com", "www.x.io"


def _plain_text(value: str) -> str:
    if value.lstrip().startswith("-"):  # the only formula marker the pattern lets through
        raise ValueError("must not start with a spreadsheet formula marker")
    if not any(c.isalnum() for c in value):
        raise ValueError("must contain a letter or digit")
    if _DOMAIN_LIKE.search(value):
        raise ValueError("must not be a web address")
    return value


PlainText = Annotated[str, AfterValidator(_plain_text)]


class TableIn(BaseModel):
    label: PlainText = Field(min_length=1, max_length=32, pattern=_SAFE_TEXT)
    seats: int = Field(gt=0, le=50)


class RestaurantIn(BaseModel):
    name: PlainText = Field(min_length=1, max_length=100, pattern=_SAFE_TEXT)
    timezone: str = "UTC"
    tables: list[TableIn] = Field(default_factory=list, max_length=200)

    @field_validator("timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        if value not in available_timezones():
            raise ValueError("must be an IANA time zone name")
        return value


class TableOut(BaseModel):
    id: uuid.UUID
    label: str
    seats: int


class RestaurantOut(BaseModel):
    id: uuid.UUID
    name: str
    timezone: str
    tables: list[TableOut]


class Slot(BaseModel):
    starts_at: datetime
    free_tables: list[TableOut]


class Availability(BaseModel):
    restaurant_id: uuid.UUID
    date: date
    party_size: int
    slots: list[Slot]


def _upsert(session: Session, restaurant_id: uuid.UUID, body: RestaurantIn) -> None:
    restaurant = session.get(Restaurant, restaurant_id)
    if restaurant is None:
        restaurant = Restaurant(id=restaurant_id)
        session.add(restaurant)
    restaurant.name, restaurant.timezone = body.name, body.timezone
    session.flush()
    existing = {
        t.label: t
        for t in session.scalars(select(Table).where(Table.restaurant_id == restaurant_id))
    }
    for table in body.tables:
        if table.label in existing:
            existing[table.label].seats = table.seats
        else:
            session.add(Table(restaurant_id=restaurant_id, label=table.label, seats=table.seats))
    session.commit()


@router.post("/restaurants")
def upsert_restaurant(
    body: RestaurantIn, restaurant_id: StaffRestaurantDep, session: SessionDep, clients: ClientsDep
) -> RestaurantOut:
    """Create or update the caller's restaurant and its tables by label. Tables missing from
    the body are kept: they may still have bookings."""
    if len({t.label for t in body.tables}) != len(body.tables):
        raise ApiError(422, "validation_error", "table labels must be unique")
    try:
        _upsert(session, restaurant_id, body)
    except IntegrityError:
        # A concurrent first upsert inserted the same rows; apply ours on top of theirs.
        session.rollback()
        _upsert(session, restaurant_id, body)
    forget_availability(clients.redis, restaurant_id)  # tables or seats may have changed
    restaurant = session.get(Restaurant, restaurant_id)
    tables = session.scalars(
        select(Table).where(Table.restaurant_id == restaurant_id).order_by(Table.label)
    )
    return RestaurantOut(
        id=restaurant.id,
        name=restaurant.name,
        timezone=restaurant.timezone,
        tables=[TableOut(id=t.id, label=t.label, seats=t.seats) for t in tables],
    )


def availability_key(restaurant_id: uuid.UUID, day: date, party_size: int | str) -> str:
    return f"avail:{restaurant_id}:{day.isoformat()}:{party_size}"


def forget_availability(redis: Redis, restaurant_id: uuid.UUID, day: date | None = None) -> None:
    """Drop the cached availability for every party size on ``day``, or on every day."""
    pattern = f"avail:{restaurant_id}:{day.isoformat() if day else '*'}:*"
    try:
        for batch in batched(redis.scan_iter(match=pattern, count=100), 100, strict=False):
            redis.delete(*batch)
    except RedisError as e:
        logger.warning(
            "availability cache invalidation failed",
            extra={"restaurant_id": restaurant_id, "error_type": type(e).__name__},
        )


def _seatings(day: date) -> list[datetime]:
    start, closing = datetime.combine(day, FIRST_SEATING), datetime.combine(day, CLOSING)
    seatings = []
    while start + SEATING <= closing:
        seatings.append(utc(start))
        start += SEATING
    return seatings


def _compute(
    session: Session, restaurant_id: uuid.UUID, day: date, party_size: int
) -> Availability:
    seatings = _seatings(day)
    tables = session.scalars(
        select(Table)
        .where(Table.restaurant_id == restaurant_id, Table.seats >= party_size)
        .order_by(Table.seats, Table.label)
    ).all()
    bookings = session.execute(
        select(Booking.table_id, Booking.starts_at, Booking.ends_at).where(
            Booking.restaurant_id == restaurant_id,
            Booking.status == BookingStatus.CONFIRMED,
            Booking.starts_at < seatings[-1] + SEATING,
            Booking.ends_at > seatings[0],
        )
    ).all()
    slots = []
    for start in seatings:
        end = start + SEATING
        taken = {b.table_id for b in bookings if utc(b.starts_at) < end and utc(b.ends_at) > start}
        free = [
            TableOut(id=t.id, label=t.label, seats=t.seats) for t in tables if t.id not in taken
        ]
        slots.append(Slot(starts_at=start, free_tables=free))
    return Availability(restaurant_id=restaurant_id, date=day, party_size=party_size, slots=slots)


@router.get("/restaurants/{restaurant_id}/availability")
def availability(
    restaurant_id: uuid.UUID,
    day: Annotated[date, Query(alias="date")],
    party_size: Annotated[int, Query(gt=0, le=50)],
    _: PrincipalDep,
    session: SessionDep,
    clients: ClientsDep,
) -> Availability:
    """Free tables per 90-minute seating. Open to any signed-in user, so diners can pick."""
    today = datetime.now(UTC).date()
    if not today - timedelta(days=1) <= day <= today + BOOKING_HORIZON:
        raise ApiError(422, "date_out_of_range", "date must be within the next 90 days")
    if session.get(Restaurant, restaurant_id) is None:
        raise not_found("restaurant")
    key = availability_key(restaurant_id, day, party_size)
    try:
        cached = clients.redis.get(key)
    except RedisError as e:
        cached = None
        logger.warning(
            "availability cache read failed",
            extra={"restaurant_id": restaurant_id, "error_type": type(e).__name__},
        )
    if cached is not None:
        try:
            return Availability.model_validate_json(cached)
        except ValidationError:
            logger.warning(
                "ignoring malformed cached availability", extra={"restaurant_id": restaurant_id}
            )
    result = _compute(session, restaurant_id, day, party_size)
    try:
        clients.redis.set(key, result.model_dump_json(), ex=AVAILABILITY_TTL_S)
    except RedisError as e:
        logger.warning(
            "availability cache write failed",
            extra={"restaurant_id": restaurant_id, "error_type": type(e).__name__},
        )
    return result
