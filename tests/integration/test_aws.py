"""The adapters and the scheduled work against the emulator."""

import asyncio
import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import boto3
import httpx
import pytest

from carrier_compliance.aws.documents import DocumentKey, DocumentStore
from carrier_compliance.aws.secrets import read_secrets
from carrier_compliance.aws.table import CheckEntry, DeliveryState
from carrier_compliance.container import Container, utc_now
from carrier_compliance.core.errors import (
    ConfigError,
    ReadingFailedError,
    TooManyRequestsError,
    WorkInProgressError,
)
from carrier_compliance.core.events import DomainEvent
from carrier_compliance.core.model import ComplianceStatus, Finding, PreviousStatus, Severity
from carrier_compliance.entrypoints import ops, workers
from samples.world import HARBOR_POINT, PRAIRIE_WIND
from tests.integration.conftest import DatabaseUrls, Resources
from tests.support.api import Client
from tests.support.clock import Clock
from tests.support.worker import Worker

pytestmark = pytest.mark.integration


async def test_the_newest_federal_record_wins(container: Container, clock: Clock) -> None:
    records = await container.register.fetch([PRAIRIE_WIND])
    record = records[PRAIRIE_WIND]
    await container.records.put(record)
    await container.records.put(replace(record, fetched_at=clock() - timedelta(minutes=1)))
    assert await container.records.get(PRAIRIE_WIND) == record
    assert await container.records.get(1) is None


async def test_a_record_cached_by_version_0_1_0_can_still_be_read(
    container: Container, table_name: str
) -> None:
    """It may be seven days old when the next version starts, and lacks two newer fields."""
    record = (await container.register.fetch([PRAIRIE_WIND]))[PRAIRIE_WIND]
    await container.records.put(record)
    table = boto3.client("dynamodb")
    key = {"pk": {"S": f"USDOT#{PRAIRIE_WIND}"}, "sk": {"S": "RECORD"}}
    item = table.get_item(TableName=table_name, Key=key)["Item"]
    body = json.loads(item["body"]["S"])
    del body["previous_status"]
    for filing in body["filings"]:
        del filing["underlying_usd"]
    table.put_item(TableName=table_name, Item={**item, "body": {"S": json.dumps(body)}})
    read = await container.records.get(PRAIRIE_WIND)
    assert read == replace(record, previous_status=PreviousStatus.UNKNOWN)


async def test_check_history_is_paged_by_time(container: Container, clock: Clock) -> None:
    broker_id, carrier_id = uuid4(), uuid4()
    entries = []
    for _ in range(4):
        clock.advance(timedelta(days=1))
        finding = Finding("coverage_expiring", Severity.REVIEW, "Soon", "cargo", clock().date())
        entries.append(CheckEntry(clock(), ComplianceStatus.REVIEW, (finding,), clock()))
        await container.history.add(broker_id, carrier_id, entries[-1])
    newest = await container.history.newest_first(broker_id, carrier_id, before=None, limit=3)
    assert newest == entries[:0:-1]
    older = await container.history.newest_first(
        broker_id, carrier_id, before=newest[-1].checked_at, limit=3
    )
    assert older == entries[:1]
    assert await container.history.newest_first(uuid4(), carrier_id, before=None, limit=3) == []


async def test_work_is_claimed_done_and_released(container: Container, clock: Clock) -> None:
    lease = timedelta(minutes=3)
    assert await container.once.claim("read", "a", lease)
    with pytest.raises(WorkInProgressError):
        await container.once.claim("read", "a", lease)
    await container.once.release("read", "a")
    assert await container.once.claim("read", "a", lease)
    clock.advance(lease + timedelta(seconds=1))
    assert await container.once.claim("read", "a", lease), "a dead worker's lease must end"
    await container.once.done("read", "a")
    clock.advance(timedelta(days=1))
    assert not await container.once.claim("read", "a", lease)


async def test_attempts_are_counted_per_window(container: Container, clock: Clock) -> None:
    async def hit() -> None:
        await container.limiter.hit("test", "me", limit=2, window=timedelta(minutes=15))

    await hit()
    await hit()
    with pytest.raises(TooManyRequestsError) as refused:
        await hit()
    clock.advance(timedelta(seconds=refused.value.retry_after_s))
    await hit()


async def test_a_large_send_goes_out_in_batches(
    container: Container, resources: Resources, worker: Worker
) -> None:
    await container.checks_queue.send([{"n": number} for number in range(23)], "c")
    sqs = boto3.client("sqs")
    seen = 0
    while found := sqs.receive_message(QueueUrl=resources.checks_queue, MaxNumberOfMessages=10).get(
        "Messages"
    ):
        seen += len(found)
        for message in found:
            sqs.delete_message(
                QueueUrl=resources.checks_queue, ReceiptHandle=message["ReceiptHandle"]
            )
    assert seen == 23
    assert worker


