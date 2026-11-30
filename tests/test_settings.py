import pytest
from pydantic import ValidationError

from services.shared.settings import ApiSettings


def test_api_settings_read_from_environment(monkeypatch):
    env = {
        "QUEUE_URL": "https://sqs.us-west-2.amazonaws.com/123456789012/work",
        "DB_HOST": "db.internal",
        "DB_USER": "app",
        "DB_PASSWORD": "from-secrets-manager",
        "DB_POOL_SIZE": "7",
        "REDIS_URL": "rediss://cache.internal:6379",
        "COGNITO_USER_POOL_ID": "us-west-2_abc",
        "COGNITO_CLIENT_ID": "client",
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    settings = ApiSettings()

    assert (settings.db_host, settings.db_pool_size, settings.cognito_client_id) == (
        "db.internal",
        7,
        "client",
    )
    assert "from-secrets-manager" not in repr(settings)


def test_api_settings_read_the_cache_auth_token_as_a_secret(monkeypatch):
    for key, value in {
        "QUEUE_URL": "https://sqs.us-west-2.amazonaws.com/123456789012/work",
        "DB_HOST": "db.internal",
        "DB_USER": "app",
        "DB_PASSWORD": "pw",
        "REDIS_URL": "rediss://cache.internal:6379",
        "REDIS_AUTH_TOKEN": "valkey-token",
        "COGNITO_USER_POOL_ID": "us-west-2_abc",
        "COGNITO_CLIENT_ID": "client",
    }.items():
        monkeypatch.setenv(key, value)

    settings = ApiSettings()

    assert settings.redis_auth_token.get_secret_value() == "valkey-token"
    assert "valkey-token" not in repr(settings)


def _api_env(monkeypatch, **cognito) -> None:
    for key in ("COGNITO_CLIENT_ID", "COGNITO_CLIENT_IDS"):
        monkeypatch.delenv(key, raising=False)
    for key, value in {
        "QUEUE_URL": "q",
        "DB_HOST": "db.internal",
        "DB_USER": "app",
        "DB_PASSWORD": "pw",
        "REDIS_URL": "rediss://cache.internal:6379",
        "COGNITO_USER_POOL_ID": "us-west-2_abc",
        **cognito,
    }.items():
        monkeypatch.setenv(key, value)


def test_client_ids_are_read_comma_separated_with_the_single_id(monkeypatch):
    _api_env(monkeypatch, COGNITO_CLIENT_IDS="app, smoke,", COGNITO_CLIENT_ID="legacy")

    assert ApiSettings().allowed_client_ids == {"app", "smoke", "legacy"}


def test_api_settings_without_any_client_id_are_rejected(monkeypatch):
    _api_env(monkeypatch)

    with pytest.raises(ValidationError):
        ApiSettings()
