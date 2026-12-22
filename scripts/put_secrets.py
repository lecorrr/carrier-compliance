"""Stores the production secrets in AWS Parameter Store. Asks for what only you have, makes up
the rest, and never prints a value. Run again, it only fills in what is missing.

    python -m scripts.put_secrets
    python -m scripts.put_secrets --replace openai_api_key

A running function keeps what it read when it started. After replacing a secret, release a new
version: that starts every function anew.
"""

import argparse
import asyncio
import base64
import secrets
from collections.abc import Awaitable, Callable
from getpass import getpass

import asyncpg
import boto3
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError

from carrier_compliance.db.engine import tls_for
from scripts.database import APP_ROLE, set_login

PREFIX = "/carrier-compliance/prod"


class Secrets:
    def __init__(self) -> None:
        self._ssm = boto3.client("ssm")

    def names(self) -> set[str]:
        pages = self._ssm.get_paginator("get_parameters_by_path").paginate(Path=PREFIX)
        return {item["Name"].rsplit("/", 1)[1] for page in pages for item in page["Parameters"]}

    def read(self, name: str) -> str:
        answer = self._ssm.get_parameter(Name=f"{PREFIX}/{name}", WithDecryption=True)
        return answer["Parameter"]["Value"]

    def write(self, name: str, value: str) -> None:
        self._ssm.put_parameter(
            Name=f"{PREFIX}/{name}", Value=value, Type="SecureString", Overwrite=True
        )
        print("stored:", name)


def owner_database_url(_stored: Secrets) -> str:
    text = getpass("Connection string of the role that will own the tables (hidden): ").strip()
    try:
        url = make_url(text)
    except ArgumentError:
        raise SystemExit("that is not a connection string") from None
    if not (url.host and url.username and url.password and url.database):
        raise SystemExit("expected postgresql://user:password@host/database")
    if "-pooler." in url.host:
        raise SystemExit("use the direct connection string, the one without -pooler in the host")
    asyncio.run(_connect_and(url, lambda connection: connection.execute("SELECT 1")))
    return text


def database_url(stored: Secrets) -> str:
    """Makes the application's own role, which cannot get around row-level security."""
    owner = make_url(stored.read("owner_database_url"))
    password = secrets.token_hex(24)
    asyncio.run(_connect_and(owner, lambda connection: set_login(connection, APP_ROLE, password)))
    return owner.set(username=APP_ROLE, password=password).render_as_string(hide_password=False)


async def _connect_and(url: URL, work: Callable[[asyncpg.Connection], Awaitable[object]]) -> None:
    try:
        connection = await asyncpg.connect(
            host=url.host,
            port=url.port or 5432,
            user=url.username,
            password=url.password,
            database=url.database,
            ssl=tls_for(str(url.host)),
            timeout=30,
        )
    except (OSError, asyncpg.PostgresError) as error:
        raise SystemExit(f"cannot connect to {url.host}: {error}") from None
    try:
        await work(connection)
    finally:
        await connection.close()


def openai_api_key(_stored: Secrets) -> str:
    key = getpass("OpenAI API key (hidden): ").strip()
    if not key:
        raise SystemExit("no key given")
    return key


# In this order: the application's role is made with the owner's connection.
MAKERS: dict[str, Callable[[Secrets], str]] = {
    "owner_database_url": owner_database_url,
    "database_url": database_url,
    "jwt_key": lambda _stored: secrets.token_hex(32),
    "sealing_key": lambda _stored: base64.b64encode(secrets.token_bytes(32)).decode(),
    "openai_api_key": openai_api_key,
}


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--replace",
        choices=[name for name in MAKERS if name != "sealing_key"],
        help="sealing_key is not offered: stored webhook secrets could no longer be read",
    )
    replace = parser.parse_args().replace
    account = boto3.client("sts").get_caller_identity()["Account"]
    print(f"AWS account {account}, region {boto3.session.Session().region_name}")
    stored = Secrets()
    known = stored.names()
    for name in [replace] if replace else [name for name in MAKERS if name not in known]:
        stored.write(name, MAKERS[name](stored))
    if replace:
        print("Release a new version now, so that every function reads it.")
    else:
        print("all there:", ", ".join(MAKERS))


if __name__ == "__main__":
    main()
