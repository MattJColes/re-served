import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from services.shared.auth import (
    Group,
    InvalidTokenError,
    JwksUnavailableError,
    Principal,
    TokenVerifier,
)

CLIENT_ID = "app-client"
KID = "test-key"
POOL_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(scope="module")
def issuer():
    """A stub of Cognito's JWKS endpoint: the one HTTP boundary auth crosses."""
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(POOL_KEY.public_key(), as_dict=True)
    body = json.dumps({"keys": [{**jwk, "kid": KID, "alg": "RS256", "use": "sig"}]}).encode()

    class Jwks(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/pool/.well-known/jwks.json" else 404)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Jwks)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/pool"
    server.shutdown()


def _token(issuer: str, key=POOL_KEY, **overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": issuer,
        "sub": "user-1",
        "client_id": CLIENT_ID,
        "token_use": "access",
        "iat": now,
        "exp": now + 300,
        "cognito:groups": ["restaurants", "unrelated"],
        "custom:restaurant_id": "r-1",
    }
    claims = {k: v for k, v in {**claims, **overrides}.items() if v is not None}  # None drops
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": KID})


def test_valid_access_token_yields_the_principal(issuer):
    verifier = TokenVerifier(issuer=issuer, client_id=CLIENT_ID)

    assert verifier.verify(_token(issuer)) == Principal(
        sub="user-1", groups=frozenset({Group.RESTAURANTS}), restaurant_id="r-1"
    )


def test_token_without_groups_yields_no_groups(issuer):
    verifier = TokenVerifier(issuer=issuer, client_id=CLIENT_ID)

    principal = verifier.verify(_token(issuer, **{"cognito:groups": None}))

    assert principal.groups == frozenset()


def test_diner_token_without_restaurant_claim_yields_the_principal(issuer):
    verifier = TokenVerifier(issuer=issuer, client_id=CLIENT_ID)
    token = _token(issuer, **{"cognito:groups": ["diners"], "custom:restaurant_id": None})

    assert verifier.verify(token) == Principal(
        sub="user-1", groups=frozenset({Group.DINERS}), restaurant_id=None
    )


def test_token_signed_by_another_key_is_rejected(issuer):
    forger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    verifier = TokenVerifier(issuer=issuer, client_id=CLIENT_ID)

    with pytest.raises(InvalidTokenError):
        verifier.verify(_token(issuer, key=forger))


@pytest.mark.parametrize(
    "overrides",
    [
        {"exp": int(time.time()) - 60},
        {"token_use": "id"},
        {"client_id": "other-app"},
        {"client_id": ["app-client"]},
        {"cognito:groups": "restaurants"},
        {"custom:restaurant_id": 123},
        {"iss": "https://example.invalid/another-pool"},
        *({claim: None} for claim in ("exp", "iat", "iss", "sub", "token_use", "client_id")),
    ],
)
def test_expired_foreign_or_malformed_tokens_are_rejected(issuer, overrides):
    verifier = TokenVerifier(issuer=issuer, client_id=CLIENT_ID)

    with pytest.raises(InvalidTokenError):
        verifier.verify(_token(issuer, **overrides))


def test_unreachable_jwks_is_an_outage_not_a_bad_token():
    with socket.socket() as s:  # bound but not listening: connections are refused
        s.bind(("127.0.0.1", 0))
        issuer = f"http://127.0.0.1:{s.getsockname()[1]}/pool"
        verifier = TokenVerifier(issuer=issuer, client_id=CLIENT_ID, timeout_s=1)

        with pytest.raises(JwksUnavailableError):
            verifier.verify(_token(issuer))


def test_tokens_from_any_allowed_client_are_accepted(issuer):
    verifier = TokenVerifier(issuer=issuer, client_ids={"smoke-client", CLIENT_ID})

    principal = verifier.verify(_token(issuer, client_id="smoke-client"))

    assert principal.sub == "user-1"


def test_tokens_from_a_client_outside_the_allowed_set_are_rejected(issuer):
    verifier = TokenVerifier(issuer=issuer, client_ids={"smoke-client", CLIENT_ID})

    with pytest.raises(InvalidTokenError):
        verifier.verify(_token(issuer, client_id="other-app"))


def test_a_verifier_without_client_ids_cannot_be_built(issuer):
    with pytest.raises(ValueError):
        TokenVerifier(issuer=issuer)


def test_the_single_client_id_adds_to_the_allowed_set(issuer):
    verifier = TokenVerifier(issuer=issuer, client_id=CLIENT_ID, client_ids={"smoke-client"})

    principals = [verifier.verify(_token(issuer, client_id=c)) for c in (CLIENT_ID, "smoke-client")]

    assert [p.sub for p in principals] == ["user-1", "user-1"]
