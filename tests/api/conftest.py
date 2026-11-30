"""The real app against in-memory SQLite, fakeredis and moto SQS; only the JWT verifier is faked."""

import uuid
from datetime import UTC, datetime, timedelta

import boto3
import fakeredis
import pytest
from fastapi.testclient import TestClient
from moto import mock_aws
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from services.api.deps import Clients
from services.api.main import create_app
from services.shared.auth import Group, InvalidTokenError, JwksUnavailableError, Principal

RESTAURANT_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
OTHER_RESTAURANT_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")
DAY = datetime.now(UTC).date() + timedelta(days=7)  # inside the booking horizon
QUEUE_NAME = "re-served-worker"

TOKENS = {
    "diner": Principal("diner-1", frozenset({Group.DINERS}), None),
    "other-diner": Principal("diner-2", frozenset({Group.DINERS}), None),
    "staff": Principal("staff-1", frozenset({Group.RESTAURANTS}), str(RESTAURANT_ID)),
    "other-staff": Principal("staff-2", frozenset({Group.RESTAURANTS}), str(OTHER_RESTAURANT_ID)),
}


class FakeVerifier:
    """Stands in for Cognito's JWKS; TokenVerifier itself is tested in tests/test_auth.py."""

    jwks_down = False

    def verify(self, token: str) -> Principal:
        if self.jwks_down:
            raise JwksUnavailableError("jwks unreachable")
        if token not in TOKENS:
            raise InvalidTokenError("unknown token")
        return TOKENS[token]


def auth(name: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {name}"}


@pytest.fixture
def sqs():
    with mock_aws():
        yield boto3.client("sqs", region_name="us-west-2")


@pytest.fixture
def queue_url(sqs) -> str:
    return sqs.create_queue(QueueName=QUEUE_NAME)["QueueUrl"]


@pytest.fixture
def redis():
    return fakeredis.FakeRedis()


@pytest.fixture
def verifier():
    return FakeVerifier()


def _clients(sqs, queue_url, redis, verifier) -> Clients:
    engine = create_engine(
        "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
    )
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    return Clients(
        engine=engine,
        session_factory=sessionmaker(engine, expire_on_commit=False),
        redis=redis,
        sqs=sqs,
        queue_url=queue_url,
        verifier=verifier,
    )


@pytest.fixture
def client(sqs, queue_url, redis, verifier):
    app = create_app(lambda: _clients(sqs, queue_url, redis, verifier))
    with TestClient(app) as client:
        yield client


@pytest.fixture
def restaurant(client) -> dict:
    """The staff member's restaurant with a two-seat and a six-seat table."""
    body = {
        "name": "Chez Test",
        "timezone": "Europe/London",
        "tables": [{"label": "T2", "seats": 2}, {"label": "T6", "seats": 6}],
    }
    response = client.post("/restaurants", json=body, headers=auth("staff"))
    assert response.status_code == 200
    return response.json()
