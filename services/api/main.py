"""FastAPI app for re-served: wiring, middleware and the health check."""

import logging
import time
from collections.abc import Callable
from contextlib import asynccontextmanager

import boto3
import redis
from botocore.config import Config
from fastapi import FastAPI, Request
from sqlalchemy import text
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from services.api.bookings import router as bookings_router
from services.api.deps import Clients, SessionDep
from services.api.errors import ApiError, install_error_handlers
from services.api.logs import configure_logging
from services.api.orders import router as orders_router
from services.api.restaurants import router as restaurants_router
from services.shared.auth import TokenVerifier, cognito_issuer
from services.shared.db import make_engine, make_session_factory
from services.shared.models import create_schema
from services.shared.settings import ApiSettings

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 64 * 1024


def build_clients(settings: ApiSettings) -> Clients:
    engine = make_engine(settings)
    return Clients(
        engine=engine,
        session_factory=make_session_factory(engine),
        redis=redis.from_url(
            settings.redis_url,
            password=(
                settings.redis_auth_token.get_secret_value() if settings.redis_auth_token else None
            ),
            socket_timeout=settings.redis_timeout_s,
            socket_connect_timeout=settings.redis_timeout_s,
        ),
        sqs=boto3.client(
            "sqs",
            region_name=settings.aws_region,
            config=Config(
                connect_timeout=2, read_timeout=3, retries={"mode": "standard", "max_attempts": 3}
            ),
        ),
        queue_url=settings.queue_url,
        verifier=TokenVerifier(
            issuer=cognito_issuer(settings.aws_region, settings.cognito_user_pool_id),
            client_ids=settings.allowed_client_ids,
            timeout_s=settings.jwks_timeout_s,
        ),
    )


class BodySizeLimit:
    """Reject request bodies over ``MAX_BODY_BYTES``, declared or streamed, with 413."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > MAX_BODY_BYTES):
            return await _too_large(send)

        received = 0

        async def limited() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_BODY_BYTES:
                    raise ApiError(413, "payload_too_large", "request body is too large")
            return message

        await self.app(scope, limited, send)


async def _too_large(send: Send) -> None:
    body = b'{"error":{"code":"payload_too_large","message":"request body is too large"}}'
    await send(
        {
            "type": "http.response.start",
            "status": 413,
            "headers": [(b"content-type", b"application/json")],
        }
    )
    await send({"type": "http.response.body", "body": body})


def create_app(make_clients: Callable[[], Clients] | None = None) -> FastAPI:
    """Build the app. At startup it builds its clients (from ``ApiSettings`` unless
    ``make_clients`` is given) and creates missing tables; at shutdown it closes them."""
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        clients = make_clients() if make_clients else build_clients(ApiSettings())
        # shortcut: tables are created at startup; run migrations as a deploy step once they exist.
        create_schema(clients.engine)
        app.state.clients = clients
        yield
        clients.redis.close()
        clients.engine.dispose()

    app = FastAPI(lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None)
    install_error_handlers(app)
    app.add_middleware(BodySizeLimit)
    app.include_router(restaurants_router)
    app.include_router(bookings_router)
    app.include_router(orders_router)

    @app.middleware("http")
    async def log_request(request: Request, call_next):
        started = time.perf_counter()
        response = await call_next(request)
        logger.info(
            "request",
            extra={
                "method": request.method,
                "route": getattr(request.scope.get("route"), "path", None),
                "status": response.status_code,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            },
        )
        return response

    @app.get("/health")
    def health(session: SessionDep) -> dict[str, str]:
        """Readiness: a task that cannot reach the database cannot serve any booking, so the
        load balancer should stop routing to it until the database answers again."""
        session.execute(text("SELECT 1"))
        return {"status": "ok"}

    return app


app = create_app()
