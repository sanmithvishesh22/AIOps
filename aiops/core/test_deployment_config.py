from aiops.core.config import _timescale_dsn


def test_explicit_dsn_takes_precedence():
    assert _timescale_dsn({
        "TIMESCALE_DSN": "postgresql://explicit/db",
        "POSTGRES_USER": "ignored",
        "POSTGRES_PASSWORD": "ignored",
        "POSTGRES_DB": "ignored",
    }) == "postgresql://explicit/db"


def test_secret_components_form_encoded_in_cluster_dsn():
    assert _timescale_dsn({
        "POSTGRES_USER": "user@example",
        "POSTGRES_PASSWORD": "p@ss:/word",
        "POSTGRES_DB": "aiops/db",
    }) == "postgresql://user%40example:p%40ss%3A%2Fword@timescaledb.aiops:5432/aiops%2Fdb"


def test_missing_secret_components_fail_closed():
    import pytest

    with pytest.raises(ValueError, match="not configured"):
        _timescale_dsn({})
    with pytest.raises(ValueError, match="not configured"):
        _timescale_dsn({"POSTGRES_USER": "u", "POSTGRES_DB": "db"})  # no password
