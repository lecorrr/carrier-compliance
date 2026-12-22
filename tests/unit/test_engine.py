import ssl
from typing import Any

import pytest

from carrier_compliance.core.errors import ConfigError
from carrier_compliance.db import engine as module
from carrier_compliance.db.engine import open_engine

HOSTED = "postgresql://app:p%40ss@ep-1.eu-central-1.aws.neon.tech/db"


@pytest.fixture
def given(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """What reaches the driver."""
    seen: dict[str, Any] = {}

    def record(url: Any, **options: Any) -> None:
        seen.update(options, url=url)

    monkeypatch.setattr(module, "create_async_engine", record)
    return seen


@pytest.mark.parametrize(
    "query", ["", "?sslmode=require&channel_binding=require", "?sslmode=disable"]
)
def test_a_hosted_database_is_only_reached_with_a_verified_certificate(
    given: dict[str, Any], query: str
) -> None:
    open_engine(HOSTED + query, pool_size=2)
    tls = given["connect_args"]["ssl"]
    assert isinstance(tls, ssl.SSLContext)
    assert tls.check_hostname
    assert tls.verify_mode is ssl.CERT_REQUIRED
    assert given["url"].drivername == "postgresql+asyncpg"
    assert given["url"].password == "p@ss"
    assert not given["url"].query
    assert given["pool_size"] == 2


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_a_database_on_this_machine_needs_no_certificate(given: dict[str, Any], host: str) -> None:
    open_engine(f"postgresql+asyncpg://app:secret@{host}:55440/db")
    assert given["connect_args"] == {"ssl": False}


@pytest.mark.parametrize("url", ["mysql://app:secret@host/db", "postgresql:///db", "secret"])
def test_a_wrong_url_is_refused_without_repeating_it(url: str) -> None:
    with pytest.raises(ConfigError, match="database URL") as refused:
        open_engine(url)
    assert "secret" not in str(refused.value)
