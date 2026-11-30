"""Verify Cognito access tokens against the user pool's JWKS.

API Gateway's JWT authorizer already checks every request; the api verifies again so it
never trusts headers forwarded by the ALB on their own.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum

import jwt

# Copied into access tokens by the user pool's pre-token-generation trigger.
RESTAURANT_ID_CLAIM = "custom:restaurant_id"


class Group(StrEnum):
    DINERS = "diners"
    RESTAURANTS = "restaurants"


@dataclass(frozen=True, slots=True)
class Principal:
    sub: str
    groups: frozenset[Group]
    restaurant_id: str | None


class InvalidTokenError(Exception):
    """The token is malformed, forged, expired or not for this app: answer 401."""


class JwksUnavailableError(Exception):
    """The pool's signing keys could not be fetched: answer 503, not 401."""


def cognito_issuer(region: str, user_pool_id: str) -> str:
    return f"https://cognito-idp.{region}.amazonaws.com/{user_pool_id}"


class TokenVerifier:
    """Create one per process: it caches the JWKS between requests."""

    def __init__(
        self,
        *,
        issuer: str,
        client_id: str | None = None,
        client_ids: Iterable[str] = (),
        timeout_s: float = 3.0,
    ) -> None:
        """Accept access tokens from ``client_id`` and every id in ``client_ids``."""
        self._issuer = issuer
        self._client_ids = frozenset(client_ids) | ({client_id} if client_id else set())
        if not self._client_ids:
            raise ValueError("at least one app client id is required")
        self._jwks = jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json", timeout=timeout_s)

    def verify(self, token: str) -> Principal:
        """Return the token's principal.

        Raises:
            InvalidTokenError: forged, expired, malformed or for another app client.
            JwksUnavailableError: the signing keys could not be fetched.
        """
        try:
            key = self._jwks.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=self._issuer,
                options={"require": ["exp", "iat", "iss", "sub", "token_use", "client_id"]},
            )
        except jwt.PyJWKClientConnectionError as e:
            raise JwksUnavailableError(str(e)) from e
        except jwt.PyJWTError as e:
            raise InvalidTokenError(str(e)) from e

        if (
            claims["token_use"] != "access"
            or not isinstance(claims["client_id"], str)
            or claims["client_id"] not in self._client_ids
        ):
            raise InvalidTokenError("not an access token for this app client")
        groups = claims.get("cognito:groups", [])
        restaurant_id = claims.get(RESTAURANT_ID_CLAIM)
        if not isinstance(groups, list) or not isinstance(restaurant_id, str | None):
            raise InvalidTokenError("malformed group or restaurant claims")
        return Principal(
            sub=claims["sub"],
            groups=frozenset(Group(g) for g in groups if g in Group),
            restaurant_id=restaurant_id,
        )
