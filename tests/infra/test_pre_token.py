from infra.lambdas.pre_token.handler import handler
from services.shared.auth import RESTAURANT_ID_CLAIM


def _event(attributes: dict[str, str]) -> dict:
    return {
        "version": "2",
        "triggerSource": "TokenGeneration_Authentication",
        "request": {"userAttributes": {"sub": "user-1", **attributes}, "scopes": []},
        "response": {"claimsAndScopeOverrideDetails": None},
    }


def test_copies_restaurant_id_into_access_token_claims():
    out = handler(_event({RESTAURANT_ID_CLAIM: "r-42"}), None)

    claims = out["response"]["claimsAndScopeOverrideDetails"]["accessTokenGeneration"]
    assert claims == {"claimsToAddOrOverride": {RESTAURANT_ID_CLAIM: "r-42"}}


def test_leaves_tokens_alone_without_a_restaurant_id():
    out = handler(_event({}), None)

    assert out["response"]["claimsAndScopeOverrideDetails"] is None
