"""Real PostgreSQL and a local AWS emulator. Both skip on a laptop where they are not running
and fail in the pipeline, where they have to."""

import asyncio
import base64
import json
import os
import secrets
import socket
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import boto3
import httpx
import pytest
from sqlalchemy.engine import make_url

from carrier_compliance.api.app import create_app
from carrier_compliance.config import Settings, build_settings
from carrier_compliance.container import Container
from carrier_compliance.core.access import Role
from carrier_compliance.federal.client import FederalRegister
from carrier_compliance.migrations import upgrade
from samples.federal_stub import create_app as create_federal_stub
from tests.support.api import Client
from tests.support.clock import Clock
from tests.support.worker import Worker

APP_ROLE = "carrier_compliance_app"
PASSWORD = secrets.token_hex(16)


def required(name: str) -> str:
    """The address of a service the tests need, once it answers there."""
    value = os.environ.get(name, "")
    problem = f"nothing answers at {name}" if value else f"{name} is not set"
    if value and _answers(value):
        return value
    if os.environ.get("CI"):
        pytest.fail(f"{problem} in the pipeline")
    pytest.skip(f"{problem}; run 'make services' first")


def _answers(url: str) -> bool:
    address = urlsplit(url)
    try:
        socket.create_connection((address.hostname, address.port), timeout=2).close()
    except OSError:
        return False
    return True


@dataclass(frozen=True)
class DatabaseUrls:
    owner: str
    app: str


@pytest.fixture(scope="session")
def database_urls() -> Iterator[DatabaseUrls]:
    """A database and login roles of this run alone, so a local stack on the same server keeps
    its own. The owner is an ordinary role, as on a hosted PostgreSQL."""
    admin_url = make_url(required("TEST_DATABASE_ADMIN_URL"))
    name = f"carrier_compliance_test_{uuid4().hex[:8]}"

    def url(role: str) -> str:
        return admin_url.set(
            drivername="postgresql+asyncpg", username=role, password=PASSWORD, database=name
        ).render_as_string(hide_password=False)

    urls = DatabaseUrls(owner=url(f"{name}_owner"), app=url(f"{name}_app"))
    admin = admin_url.render_as_string(hide_password=False)
    asyncio.run(_create_database(admin, name))
    upgrade(urls.owner)
    yield urls
    asyncio.run(_drop_database(admin, name))


async def _create_database(admin_url: str, name: str) -> None:
    owner, app = f"{name}_owner", f"{name}_app"
    connection = await asyncpg.connect(admin_url)
    try:
        if not await connection.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", APP_ROLE):
            await connection.execute(f"CREATE ROLE {APP_ROLE}")
        await connection.execute(f"CREATE ROLE {owner} LOGIN PASSWORD '{PASSWORD}'")
        # A member has the application role's grants and its row-level security policies.
        await connection.execute(
            f"CREATE ROLE {app} LOGIN PASSWORD '{PASSWORD}' IN ROLE {APP_ROLE}"
        )
        await connection.execute(f"CREATE DATABASE {name} OWNER {owner}")
    finally:
        await connection.close()


async def _drop_database(admin_url: str, name: str) -> None:
    connection = await asyncpg.connect(admin_url)
    try:
        await connection.execute(f"DROP DATABASE {name} WITH (FORCE)")
        await connection.execute(f"DROP ROLE {name}_owner, {name}_app")
    finally:
        await connection.close()


@pytest.fixture(scope="session")
def aws_endpoint() -> Iterator[str]:
    endpoint = required("TEST_AWS_ENDPOINT_URL")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("AWS_ENDPOINT_URL", endpoint)
        patch.setenv("AWS_REGION", "us-east-1")
        patch.setenv("AWS_DEFAULT_REGION", "us-east-1")
        # An account of its own, so a deployed local stack and the tests do not mix.
        patch.setenv("AWS_ACCESS_KEY_ID", "111122223333")
        patch.setenv("AWS_SECRET_ACCESS_KEY", "test")
        yield endpoint


@dataclass(frozen=True)
class Resources:
    bucket: str
    bus: str
    checks_queue: str
    orders_queue: str
    announcements_queue: str


