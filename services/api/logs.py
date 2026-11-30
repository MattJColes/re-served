"""JSON log lines on stdout for CloudWatch Logs. Never log tokens, emails or request bodies."""

import json
import logging
from datetime import UTC, datetime

# Extra keys allowed onto a log line; anything else passed via ``extra`` is dropped.
FIELDS = (
    "method",
    "route",
    "status",
    "duration_ms",
    "booking_id",
    "order_id",
    "restaurant_id",
    "error_type",
    "traceback",
)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        line.update({k: getattr(record, k) for k in FIELDS if hasattr(record, k)})
        return json.dumps(line, default=str)


def configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # uvicorn installs its own text handlers; route them through ours instead. Its access log
    # would repeat each request with the query string, so the api's request log replaces it.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.propagate = True
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
