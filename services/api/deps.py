"""Per-process clients and the request dependencies routes share: DB session and auth."""

import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Protocol

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis import Redis
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

from services.api.errors import ApiError
from services.shared.auth import Group, InvalidTokenError, JwksUnavailableError, Principal

_CHALLENGE = {"WWW-Authenticate": "Bearer"}


class Verifier(Protocol):
    def verify(self, token: str) -> Principal: ...


@dataclass(frozen=True, slots=True)
class Clients:
    engine: Engine
    session_factory: sessionmaker[Session]
    redis: Redis
    sqs: Any  # botocore SQS client
    queue_url: str
    verifier: Verifier


def get_clients(request: Request) -> Clients:
    return request.app.state.clients


ClientsDep = Annotated[Clients, Depends(get_clients)]


def get_session(clients: ClientsDep) -> Iterator[Session]:
    with clients.session_factory() as session:
        yield session


SessionDep = Annotated[Session, Depends(get_session)]

_bearer = HTTPBearer(auto_error=False)


def current_principal(
    clients: ClientsDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> Principal:
    if credentials is None:
        raise ApiError(401, "unauthorized", "missing bearer token", _CHALLENGE)
    try:
        return clients.verifier.verify(credentials.credentials)
    except InvalidTokenError:
        raise ApiError(401, "unauthorized", "invalid bearer token", _CHALLENGE) from None
    except JwksUnavailableError:
        raise ApiError(503, "auth_unavailable", "cannot verify tokens right now") from None


PrincipalDep = Annotated[Principal, Depends(current_principal)]


def require_diner(principal: PrincipalDep) -> Principal:
    if Group.DINERS not in principal.groups:
        raise ApiError(403, "forbidden", "diners only")
    return principal


def staff_restaurant(principal: Principal) -> uuid.UUID | None:
    """The restaurant a staff member works for, or None for anyone else."""
    if Group.RESTAURANTS not in principal.groups or principal.restaurant_id is None:
        return None
    try:
        return uuid.UUID(principal.restaurant_id)
    except ValueError:
        return None


def require_staff(principal: PrincipalDep) -> uuid.UUID:
    """Return the caller's restaurant id; 403 unless they are restaurant staff."""
    restaurant_id = staff_restaurant(principal)
    if restaurant_id is None:
        raise ApiError(403, "forbidden", "restaurant staff only")
    return restaurant_id


DinerDep = Annotated[Principal, Depends(require_diner)]
StaffRestaurantDep = Annotated[uuid.UUID, Depends(require_staff)]


def utc(value: datetime) -> datetime:
    """Stored times are UTC; SQLite hands them back naive, Postgres timestamptz aware."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)
