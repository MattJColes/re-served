"""Cognito pre-token-generation trigger (V2): copy ``custom:restaurant_id`` into access tokens.

``services.shared.auth`` reads the claim from the access token, which Cognito does not
fill with custom attributes on its own. Users without the attribute get no claim.
"""

from typing import Any

RESTAURANT_ID_CLAIM = "custom:restaurant_id"


def handler(event: dict[str, Any], _context: object) -> dict[str, Any]:
    restaurant_id = event["request"]["userAttributes"].get(RESTAURANT_ID_CLAIM)
    if restaurant_id:
        event["response"]["claimsAndScopeOverrideDetails"] = {
            "accessTokenGeneration": {"claimsToAddOrOverride": {RESTAURANT_ID_CLAIM: restaurant_id}}
        }
    return event