def test_an_upload_form_points_at_the_buckets_own_region() -> None:
    client = boto3.client(
        "s3",
        region_name="eu-central-1",
        aws_access_key_id="x",
        aws_secret_access_key="y",
        endpoint_url="https://s3.eu-central-1.amazonaws.com",
    )

    key = DocumentKey(uuid4(), uuid4())
    form = asyncio.run(DocumentStore(client, "bucket").upload_form(key))
    assert "eu-central-1" in form.url
    assert form.fields["key"] == str(key)


@pytest.mark.parametrize("key", ["", "certificates/x/y.pdf", "certificates/a", "other/file.pdf"])
def test_keys_that_are_not_certificates_are_refused(key: str) -> None:
    with pytest.raises(ReadingFailedError, match="not a certificate's key"):
        DocumentKey.parse(key)


async def test_s3_itself_refuses_files_that_are_too_large_or_not_pdf(admin: Client) -> None:
    carrier = await admin.add_carrier(PRAIRIE_WIND)
    form = await admin.post(f"/v1/carriers/{carrier['id']}/certificates", expect=201)
    file = {"file": ("c.pdf", b"", "application/pdf")}
    async with httpx.AsyncClient() as http:
        for fields, content in (
            (form["fields"], b""),
            (form["fields"] | {"Content-Type": "text/html"}, b"<script>"),
            (form["fields"] | {"key": "certificates/someone/else.pdf"}, b"%PDF-1.7"),
        ):
            file = {"file": ("c.pdf", content, "application/pdf")}
            refused = await http.post(form["url"], data=fields, files=file)
            assert refused.status_code in (400, 403), refused.text


def test_secrets_are_read_by_name_and_a_missing_one_is_named(aws_endpoint: str) -> None:
    assert aws_endpoint
    ssm = boto3.client("ssm")
    prefix = f"/test/{uuid4().hex}"
    ssm.put_parameter(Name=f"{prefix}/jwt_key", Value="secret", Type="SecureString")
    assert read_secrets(ssm, prefix, ["jwt_key"]) == {"jwt_key": "secret"}
    with pytest.raises(ConfigError, match=f"{prefix}/sealing_key"):
        read_secrets(ssm, prefix, ["jwt_key", "sealing_key"])


async def test_the_daily_sweep_queues_each_number_once(
    admin: Client, other_broker: Client, worker: Worker, resources: Resources
) -> None:
    for client in (admin, other_broker):
        await client.add_carrier(HARBOR_POINT)
    await worker.checks()
    result = await workers._run_job({"job": "queue_daily_checks"})
    sqs = boto3.client("sqs")
    numbers: list[int] = []
    while found := sqs.receive_message(QueueUrl=resources.checks_queue, MaxNumberOfMessages=10).get(
        "Messages"
    ):
        for message in found:
            numbers += json.loads(message["Body"])["usdot_numbers"]
            sqs.delete_message(
                QueueUrl=resources.checks_queue, ReceiptHandle=message["ReceiptHandle"]
            )
    assert numbers.count(HARBOR_POINT) == 1
    assert len(numbers) == len(set(numbers)) == result["carriers"]


async def test_carriers_that_miss_their_check_are_counted(
    admin: Client, worker: Worker, clock: Clock
) -> None:
    before = (await workers._run_job({"job": "tidy_up"}))["stale_carriers"]
    await admin.add_carrier(HARBOR_POINT)
    await worker.checks()
    assert (await workers._run_job({"job": "tidy_up"}))["stale_carriers"] == before
    clock.advance(timedelta(hours=27))
    assert (await workers._run_job({"job": "tidy_up"}))["stale_carriers"] > before


async def test_an_upload_that_never_came_is_forgotten(
    admin: Client, worker: Worker, clock: Clock
) -> None:
    carrier = await admin.add_carrier(PRAIRIE_WIND)
    form = await admin.post(f"/v1/carriers/{carrier['id']}/certificates", expect=201)
    clock.advance(timedelta(days=2))
    await workers._run_job({"job": "tidy_up"})
    fresh = await Client.sign_in(admin.http, admin.email)
    await fresh.get(f"/v1/certificates/{form['certificate_id']}", expect=404)
    await worker.checks()


class FlakyBus:
    """Takes nothing on the first call, like EventBridge when it throttles."""

    def __init__(self) -> None:
        self.calls = 0

    async def publish(self, events: Sequence[DomainEvent]) -> list[Any]:
        self.calls += 1
        return [] if self.calls == 1 else [item.id for item in events]


