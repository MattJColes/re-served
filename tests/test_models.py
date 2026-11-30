from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from services.shared.models import (
    Booking,
    BookingStatus,
    Order,
    OrderStatus,
    Restaurant,
    Table,
    create_schema,
)

STARTS = datetime(2026, 12, 24, 19, 0, tzinfo=UTC)


@pytest.fixture
def session():
    engine = create_engine("sqlite://")
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    create_schema(engine)
    with Session(engine) as session:
        yield session


def _restaurant_with_table(session: Session, name: str = "Chez Test") -> Table:
    restaurant = Restaurant(name=name)
    session.add(restaurant)
    session.flush()
    table = Table(restaurant_id=restaurant.id, label="T1", seats=4)
    session.add(table)
    session.flush()
    return table


def _booking(table: Table, **overrides) -> Booking:
    values = {
        "restaurant_id": table.restaurant_id,
        "table_id": table.id,
        "diner_sub": "diner-1",
        "party_size": 2,
        "starts_at": STARTS,
        "ends_at": STARTS + timedelta(minutes=90),
    }
    return Booking(**{**values, **overrides})


def test_schema_stores_a_booking_and_order(session):
    table = _restaurant_with_table(session)
    booking = _booking(table)
    session.add(booking)
    session.flush()
    session.add(
        Order(
            restaurant_id=table.restaurant_id,
            booking_id=booking.id,
            items=[{"name": "Soup", "quantity": 2}],
        )
    )
    session.commit()
    session.expunge_all()

    stored_booking = session.scalars(select(Booking)).one()
    stored_order = session.scalars(select(Order)).one()
    assert (stored_booking.status, stored_order.status, stored_order.items) == (
        BookingStatus.CONFIRMED,
        OrderStatus.RECEIVED,
        [{"name": "Soup", "quantity": 2}],
    )


def test_diners_may_share_an_idempotency_key(session):
    table = _restaurant_with_table(session)
    session.add_all(
        [
            _booking(table, diner_sub="diner-1", idempotency_key="k"),
            _booking(table, diner_sub="diner-2", idempotency_key="k"),
        ]
    )
    session.commit()

    assert len(session.scalars(select(Booking)).all()) == 2


def test_idempotency_key_is_unique_per_diner(session):
    table = _restaurant_with_table(session)
    session.add_all([_booking(table, idempotency_key="k"), _booking(table, idempotency_key="k")])

    with pytest.raises(IntegrityError):
        session.commit()


def test_booking_table_must_belong_to_the_restaurant(session):
    table = _restaurant_with_table(session)
    other = _restaurant_with_table(session, name="Elsewhere")
    session.add(_booking(table, restaurant_id=other.restaurant_id))

    with pytest.raises(IntegrityError):
        session.commit()


def test_booking_must_end_after_it_starts(session):
    session.add(_booking(_restaurant_with_table(session), ends_at=STARTS))

    with pytest.raises(IntegrityError):
        session.commit()


def test_order_booking_must_be_at_the_same_restaurant(session):
    table = _restaurant_with_table(session)
    other = _restaurant_with_table(session, name="Elsewhere")
    booking = _booking(table)
    session.add(booking)
    session.flush()
    session.add(Order(restaurant_id=other.restaurant_id, booking_id=booking.id, items=[]))

    with pytest.raises(IntegrityError):
        session.commit()


def test_order_without_a_booking_is_allowed(session):
    table = _restaurant_with_table(session)
    session.add(Order(restaurant_id=table.restaurant_id, booking_id=None, items=[]))
    session.commit()

    assert session.scalars(select(Order)).one().booking_id is None


def test_table_must_have_seats(session):
    restaurant = Restaurant(name="Chez Test")
    session.add(restaurant)
    session.flush()
    session.add(Table(restaurant_id=restaurant.id, label="T1", seats=0))

    with pytest.raises(IntegrityError):
        session.commit()


def test_booking_must_have_a_party(session):
    session.add(_booking(_restaurant_with_table(session), party_size=0))

    with pytest.raises(IntegrityError):
        session.commit()


def test_table_labels_are_unique_per_restaurant(session):
    first = _restaurant_with_table(session)
    _restaurant_with_table(session, name="Elsewhere")  # same label, other restaurant: allowed
    session.commit()

    session.add(Table(restaurant_id=first.restaurant_id, label="T1", seats=2))
    with pytest.raises(IntegrityError):
        session.commit()
