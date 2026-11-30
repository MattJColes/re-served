from datetime import UTC, date, datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from services.shared.messages import (
    BookingReminder,
    CoversReport,
    KitchenOrder,
    OrderItem,
    parse_message,
)

NOW = datetime(2026, 12, 1, 2, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "message",
    [
        BookingReminder(booking_id=uuid4(), restaurant_id=uuid4(), diner_sub="d", starts_at=NOW),
        KitchenOrder(
            order_id=uuid4(),
            restaurant_id=uuid4(),
            items=[OrderItem(name="Soup", quantity=2)],
            placed_at=NOW,
        ),
        CoversReport(scheduled_at=NOW),
    ],
)
def test_message_round_trips_through_json(message):
    assert parse_message(message.model_dump_json()) == message


def test_scheduler_payload_reports_the_previous_day():
    report = parse_message('{"kind": "covers_report", "scheduled_at": "2026-12-01T02:00:00Z"}')

    assert report.report_date == date(2026, 11, 30)


def test_unknown_kind_is_rejected():
    with pytest.raises(ValidationError):
        parse_message('{"kind": "refund"}')


def test_extra_message_fields_are_rejected():
    with pytest.raises(ValidationError):
        parse_message('{"kind": "covers_report", "scheduled_at": "2026-12-01T02:00:00Z", "x": 1}')


@pytest.mark.parametrize(
    "item",
    [
        {"name": "", "quantity": 1},
        {"name": "Soup", "quantity": 0},
        {"name": "Soup", "quantity": 1, "notes": "x" * 501},
    ],
)
def test_invalid_order_items_are_rejected(item):
    with pytest.raises(ValidationError):
        OrderItem(**item)


def test_kitchen_order_needs_at_least_one_item():
    with pytest.raises(ValidationError):
        KitchenOrder(order_id=uuid4(), restaurant_id=uuid4(), items=[], placed_at=NOW)


def test_report_day_is_taken_in_utc():
    report = parse_message('{"kind": "covers_report", "scheduled_at": "2026-12-01T00:30:00+05:00"}')

    assert report.report_date == date(2026, 11, 29)


def test_message_timestamps_must_include_a_timezone():
    with pytest.raises(ValidationError):
        BookingReminder(
            booking_id=uuid4(),
            restaurant_id=uuid4(),
            diner_sub="d",
            starts_at=datetime(2026, 12, 1, 2, 0),
        )
