import ssl
from typing import Any

import certifi
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from carrier_compliance.core.errors import ConfigError

_THIS_MACHINE = ("localhost", "127.0.0.1", "::1")


def tls_for(host: str) -> ssl.SSLContext | bool:
    if host in _THIS_MACHINE:
        return False
    return ssl.create_default_context(cafile=certifi.where())


def open_engine(url: str, **options: Any) -> AsyncEngine:
    """The one way to connect, for the application, the migrations and the operations.

    Takes a URL the way a provider shows it. A database that is not on this machine is only
    reached over TLS and only when its certificate checks out, whatever the URL says.
    """
    try:
        parsed = make_url(url)
    except ArgumentError:
        raise ConfigError("the database URL is not a URL") from None  # it holds a password
    if parsed.get_backend_name() != "postgresql" or not parsed.host:
        raise ConfigError("the database URL has to look like postgresql://user:password@host/name")
    address = parsed.set(drivername="postgresql+asyncpg").difference_update_query(
        ("sslmode", "channel_binding")
    )
    return create_async_engine(address, connect_args={"ssl": tls_for(parsed.host)}, **options)
