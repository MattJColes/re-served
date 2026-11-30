"""SQLAlchemy engine and session factory for the RDS Postgres database."""

from sqlalchemy import URL, Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker

from services.shared.settings import Settings


def database_url(settings: Settings) -> URL:
    return URL.create(
        "postgresql+psycopg",
        username=settings.db_user,
        password=settings.db_password.get_secret_value(),
        host=settings.db_host,
        port=settings.db_port,
        database=settings.db_name,
    )


def make_engine(settings: Settings) -> Engine:
    """Connections are lazy, TLS-only with the server certificate and host name verified
    against the RDS CA bundle, and time-bounded at connect, checkout and per statement."""
    return create_engine(
        database_url(settings),
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_s,
        pool_pre_ping=True,
        connect_args={
            "connect_timeout": settings.db_connect_timeout_s,
            "sslmode": "verify-full",
            "sslrootcert": str(settings.db_ssl_root_cert),
            "options": f"-c statement_timeout={settings.db_statement_timeout_ms}",
        },
    )


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)
