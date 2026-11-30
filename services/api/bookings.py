"""Diners book tables; diners and restaurant staff read and cancel bookings."""

import base64
import binascii
import logging
import uuid
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Header, Query
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from services.api.deps import (
    ClientsDep,
    DinerDep,
    PrincipalDep,
    SessionDep,
    staff_restaurant,
    utc,
)
from services.api.errors import ApiError, not_found
from services.api.restaurants import BOOKING_HORIZON, SEATING, forget_availability
from services.shared.auth import Group, Principal
from services.shared.messages import BookingReminder
from services.shared.models import Booking, BookingStatus, Table

logger = logging.getLogger(__name__)
router = APIRouter()

IdempotencyKey = Annotated[
    str | None, Header(alias="Idempotency-Key", min_length=1, max_length=128)
]


class BookingIn(BaseModel):
    restaurant_id: uuid.UUID
    table_id: uuid.UUID
    party_size: int = Field(gt=0, le=50)
    starts_at: datetime

    @field_validator("starts_at")
    @classmethod
    def _wall_clock(cls, value: datetime) -> datetime:
        """Times are the restaurant's local time: keep the wall-clock time the diner picked."""
        return value.replace(tzinfo=None, second=0, microsecond=0)


class BookingOut(BaseModel):
    id: uuid.UUID
    restaurant_id: uuid.UUID
    table_id: uuid.UUID
    party_size: int
    starts_at: datetime
    ends_at: datetime
    status: BookingStatus

    @classmethod
    def of(cls, b: Booking) -> "BookingOut":
        return cls(
            id=b.id,
            restaurant_id=b.restaurant_id,
            table_id=b.table_id,
            party_size=b.party_size,
            starts_at=utc(b.starts_at),
            ends_at=utc(b.ends_at),
            status=b.status,
        )


class BookingPage(BaseModel):
    items: list[BookingOut]
    next_cursor: str | None


def _same_request(b: Booking, body: BookingIn, starts_at: datetime) -> bool:
    return (b.restaurant_id, b.table_id, b.party_size, utc(b.starts_at)) == (
        body.restaurant_id,
        body.table_id,
        body.party_size,
        starts_at,
    )


def _by_key(session: Session, diner_sub: str, key: str) -> Booking | None:
    return session.scalar(
        select(Booking).where(Booking.diner_sub == diner_sub, Booking.idempotency_key == key)
    )


def _replay(existing: Booking, body: BookingIn, starts_at: datetime) -> BookingOut:
    if not _same_request(existing, body, starts_at):
        raise ApiError(409, "idempotency_conflict", "Idempotency-Key was used for another booking")
    return BookingOut.of(existing)


def _send_reminder(clients: ClientsDep, booking: Booking) -> None:
    message = BookingReminder(
        booking_id=booking.id,
        restaurant_id=booking.restaurant_id,
        diner_sub=booking.diner_sub,
        starts_at=utc(booking.starts_at),
    )
    try:
        clients.sqs.send_message(QueueUrl=clients.queue_url, MessageBody=message.model_dump_json())
    except (BotoCoreError, ClientError) as e:
        # Best-effort by choice: the booking is committed and is what the diner asked for;
        # a missed reminder email must not turn a successful booking into an error.
        logger.error(
            "booking reminder not queued",
            extra={"booking_id": booking.id, "error_type": type(e).__name__},
        )


