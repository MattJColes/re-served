"""Runtime configuration, read from environment variables (names are case-insensitive).

The DB_* values and REDIS_AUTH_TOKEN come from DataStack secrets: ECS injects each one with
``ecs.Secret.from_secrets_manager(db_secret, "<key>")``, so no secret lives in code or config.
"""

from pathlib import Path

from pydantic import Field, PositiveFloat, PositiveInt, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Shared by the api and the worker."""

    model_config = SettingsConfigDict(frozen=True)

    aws_region: str = "us-west-2"
    queue_url: str

    db_host: str
    db_port: PositiveInt = 5432
    db_name: str = "reserved"
    db_user: str
    db_password: SecretStr
    db_pool_size: PositiveInt = 5
    db_max_overflow: int = Field(default=5, ge=0)
    db_pool_timeout_s: PositiveFloat = 5.0
    db_connect_timeout_s: PositiveInt = 5
    db_statement_timeout_ms: PositiveInt = 5000
    # RDS global CA bundle, baked into both images; see services/shared/certs/README.md.
    db_ssl_root_cert: Path = Path(__file__).parent / "certs" / "global-bundle.pem"


class ApiSettings(Settings):
    redis_url: str  # rediss://<redis_endpoint>:<redis_port>; ElastiCache uses TLS
    redis_auth_token: SecretStr | None = None  # Valkey AUTH, an ECS secret from Secrets Manager
    redis_timeout_s: PositiveFloat = 0.5
    cognito_user_pool_id: str
    cognito_client_id: str | None = None  # a single app client, as older deployments set it
    cognito_client_ids: str = ""  # comma-separated app client ids; adds to cognito_client_id
    jwks_timeout_s: PositiveFloat = 3.0

    @property
    def allowed_client_ids(self) -> frozenset[str]:
        ids = {c.strip() for c in self.cognito_client_ids.split(",")} | {self.cognito_client_id}
        return frozenset(c for c in ids if c)

    @model_validator(mode="after")
    def _some_client_is_allowed(self) -> "ApiSettings":
        if not self.allowed_client_ids:
            raise ValueError("set COGNITO_CLIENT_IDS (or COGNITO_CLIENT_ID)")
        return self


class WorkerSettings(Settings):
    report_bucket: str
    sender_email: str