async def test_events_the_bus_refused_are_published_by_the_scheduled_run(
    admin: Client, worker: Worker, container: Container, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("carrier_compliance.services.outbox._LEASE_S", 0)
    bus = FlakyBus()
    monkeypatch.setattr(container.outbox, "_bus", bus)
    await admin.add_carrier(HARBOR_POINT)
    assert await worker.checks() == []
    assert bus.calls == 1
    assert (await workers._run_job({"job": "publish_outbox"}))["events"] >= 1
    assert (await workers._run_job({"job": "publish_outbox"}))["events"] == 0


async def test_a_bus_that_is_down_does_not_undo_the_check(
    admin: Client, worker: Worker, container: Container, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Down:
        async def publish(self, _events: Sequence[DomainEvent]) -> list[Any]:
            raise ConnectionError("no route")

    monkeypatch.setattr(container.outbox, "_bus", Down())
    carrier = await admin.add_carrier(HARBOR_POINT)
    assert await worker.checks() == []
    assert (await admin.get(f"/v1/carriers/{carrier['id']}"))["status"] == "blocked"


async def test_the_log_counts_attempts(container: Container) -> None:
    broker_id, endpoint_id = uuid4(), uuid4()
    for state, result in (
        (DeliveryState.RETRYING, "HTTP 500"),
        (DeliveryState.DELIVERED, "HTTP 204"),
    ):
        await container.delivery_log.record(
            broker_id, endpoint_id, "e1", event_type="t", state=state, result=result
        )
    (delivery,) = await container.delivery_log.newest_first(broker_id, endpoint_id, limit=5)
    assert (delivery.attempts, delivery.state) == (2, DeliveryState.DELIVERED)
    assert await container.delivery_log.is_delivered(broker_id, endpoint_id, "e1")
    assert not await container.delivery_log.is_delivered(broker_id, endpoint_id, "e2")


async def test_health(http: httpx.AsyncClient, container: Container) -> None:
    assert (await http.get("/health/live")).json()["status"] == "ok"
    ready = await http.get("/health/ready")
    assert (ready.status_code, ready.json()["checks"]) == (200, {"database": "ok", "table": "ok"})
    container.records._name = "no-such-table"
    failing = await http.get("/health/ready")
    assert (failing.status_code, failing.json()["checks"]["table"]) == (503, "failing")


async def test_errors_are_problem_details_with_a_correlation_id(
    http: httpx.AsyncClient, admin: Client, container: Container, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = await http.get("/nowhere")
    assert (missing.status_code, missing.json()["code"]) == (404, "not_found")
    assert missing.headers["content-type"] == "application/problem+json"
    invalid = await admin.send("POST", "/v1/carriers", {"usdot_number": "x", "extra": 1})
    assert {item["field"] for item in invalid.json()["errors"]} == {"usdot_number", "extra"}

    async def explode(*_arguments: object, **_options: object) -> None:
        raise ZeroDivisionError("secret detail")

    monkeypatch.setattr(container.carriers, "list", explode)
    broken = await admin.send("GET", "/v1/carriers")
    assert (broken.status_code, broken.json()["code"]) == (500, "internal_error")
    assert "secret" not in broken.text
    assert broken.json()["correlation_id"] == broken.headers["x-correlation-id"]

    monkeypatch.setattr(container.carriers, "list", _unreachable)
    down = await admin.send("GET", "/v1/carriers")
    assert (down.status_code, down.json()["code"]) == (503, "try_again")
    assert down.headers["retry-after"] == "5"


async def _unreachable(*_arguments: object, **_options: object) -> None:
    raise ConnectionRefusedError("database")


def test_the_operations_function(
    database_urls: DatabaseUrls, aws_endpoint: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert aws_endpoint
    prefix = f"/test/{uuid4().hex}"
    boto3.client("ssm").put_parameter(
        Name=f"{prefix}/owner_database_url", Value=database_urls.owner, Type="SecureString"
    )
    monkeypatch.setenv("CC_SECRETS_PREFIX", prefix)
    monkeypatch.setenv("CC_STAGE", "local")
    assert ops.handler({"action": "migrate"}, None) == {"revision": "0001"}
    created = ops.handler(
        {"action": "create_broker", "name": "Test", "admin_email": f"{uuid4().hex}@example.com"},
        None,
    )
    assert created["invitation"].startswith("cci_")
    for request in ({"action": "drop"}, {"action": "create_broker", "name": "x"}, {}):
        with pytest.raises(ValueError, match="validation error"):
            ops.handler(request, None)


def test_the_clock_is_in_utc() -> None:

    assert utc_now().tzinfo is UTC
    assert datetime.now(tz=UTC) - utc_now() < timedelta(seconds=1)
