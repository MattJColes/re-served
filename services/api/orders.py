"""Restaurant staff place kitchen orders; the worker turns each into a kitchen ticket."""

import logging
import uuid
from datetime import UTC, datetime
from typing import Annotated

from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from services.api.deps import ClientsDep, SessionDep, StaffRestaurantDep, utc
from services.api.errors import ApiError, not_found
from services.shared.messages import KitchenOrder, OrderItem
from services.shared.models import Booking, Order, OrderStatus, Restaurant

logger = logging.getLogger(__name__)
router = APIRouter()

# Order ids derive from (restaurant, Idempotency-Key), so the primary key makes retries safe.
_ORDER_IDS = uuid.UUID("6f1c2a4e-8d0b-4c55-9a39-2b7e5d1f0c84")


class OrderIn(BaseModel):
    booking_id: uuid.UUID | None = None
    items: list[OrderItem] = Field(min_length=1, max_length=100)


class OrderOut(BaseModel):
    id: uuid.UUID
    restaurant_id: uuid.UUID
    booking_id: uuid.UUID | None
    items: list[OrderItem]
    status: OrderStatus
    created_at: datetime

    @classmethod
    def of(cls, o: Order) -> "OrderOut":
        return cls(
            id=o.id,
            restaurant_id=o.restaurant_id,
            booking_id=o.booking_id,
            items=[OrderItem.model_validate(i) for i in o.items],
            status=o.status,
            created_at=utc(o.created_at),
        )


def _store(session: Session, order_id: uuid.UUID, restaurant_id: uuid.UUID, body: OrderIn) -> Order:
    """Insert the order, or return the one an earlier request with the same key stored."""
    if (existing := session.get(Order, order_id)) is not None:
        return existing
    if session.get(Restaurant, restaurant_id) is None:
        raise not_found("restaurant")
    if body.booking_id is not None and not session.scalar(
        select(Booking.id).where(
            Booking.id == body.booking_id, Booking.restaurant_id == restaurant_id
        )
    ):
        raise not_found("booking")
    order = Order(
        id=order_id,
        restaurant_id=restaurant_id,
        booking_id=body.booking_id,
        items=[i.model_dump(mode="json") for i in body.items],
        created_at=datetime.now(UTC),
    )
    session.add(order)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()  # a concurrent retry with the same key inserted it first
        if (existing := session.get(Order, order_id)) is None:
            raise
        return existing
    return order


@router.post("/orders", status_code=201, responses={503: {"description": "Not yet queued"}})
def create_order(
    body: OrderIn,
    restaurant_id: StaffRestaurantDep,
    session: SessionDep,
    clients: ClientsDep,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
) -> OrderOut:
    """Store the order and queue it for the kitchen. Retrying with the same Idempotency-Key
    returns the stored order and, until the kitchen has ticketed it, queues it again."""
    order_id = uuid.uuid5(_ORDER_IDS, f"{restaurant_id}:{idempotency_key}")
    order = _store(session, order_id, restaurant_id, body)
    out = OrderOut.of(order)
    if (out.booking_id, out.items) != (body.booking_id, body.items):
        raise ApiError(409, "idempotency_conflict", "Idempotency-Key was used for another order")

    # A RECEIVED order may not have reached the queue yet; the worker skips ones it has
    # already ticketed, so sending it again is safe.
    if order.status == OrderStatus.RECEIVED:
        message = KitchenOrder(
            order_id=out.id,
            restaurant_id=out.restaurant_id,
            booking_id=out.booking_id,
            items=out.items,
            placed_at=out.created_at,
        )
        try:
            clients.sqs.send_message(
                QueueUrl=clients.queue_url, MessageBody=message.model_dump_json()
            )
        except (BotoCoreError, ClientError) as e:
            logger.error(
                "kitchen order not queued",
                extra={"order_id": order.id, "error_type": type(e).__name__},
            )
            return JSONResponse(
                {
                    "error": {
                        "code": "queue_unavailable",
                        "message": "order saved but not sent to the kitchen; retry with the "
                        "same Idempotency-Key",
                        "order_id": str(order.id),
                    }
                },
                status_code=503,
                headers={"Retry-After": "5"},
            )
    return out


@router.get("/orders/{order_id}")
def get_order(
    order_id: uuid.UUID, restaurant_id: StaffRestaurantDep, session: SessionDep
) -> OrderOut:
    order = session.get(Order, order_id)
    if order is None or order.restaurant_id != restaurant_id:
        raise not_found("order")
    return OrderOut.of(order)
