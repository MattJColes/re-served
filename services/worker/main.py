"""SQS consumer: sends booking reminders, tickets kitchen orders and writes the covers report.

Run with ``python -m services.worker.main``. A message is deleted only after its handler
succeeds; anything else is left on the queue for redelivery (and, eventually, the DLQ).
"""

import json
import logging
import signal
import sys
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from types import FrameType
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import ValidationError
from sqlalchemy.orm import Session, sessionmaker

from services.shared.db import make_engine, make_session_factory
from services.shared.messages import BookingReminder, CoversReport, KitchenOrder, parse_message
from services.shared.settings import WorkerSettings
from services.worker import handlers

log = logging.getLogger("services.worker")

WAIT_TIME_S = 20
BACKOFF_BASE_S = 1.0
BACKOFF_MAX_S = 60.0
# The read timeout must outlast the long poll.
AWS_CONFIG = Config(
    connect_timeout=5,
    read_timeout=WAIT_TIME_S + 10,
    retries={"max_attempts": 3, "mode": "standard"},
)


class Settings(WorkerSettings):
    cognito_user_pool_id: str | None = None  # needed only for booking reminders


class JsonFormatter(logging.Formatter):
    """One JSON object per line. Callers must never put PII in ``extra`` fields."""

    _RESERVED = frozenset(vars(logging.LogRecord("", 0, "", 0, "", None, None))) | {"message"}

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        entry |= {k: v for k, v in vars(record).items() if k not in self._RESERVED}
        return json.dumps(entry, default=str)


@dataclass(frozen=True, slots=True)
class Clients:
    sqs: Any
    ses: Any
    s3: Any
    cognito: Any


def make_clients(region: str) -> Clients:
    session = boto3.session.Session(region_name=region)
    return Clients(
        sqs=session.client("sqs", config=AWS_CONFIG),
        ses=session.client("ses", config=AWS_CONFIG),
        s3=session.client("s3", config=AWS_CONFIG),
        cognito=session.client("cognito-idp", config=AWS_CONFIG),
    )


def _error_fields(e: Exception) -> dict[str, str]:
    """Exception messages can echo request values (emails, names), so log only type and code."""
    fields = {"error": type(e).__name__}
    if isinstance(e, ClientError):
        fields["error_code"] = e.response.get("Error", {}).get("Code", "")
    return fields


class Worker:
    def __init__(
        self, settings: Settings, clients: Clients, sessions: sessionmaker[Session]
    ) -> None:
        self._settings = settings
        self._clients = clients
        self._sessions = sessions
        self._stopping = threading.Event()
        self._failed_receives = 0

    def stop(self, signum: int = signal.SIGTERM, _frame: FrameType | None = None) -> None:
        """Finish the message in hand, then stop polling."""
        log.info("shutdown requested", extra={"signal": signal.Signals(signum).name})
        self._stopping.set()

    def run(self) -> None:
        log.info("worker started")
        while not self._stopping.is_set():
            if not self.poll_once():
                self._failed_receives += 1
                delay = min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** min(self._failed_receives, 6))
                self._stopping.wait(delay)  # returns early on shutdown
            else:
                self._failed_receives = 0
        log.info("worker stopped")

    def poll_once(self) -> bool:
        """Receive and process one batch; return False if the receive failed."""
        try:
            response = self._clients.sqs.receive_message(
                QueueUrl=self._settings.queue_url,
                MaxNumberOfMessages=10,
                WaitTimeSeconds=WAIT_TIME_S,
                MessageSystemAttributeNames=["ApproximateReceiveCount"],
            )
        except (BotoCoreError, ClientError) as e:
            # botocore has already retried; run() backs off before the next poll.
            log.error("receive failed", extra=_error_fields(e))
            return False
        for message in response.get("Messages", []):
            if self._stopping.is_set():
                break  # unprocessed messages reappear after their visibility timeout
            self.process(message)
        return True

    def process(self, message: dict[str, Any]) -> None:
        fields = {
            "message_id": message["MessageId"],
            "receive_count": message.get("Attributes", {}).get("ApproximateReceiveCount"),
        }
        try:
            parsed = parse_message(message["Body"])
        except ValidationError as e:
            # The body may hold PII, so log only where validation failed.
            locations = [".".join(map(str, err["loc"])) for err in e.errors()]
            log.error("unparseable message", extra=fields | {"invalid_fields": locations})
            return
        fields["kind"] = parsed.kind
        try:
            self.handle(parsed)
        except Exception as e:
            log.error("handler failed", extra=fields | _error_fields(e))
            return
        try:
            self._clients.sqs.delete_message(
                QueueUrl=self._settings.queue_url, ReceiptHandle=message["ReceiptHandle"]
            )
        except (BotoCoreError, ClientError) as e:
            log.error("delete failed", extra=fields | _error_fields(e))
            return
        log.info("message processed", extra=fields)

    def handle(self, message: BookingReminder | KitchenOrder | CoversReport) -> None:
        match message:
            case BookingReminder():
                handlers.send_reminder(
                    message,
                    sessions=self._sessions,
                    cognito=self._clients.cognito,
                    ses=self._clients.ses,
                    user_pool_id=self._settings.cognito_user_pool_id,
                    sender_email=self._settings.sender_email,
                )
            case KitchenOrder():
                handlers.ticket_order(message, sessions=self._sessions)
            case CoversReport():
                handlers.write_covers_report(
                    message,
                    sessions=self._sessions,
                    s3=self._clients.s3,
                    bucket=self._settings.report_bucket,
                )


def main() -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])

    settings = Settings()
    worker = Worker(
        settings, make_clients(settings.aws_region), make_session_factory(make_engine(settings))
    )
    signal.signal(signal.SIGTERM, worker.stop)
    signal.signal(signal.SIGINT, worker.stop)
    worker.run()


if __name__ == "__main__":
    main()