@pytest.fixture(scope="session")
def resources(aws_endpoint: str) -> Resources:
    suffix = uuid4().hex[:8]
    sqs = boto3.client("sqs")
    queues = {
        name: sqs.create_queue(QueueName=f"{name}-{suffix}")["QueueUrl"]
        for name in ("checks", "orders", "announcements")
    }
    s3 = boto3.client("s3")
    bucket = f"carrier-compliance-{suffix}"
    s3.create_bucket(Bucket=bucket)
    s3.put_bucket_versioning(Bucket=bucket, VersioningConfiguration={"Status": "Enabled"})
    events = boto3.client("events")
    bus = f"carrier-compliance-{suffix}"
    events.create_event_bus(Name=bus)
    events.put_rule(
        Name="everything",
        EventBusName=bus,
        EventPattern=json.dumps({"source": ["carrier-compliance"]}),
    )
    arn = sqs.get_queue_attributes(QueueUrl=queues["announcements"], AttributeNames=["QueueArn"])[
        "Attributes"
    ]["QueueArn"]
    events.put_targets(Rule="everything", EventBusName=bus, Targets=[{"Id": "queue", "Arn": arn}])
    return Resources(
        bucket=bucket,
        bus=bus,
        checks_queue=queues["checks"],
        orders_queue=queues["orders"],
        announcements_queue=queues["announcements"],
    )


@pytest.fixture
def table_name(aws_endpoint: str) -> str:
    """A table per test: the federal record cache keeps the newest record, and one test's clock
    may be ahead of another's."""
    name = f"carrier-compliance-{uuid4().hex[:8]}"
    boto3.client("dynamodb").create_table(
        TableName=name,
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    return name


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def settings(
    database_urls: DatabaseUrls,
    resources: Resources,
    table_name: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Settings:
    for name, value in {
        "CC_TABLE_NAME": table_name,
        "CC_BUCKET_NAME": resources.bucket,
        "CC_BUS_NAME": resources.bus,
        "CC_CHECKS_QUEUE_URL": resources.checks_queue,
        "CC_ORDERS_QUEUE_URL": resources.orders_queue,
        "CC_READER": "template",
    }.items():
        monkeypatch.setenv(name, value)
    return build_settings(
        {
            "database_url": database_urls.app,
            "jwt_key": secrets.token_hex(32),
            "sealing_key": base64.b64encode(secrets.token_bytes(32)).decode(),
        }
    )


@pytest.fixture
async def federal_http() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(create_federal_stub())
    async with httpx.AsyncClient(transport=transport, base_url="http://stub") as http:
        yield http


@pytest.fixture
async def container(
    settings: Settings, clock: Clock, federal_http: httpx.AsyncClient
) -> AsyncIterator[Container]:
    container = Container(settings, clock=clock)
    container.register = FederalRegister(
        federal_http, clock=clock, base_url="http://stub", attempt_delays_s=(0,)
    )
    yield container
    await container.close()


@pytest.fixture
async def http(container: Container) -> AsyncIterator[httpx.AsyncClient]:
    # An address per test, because sign-in attempts are counted per address.
    transport = httpx.ASGITransport(create_app(container), client=(uuid4().hex, 1))
    async with httpx.AsyncClient(transport=transport, base_url="http://api") as client:
        yield client


@pytest.fixture
async def admin(http: httpx.AsyncClient, database_urls: DatabaseUrls) -> Client:
    """The first admin of a new broker."""
    return await Client.of_new_broker(http, database_urls.owner)


@pytest.fixture
async def other_broker(http: httpx.AsyncClient, database_urls: DatabaseUrls) -> Client:
    return await Client.of_new_broker(http, database_urls.owner)


@pytest.fixture
async def compliance(admin: Client) -> Client:
    return await admin.colleague(Role.COMPLIANCE)


@pytest.fixture
async def dispatcher(admin: Client) -> Client:
    return await admin.colleague(Role.DISPATCHER)


@pytest.fixture
def worker(container: Container, resources: Resources, monkeypatch: pytest.MonkeyPatch) -> Worker:
    return Worker(container, resources, monkeypatch)
