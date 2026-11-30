import pytest
from sqlalchemy import event

from services.shared.db import make_engine, make_session_factory
from services.shared.settings import Settings


def _settings(**overrides) -> Settings:
    values = {"queue_url": "q", "db_host": "db.internal", "db_user": "app", "db_password": "pw"}
    return Settings(**{**values, **overrides})


def test_engine_pool_is_sized_from_settings():
    engine = make_engine(_settings(db_pool_size=7))  # lazy: does not connect

    assert engine.pool.size() == 7


def test_engine_url_is_built_from_settings():
    url = make_engine(_settings(db_port=6543, db_name="reservations", db_password="p@ss/word")).url

    assert (url.drivername, url.username, url.password, url.host, url.port, url.database) == (
        "postgresql+psycopg",
        "app",
        "p@ss/word",
        "db.internal",
        6543,
        "reservations",
    )


class _StopBeforeConnecting(Exception):
    pass


def test_connections_verify_the_server_certificate_and_bound_their_time():
    engine = make_engine(
        _settings(db_connect_timeout_s=7, db_statement_timeout_ms=1234, db_ssl_root_cert="/ca.pem")
    )
    captured = {}

    @event.listens_for(engine, "do_connect")
    def capture(dialect, conn_rec, cargs, cparams):
        captured.update(cparams)
        raise _StopBeforeConnecting

    with pytest.raises(_StopBeforeConnecting):
        engine.connect()

    assert (
        captured["sslmode"],
        captured["sslrootcert"],
        captured["connect_timeout"],
        captured["options"],
    ) == (
        "verify-full",
        "/ca.pem",
        7,
        "-c statement_timeout=1234",
    )


def test_sessions_keep_loaded_attributes_after_commit():
    factory = make_session_factory(make_engine(_settings()))

    with factory() as session:
        assert session.expire_on_commit is False


def test_default_root_cert_is_the_bundled_rds_ca():
    path = _settings().db_ssl_root_cert

    assert (path.name, path.read_text().count("BEGIN CERTIFICATE") > 0) == (
        "global-bundle.pem",
        True,
    )