@router.post("/bookings", status_code=201)
def create_booking(
    body: BookingIn,
    principal: DinerDep,
    session: SessionDep,
    clients: ClientsDep,
    idempotency_key: IdempotencyKey = None,
) -> BookingOut:
    starts_at = utc(body.starts_at)
    ends_at = starts_at + SEATING
    if idempotency_key and (existing := _by_key(session, principal.sub, idempotency_key)):
        return _replay(existing, body, starts_at)

    table = session.scalar(
        select(Table).where(Table.id == body.table_id, Table.restaurant_id == body.restaurant_id)
    )
    if table is None:
        raise not_found("table")
    if body.party_size > table.seats:
        raise ApiError(422, "party_too_large", f"table seats at most {table.seats}")
    if starts_at <= datetime.now(UTC):
        raise ApiError(422, "in_the_past", "cannot book a time in the past")
    if starts_at > datetime.now(UTC) + BOOKING_HORIZON:
        raise ApiError(422, "too_far_ahead", "bookings open 90 days ahead")

    clash = session.scalar(
        select(Booking.id)
        .where(
            Booking.table_id == table.id,
            Booking.status == BookingStatus.CONFIRMED,
            Booking.starts_at < ends_at,
            Booking.ends_at > starts_at,
        )
        .limit(1)
    )
    if clash is not None:
        raise ApiError(409, "table_unavailable", "the table is already booked at that time")

    booking = Booking(
        restaurant_id=body.restaurant_id,
        table_id=table.id,
        diner_sub=principal.sub,
        party_size=body.party_size,
        starts_at=starts_at,
        ends_at=ends_at,
        idempotency_key=idempotency_key,
    )
    session.add(booking)
    try:
        session.commit()
    except IntegrityError:
        # A concurrent retry with the same key committed first: answer with its booking.
        session.rollback()
        existing = idempotency_key and _by_key(session, principal.sub, idempotency_key)
        if not existing:
            raise
        return _replay(existing, body, starts_at)

    forget_availability(clients.redis, booking.restaurant_id, starts_at.date())
    _send_reminder(clients, booking)
    return BookingOut.of(booking)


def _visible(booking: Booking | None, principal: Principal) -> Booking:
    """The booking if the caller is its diner or works at its restaurant; else 404."""
    if booking is not None and (
        (Group.DINERS in principal.groups and booking.diner_sub == principal.sub)
        or booking.restaurant_id == staff_restaurant(principal)
    ):
        return booking
    raise not_found("booking")


@router.get("/bookings/{booking_id}")
def get_booking(booking_id: uuid.UUID, principal: PrincipalDep, session: SessionDep) -> BookingOut:
    return BookingOut.of(_visible(session.get(Booking, booking_id), principal))


def _encode_cursor(b: Booking) -> str:
    return base64.urlsafe_b64encode(f"{utc(b.starts_at).isoformat()}|{b.id}".encode()).decode()


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        starts_at, booking_id = base64.urlsafe_b64decode(cursor).decode().split("|")
        return utc(datetime.fromisoformat(starts_at)), uuid.UUID(booking_id)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        raise ApiError(422, "validation_error", "cursor is invalid") from None


@router.get("/bookings")
def list_bookings(
    principal: PrincipalDep,
    session: SessionDep,
    day: Annotated[date | None, Query(alias="date")] = None,
    limit: Annotated[int, Query(gt=0, le=100)] = 20,
    cursor: Annotated[str | None, Query(max_length=200)] = None,
) -> BookingPage:
    """Staff see their restaurant's bookings; diners see their own. Ordered by start time."""
    restaurant_id = staff_restaurant(principal)
    if restaurant_id is not None:
        query = select(Booking).where(Booking.restaurant_id == restaurant_id)
    elif Group.DINERS in principal.groups:
        query = select(Booking).where(Booking.diner_sub == principal.sub)
    else:
        raise ApiError(403, "forbidden", "diners or restaurant staff only")
    if day is not None:
        start = utc(datetime.combine(day, time()))
        query = query.where(Booking.starts_at >= start, Booking.starts_at < start + timedelta(1))
    if cursor is not None:
        after_starts, after_id = _decode_cursor(cursor)
        query = query.where(
            or_(
                Booking.starts_at > after_starts,
                (Booking.starts_at == after_starts) & (Booking.id > after_id),
            )
        )
    rows = session.scalars(query.order_by(Booking.starts_at, Booking.id).limit(limit + 1)).all()
    page = rows[:limit]
    return BookingPage(
        items=[BookingOut.of(b) for b in page],
        next_cursor=_encode_cursor(page[-1]) if len(rows) > limit else None,
    )


@router.post("/bookings/{booking_id}/cancel")
def cancel_booking(
    booking_id: uuid.UUID, principal: PrincipalDep, session: SessionDep
) -> BookingOut:
    booking = _visible(session.get(Booking, booking_id), principal)
    if booking.status != BookingStatus.CANCELLED:
        booking.status = BookingStatus.CANCELLED
        session.commit()
    return BookingOut.of(booking)
