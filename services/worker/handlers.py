"""One function per worker message kind. Each raises on failure so the message is redelivered.

Logs carry ids and counts only: never names, emails, notes or other diner data.
"""

import csv
import io
import logging
from collections import Counter
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from services.shared.messages import BookingReminder, CoversReport, KitchenOrder
from services.shared.models import Booking, BookingStatus, Order, OrderStatus, Restaurant

log = logging.getLogger(__name__)


def send_reminder(
    message: BookingReminder,
    *,
    sessions: sessionmaker[Session],
    cognito: Any,
    ses: Any,
    user_pool_id: str | None,
    sender_email: str,
) -> None:
    """Email the diner their booking's restaurant and local start time."""
    fields = {"booking_id": str(message.booking_id)}
    if user_pool_id is None:
        raise RuntimeError("COGNITO_USER_POOL_ID is not set")
    with sessions() as session:
        booking = session.get(Booking, message.booking_id)
        if booking is None or booking.status is BookingStatus.CANCELLED:
            log.info("booking missing or cancelled, no reminder", extra=fields)
            return
        restaurant = session.get_one(Restaurant, booking.restaurant_id)

    user = cognito.admin_get_user(UserPoolId=user_pool_id, Username=booking.diner_sub)
    attributes = {a["Name"]: a["Value"] for a in user["UserAttributes"]}
    email = attributes.get("email") if attributes.get("email_verified") == "true" else None
    if email is None:
        log.warning("diner email missing or unverified, no reminder", extra=fields)
        return
    starts_at = booking.starts_at.astimezone(ZoneInfo(restaurant.timezone))
    when = f"{starts_at:%A %d %B at %H:%M}"
    ses.send_email(
        Source=sender_email,
        Destination={"ToAddresses": [email]},
        Message={
            "Subject": {"Data": f"Your table at {restaurant.name}", "Charset": "UTF-8"},
            "Body": {
                "Text": {
                    "Data": (
                        f"See you soon! Your table for {booking.party_size} at "
                        f"{restaurant.name} is booked for {when}."
                    ),
                    "Charset": "UTF-8",
                }
            },
        },
    )
    log.info("reminder sent", extra=fields)


def ticket_order(message: KitchenOrder, *, sessions: sessionmaker[Session]) -> None:
    """Mark the order ticketed, once: the api resends while an order is still received."""
    with sessions.begin() as session:
        # The row lock makes the status check and update atomic across concurrent deliveries.
        order = session.get(Order, message.order_id, with_for_update=True)
        if order is None or order.restaurant_id != message.restaurant_id:
            log.warning("order not found, skipping", extra={"order_id": str(message.order_id)})
            return
        if order.status is OrderStatus.TICKETED:
            log.info("order already ticketed, skipping", extra={"order_id": str(message.order_id)})
            return
        order.status = OrderStatus.TICKETED
    log.info(
        "kitchen ticket printed",
        extra={"order_id": str(message.order_id), "item_count": len(message.items)},
    )


def _csv_safe(value: str) -> str:
    """Stop spreadsheets evaluating a name as a formula, even after whitespace or full-width."""
    return f"'{value}" if value[:1].isspace() or value[:1] in tuple("=+-@＝＋－＠") else value


def write_covers_report(
    message: CoversReport, *, sessions: sessionmaker[Session], s3: Any, bucket: str
) -> None:
    """Upload each restaurant's bookings, covers and cancellations for the report day."""
    day = message.report_date
    start = datetime.combine(day, time.min, UTC)
    with sessions() as session:
        bookings = session.scalars(
            select(Booking).where(
                Booking.starts_at >= start, Booking.starts_at < start + timedelta(days=1)
            )
        ).all()
        restaurant_ids = {b.restaurant_id for b in bookings}
        # .all() is required: a Result has .keys(), so dict() would index it like a mapping.
        names = dict(
            session.execute(
                select(Restaurant.id, Restaurant.name).where(Restaurant.id.in_(restaurant_ids))
            )
            .tuples()
            .all()
        )

    confirmed: Counter[Any] = Counter()
    covers: Counter[Any] = Counter()
    cancelled: Counter[Any] = Counter()
    for booking in bookings:
        if booking.status is BookingStatus.CANCELLED:
            cancelled[booking.restaurant_id] += 1
        else:
            confirmed[booking.restaurant_id] += 1
            covers[booking.restaurant_id] += booking.party_size

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(
        ["restaurant_id", "restaurant_name", "confirmed_bookings", "covers", "cancellations"]
    )
    for restaurant_id in sorted(restaurant_ids, key=lambda r: (names[r], str(r))):
        writer.writerow(
            [
                restaurant_id,
                _csv_safe(names[restaurant_id]),
                confirmed[restaurant_id],
                covers[restaurant_id],
                cancelled[restaurant_id],
            ]
        )

    key = f"covers/{day.isoformat()}.csv"
    s3.put_object(
        Bucket=bucket, Key=key, Body=out.getvalue().encode(), ContentType="text/csv"
    )  # encrypted by the bucket's default SSE
    log.info("covers report written", extra={"key": key, "restaurants": len(restaurant_ids)})
