"""SQS message bodies on the worker queue, discriminated by ``kind``.

Producers send ``model.model_dump_json()``; the worker calls ``parse_message(body)``.
"""

from datetime import UTC, date, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt, TypeAdapter


class _Message(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BookingReminder(_Message):
    """Email the diner (looked up in Cognito by ``diner_sub``) about an upcoming booking."""

    kind: Literal["booking_reminder"] = "booking_reminder"
    booking_id: UUID
    restaurant_id: UUID
    diner_sub: str
    starts_at: AwareDatetime


class OrderItem(_Message):
    name: str = Field(min_length=1, max_length=200)
    quantity: PositiveInt
    notes: str | None = Field(default=None, max_length=500)


class KitchenOrder(_Message):
    """Turn a stored order into a kitchen ticket."""

    kind: Literal["kitchen_order"] = "kitchen_order"
    order_id: UUID
    restaurant_id: UUID
    booking_id: UUID | None = None
    items: list[OrderItem] = Field(min_length=1)
    placed_at: AwareDatetime


class CoversReport(_Message):
    """Write each restaurant's covers for ``report_date`` as CSV to the report bucket.

    The EventBridge schedule sends ``<aws.scheduler.scheduled-time>`` as ``scheduled_at``.
    """

    kind: Literal["covers_report"] = "covers_report"
    scheduled_at: AwareDatetime

    @property
    def report_date(self) -> date:
        """The UTC day before the scheduled run."""
        return self.scheduled_at.astimezone(UTC).date() - timedelta(days=1)


WorkerMessage = Annotated[
    BookingReminder | KitchenOrder | CoversReport, Field(discriminator="kind")
]
_adapter: TypeAdapter[WorkerMessage] = TypeAdapter(WorkerMessage)


def parse_message(body: str | bytes) -> BookingReminder | KitchenOrder | CoversReport:
    """Validate an SQS body; raises ``pydantic.ValidationError`` on anything malformed."""
    return _adapter.validate_json(body)
