from services.api.main import build_clients
from services.shared.settings import ApiSettings
from tests.api.conftest import DAY, auth


def test_health_reports_ok_when_the_database_answers(client):
    response = client.get("/health")

    assert (response.status_code, response.json()) == (200, {"status": "ok"})


def test_missing_bearer_token_is_401(client, restaurant):
    response = client.get(f"/restaurants/{restaurant['id']}/availability?date={DAY}&party_size=2")

    assert (response.status_code, response.json()["error"]["code"]) == (401, "unauthorized")


def test_invalid_bearer_token_is_401(client, restaurant):
    response = client.get(
        f"/restaurants/{restaurant['id']}/availability?date={DAY}&party_size=2",
        headers=auth("forged"),
    )

    assert response.status_code == 401


def test_unreachable_jwks_is_503(client, restaurant, verifier):
    verifier.jwks_down = True

    response = client.get(
        f"/restaurants/{restaurant['id']}/availability?date={DAY}&party_size=2",
        headers=auth("diner"),
    )

    assert (response.status_code, response.json()["error"]["code"]) == (503, "auth_unavailable")


def test_validation_errors_are_422_without_echoing_input(client, restaurant):
    response = client.get(
        f"/restaurants/{restaurant['id']}/availability?date=not-a-date&party_size=2",
        headers=auth("diner"),
    )

    assert response.status_code == 422
    assert "not-a-date" not in response.text


def test_oversized_body_is_413(client):
    body = {"name": "x" * 70_000}

    response = client.post("/restaurants", json=body, headers=auth("staff"))

    assert response.status_code == 413


def test_streamed_oversized_body_is_413(client):
    chunks = (b"x" * 16_384 for _ in range(5))  # no Content-Length: sent chunked

    response = client.post(
        "/restaurants",
        content=chunks,
        headers={**auth("staff"), "Content-Type": "application/json"},
    )

    assert response.status_code == 413


def test_unknown_route_uses_the_error_shape(client):
    response = client.get("/nope")

    assert response.json() == {"error": {"code": "not_found", "message": "Not Found"}}


def test_the_api_publishes_no_schema_or_docs(client):
    statuses = [client.get(path).status_code for path in ("/openapi.json", "/docs", "/redoc")]

    assert statuses == [404, 404, 404]


def test_malformed_content_length_is_413(client):
    response = client.post(
        "/restaurants", content=b"{}", headers={**auth("staff"), "Content-Length": "abc"}
    )

    assert response.status_code == 413


def test_wrong_method_uses_the_error_shape(client):
    response = client.delete("/health")

    assert (response.status_code, response.json()["error"]["code"]) == (405, "method_not_allowed")


def test_cache_client_authenticates_with_the_auth_token():
    settings = ApiSettings(
        queue_url="https://sqs.us-west-2.amazonaws.com/123456789012/work",
        db_host="db.internal",
        db_user="app",
        db_password="pw",
        redis_url="rediss://cache.internal:6379",
        redis_auth_token="valkey-token",
        cognito_user_pool_id="us-west-2_abc",
        cognito_client_id="client",
    )

    clients = build_clients(settings)

    assert clients.redis.connection_pool.connection_kwargs["password"] == "valkey-token"
