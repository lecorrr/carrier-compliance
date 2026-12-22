"""The product, end to end, on a real database and an emulated AWS."""

import base64
import hashlib
import hmac
import json
from collections.abc import AsyncIterator, Sequence
from datetime import date, timedelta
from typing import Any

import httpx
import pytest

from carrier_compliance.container import Container
from carrier_compliance.core.errors import FederalUnavailableError
from carrier_compliance.core.retry import WEBHOOK_ATTEMPTS
from carrier_compliance.outbound.sender import WebhookSender
from carrier_compliance.reader.template_reader import TemplateReader
from carrier_compliance.services.checks import US_EASTERN
from carrier_compliance.services.webhooks import DeliveryOrder
from samples import federal_stub
from samples.certificates import Sheet, auto_liability, cargo, draw, draw_scan, good_sheet
from samples.world import (
    BLUE_MESA,
    HARBOR_POINT,
    NORTH_FORK,
    PRAIRIE_WIND,
    SILVER_CREEK,
    STONE_BRIDGE,
    UNKNOWN,
    FederalData,
    build_world,
)
from tests.support.api import Client, upload
from tests.support.clock import Clock
from tests.support.worker import Worker

pytestmark = pytest.mark.integration


@pytest.fixture
def sheet(clock: Clock) -> Sheet:
    return good_sheet(clock().astimezone(US_EASTERN).date())


async def codes(client: Client, carrier_id: str) -> list[str]:
    carrier = await client.get(f"/v1/carriers/{carrier_id}")
    return [item["code"] for item in carrier["findings"]]


async def send_certificate(
    client: Client, worker: Worker, carrier_id: str, data: bytes
) -> dict[str, Any]:
    form = await client.post(f"/v1/carriers/{carrier_id}/certificates", expect=201)
    stored = await upload(form, data)
    assert stored.status_code == 204, stored.text
    result = await worker.certificate(form, stored.headers["x-amz-version-id"])
    assert result == {"batchItemFailures": []}
    certificate: dict[str, Any] = await client.get(f"/v1/certificates/{form['certificate_id']}")
    return certificate


async def test_from_a_number_to_a_clear_carrier(
    admin: Client, worker: Worker, sheet: Sheet
) -> None:
    carrier = await admin.add_carrier(PRAIRIE_WIND)
    assert carrier["status"] == "unchecked"
    assert await worker.checks() == []
    checked = await admin.get(f"/v1/carriers/{carrier['id']}")
    assert checked["legal_name"] == "PRAIRIE WIND TRANSPORT LLC"
    assert checked["status"] == "review"
    assert await codes(admin, carrier["id"]) == ["certificate_missing"]

    certificate = await send_certificate(admin, worker, carrier["id"], draw(sheet))
    assert certificate["status"] == "accepted"
    assert certificate["decided_by"] is None
    assert [item["limit_usd"] for item in certificate["coverages"]] == [1_000_000, 100_000]

    clear = await admin.get(f"/v1/carriers/{carrier['id']}")
    assert (clear["status"], clear["findings"], clear["revision"]) == ("clear", [], 2)
    history = await admin.get(f"/v1/carriers/{carrier['id']}/checks")
    assert [item["status"] for item in history] == ["clear"]  # both at the same frozen moment


@pytest.mark.parametrize(
    ("usdot_number", "status", "code"),
    [
        (BLUE_MESA, "review", "suspension_scheduled"),
        (NORTH_FORK, "review", "suspension_answered"),  # in review for its certificate only
        (HARBOR_POINT, "blocked", "broker_authority_only"),
        (STONE_BRIDGE, "review", "register_entry_missing"),
        (UNKNOWN, "blocked", "not_registered"),
    ],
)
async def test_what_the_register_says_reaches_the_api(
    admin: Client, worker: Worker, usdot_number: int, status: str, code: str
) -> None:
    carrier = await admin.add_carrier(usdot_number)
    await worker.checks()
    assert (await admin.get(f"/v1/carriers/{carrier['id']}"))["status"] == status
    assert code in await codes(admin, carrier["id"])
    found = await admin.get(f"/v1/carriers?finding={code}&status={status}")
    assert [item["id"] for item in found["items"]] == [carrier["id"]]


async def test_adding_a_carrier_twice_returns_the_same_one(admin: Client, worker: Worker) -> None:
    first = await admin.add_carrier(PRAIRIE_WIND)
    again = await admin.post("/v1/carriers", {"usdot_number": PRAIRIE_WIND}, expect=200)
    assert again["id"] == first["id"]
    await worker.checks()


async def test_a_check_repeated_changes_nothing_and_announces_nothing(
    admin: Client, worker: Worker, clock: Clock
) -> None:
    await admin.post("/v1/webhooks", {"url": "https://example.com/hook"}, expect=201)
    carrier = await admin.add_carrier(PRAIRIE_WIND)
    await worker.checks()
    before = await admin.get(f"/v1/carriers/{carrier['id']}")
    clock.advance(timedelta(minutes=5))
    await admin.post(f"/v1/carriers/{carrier['id']}/checks", expect=202)
    await worker.checks()
    after = await admin.get(f"/v1/carriers/{carrier['id']}")
    assert after["revision"] == before["revision"] == 1
    assert after["checked_at"] > before["checked_at"]
    assert len(await admin.get(f"/v1/carriers/{carrier['id']}/checks")) == 2


async def test_a_carrier_with_odd_federal_rows_fails_alone(
    admin: Client, worker: Worker, container: Container, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The daily run puts up to fifty carriers into one message."""

    def with_an_odd_row(today: date) -> FederalData:
        world = build_world(today)
        world.notices[0]["order1_serve_date"] = "soon"
        assert world.notices[0]["usdot_number"] == str(BLUE_MESA)
        return world

    monkeypatch.setattr(federal_stub, "build_world", with_an_odd_row)
    carriers = {number: await admin.add_carrier(number) for number in (PRAIRIE_WIND, BLUE_MESA)}
    await worker.checks()
    await container.routine.queue_daily_checks()
    failed = await worker.checks()
    assert {body for body in failed if len(json.loads(body)["usdot_numbers"]) > 1} == set()
    assert json.loads(failed[0]) == {"usdot_numbers": [BLUE_MESA]}
    status = {
        number: (await admin.get(f"/v1/carriers/{carrier['id']}"))["status"]
        for number, carrier in carriers.items()
    }
    assert status == {PRAIRIE_WIND: "review", BLUE_MESA: "unchecked"}


async def test_an_older_federal_record_does_not_replace_a_newer_one(
    admin: Client, worker: Worker, container: Container, clock: Clock
) -> None:
    carrier = await admin.add_carrier(PRAIRIE_WIND)
    older = await container.register.fetch([PRAIRIE_WIND])
    clock.advance(timedelta(minutes=1))
    await worker.checks()
    broker_id = (await admin.get("/v1/auth/me"))["broker_id"]
    current = await admin.get(f"/v1/carriers/{carrier['id']}")

    class Late:
        async def fetch(self, _numbers: Sequence[int]) -> Any:
            return older

    container.checks._register = Late()
    await container.checks.check([PRAIRIE_WIND])
    assert await admin.get(f"/v1/carriers/{carrier['id']}") == current
    assert broker_id
    cached = await container.records.get(PRAIRIE_WIND)
    assert cached is not None
    assert cached.fetched_at == clock()


async def test_stricter_requirements_are_applied_to_every_carrier(
    admin: Client, worker: Worker, sheet: Sheet
) -> None:
    carrier = await admin.add_carrier(PRAIRIE_WIND)
    await worker.checks()
    await send_certificate(admin, worker, carrier["id"], draw(sheet))
    assert await codes(admin, carrier["id"]) == []
    wanted = await admin.get("/v1/requirements")
    assert wanted["cargo_usd"] == 100_000
    await admin.put("/v1/requirements", {**wanted, "cargo_usd": 250_000})
    await worker.checks()
    assert await codes(admin, carrier["id"]) == ["coverage_below_requirement"]
    assert (await admin.get("/v1/requirements"))["cargo_usd"] == 250_000


async def test_a_policy_that_was_never_filed_goes_to_a_person(
    admin: Client, compliance: Client, worker: Worker, sheet: Sheet, clock: Clock
) -> None:
    """Silver Creek's insurer filed another policy than the one on the page."""
    today = clock().astimezone(US_EASTERN).date()
    carrier = await admin.add_carrier(SILVER_CREEK)
    await worker.checks()
    altered = Sheet(
        insured="Silver Creek Carriers LLC",
        issued=sheet.issued,
        lines=(auto_liability(today, usdot_number=UNKNOWN), cargo(today)),
    )
    certificate = await send_certificate(admin, worker, carrier["id"], draw(altered))
    assert certificate["status"] == "needs_review"
    assert certificate["issues"] == []
    assert await codes(admin, carrier["id"]) == ["certificate_missing"]

    path = f"/v1/certificates/{certificate['id']}"
    accepted = await compliance.post(f"{path}/accept", {"note": "Confirmed by phone"})
    me = await compliance.get("/v1/auth/me")
    assert (accepted["status"], accepted["decided_by"]) == ("accepted", me["id"])
    assert await codes(admin, carrier["id"]) == ["policy_not_on_federal_file"]
    await compliance.post(f"{path}/reject", {"note": "Changed my mind"}, expect=409)


@pytest.mark.parametrize(
    ("data", "problem"),
    [
        (draw_scan(), "scanned_without_text"),
        (b"%PDF-1.7 broken", "the PDF is damaged"),
        (b"GIF89a", "the file is not a PDF"),
    ],
)
async def test_a_file_nobody_can_read_waits_for_a_person(
    admin: Client, worker: Worker, clock: Clock, data: bytes, problem: str
) -> None:
    today = clock().astimezone(US_EASTERN).date()
    carrier = await admin.add_carrier(PRAIRIE_WIND)
    await worker.checks()
    certificate = await send_certificate(admin, worker, carrier["id"], data)
    assert certificate["status"] == "needs_review"
    assert certificate["issues"] == [{"field": "document", "problem": problem}]

    path = f"/v1/certificates/{certificate['id']}"
    await admin.post(f"{path}/accept", {}, expect=409)  # there is nothing to accept yet
    policy = auto_liability(today)
    corrected = {
        "insured_name": "Prairie Wind Transport",
        "coverages": [
            {
                "kind": kind,
                "insurer": policy.insurer,
                "policy_number": policy.number,
                "effective_on": policy.starts.isoformat(),
                "expires_on": policy.ends.isoformat(),
                "limit_usd": 1_000_000,
            }
            for kind in ("auto_liability", "cargo")
        ],
    }
    await admin.post(f"{path}/accept", {"corrected": corrected})
    assert await codes(admin, carrier["id"]) == []


async def test_a_rejected_certificate_leaves_the_carrier_without_one(
    admin: Client, worker: Worker
) -> None:
    carrier = await admin.add_carrier(PRAIRIE_WIND)
    await worker.checks()
    certificate = await send_certificate(admin, worker, carrier["id"], draw_scan())
    path = f"/v1/certificates/{certificate['id']}/reject"
    rejected = await admin.post(path, {"note": "Ask the agent for a readable copy"})
    assert rejected["status"] == "rejected"
    assert await codes(admin, carrier["id"]) == ["certificate_missing"]
    assert len(await admin.get(f"/v1/carriers/{carrier['id']}/certificates")) == 1


class CountingReader(TemplateReader):
    def __init__(self) -> None:
        self.calls = 0

    async def read(self, text: str) -> Any:
        self.calls += 1
        return await super().read(text)


async def test_one_upload_is_read_once_however_often_it_is_announced(
    admin: Client, worker: Worker, container: Container, sheet: Sheet
) -> None:
    reader = CountingReader()
    container.reader = reader
    carrier = await admin.add_carrier(PRAIRIE_WIND)
    await worker.checks()
    form = await admin.post(f"/v1/carriers/{carrier['id']}/certificates", expect=201)
    stored = await upload(form, draw(sheet))
    version = stored.headers["x-amz-version-id"]
    for _ in range(3):
        assert await worker.certificate(form, version) == {"batchItemFailures": []}
    assert reader.calls == 1

    # The form still works, but the certificate has its file already.
    swapped = await upload(form, draw_scan())
    await worker.certificate(form, swapped.headers["x-amz-version-id"])
    assert reader.calls == 1
    certificate = await admin.get(f"/v1/certificates/{form['certificate_id']}")
    assert certificate["status"] == "accepted"


async def test_an_upload_event_without_a_version_means_the_newest_one(
    admin: Client, worker: Worker, sheet: Sheet
) -> None:
    carrier = await admin.add_carrier(PRAIRIE_WIND)
    form = await admin.post(f"/v1/carriers/{carrier['id']}/certificates", expect=201)
    await upload(form, draw_scan())
    await upload(form, draw(sheet))
    assert await worker.certificate(form, None) == {"batchItemFailures": []}
    certificate = await admin.get(f"/v1/certificates/{form['certificate_id']}")
    assert certificate["status"] == "accepted"
    await worker.checks()


async def test_a_failed_reading_can_be_tried_again_at_once(
    admin: Client, worker: Worker, container: Container, sheet: Sheet
) -> None:
    carrier = await admin.add_carrier(PRAIRIE_WIND)
    form = await admin.post(f"/v1/carriers/{carrier['id']}/certificates", expect=201)
    stored = await upload(form, draw(sheet))
    version = stored.headers["x-amz-version-id"]
    register = container.checks._register

    class Down:
        async def fetch(self, _numbers: Sequence[int]) -> Any:
            raise FederalUnavailableError("down")

    container.checks._register = Down()
    assert (await worker.certificate(form, version))["batchItemFailures"]
    container.checks._register = register
    assert await worker.certificate(form, version) == {"batchItemFailures": []}
    certificate = await admin.get(f"/v1/certificates/{form['certificate_id']}")
    assert certificate["status"] == "accepted"
    await worker.checks()


class Receiver:
    """A customer's endpoint that can be told to fail."""

    def __init__(self) -> None:
        self.answers: list[int] = []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self.answers.pop(0) if self.answers else 204)


@pytest.fixture
async def receiver(container: Container) -> AsyncIterator[Receiver]:
    receiver = Receiver()

    async def resolve(_host: str, _port: int) -> Sequence[str]:
        return ["93.184.215.14"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(receiver)) as http:
        container.webhook_delivery._sender = WebhookSender(http, resolver=resolve)
        yield receiver


def verify(secret: str, request: httpx.Request) -> bool:
    """Written from the public description, not with the code under test."""
    identifier = request.headers["webhook-id"]
    timestamp = request.headers["webhook-timestamp"]
    signed = f"{identifier}.{timestamp}.{request.content.decode()}".encode()
    key = base64.b64decode(secret.removeprefix("whsec_"))
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    return request.headers["webhook-signature"] == f"v1,{expected}"


async def test_a_change_reaches_the_customer_signed_and_once(
    admin: Client, worker: Worker, receiver: Receiver
) -> None:
    webhook = await admin.post("/v1/webhooks", {"url": "https://tms.example.com/in"}, expect=201)
    carrier = await admin.add_carrier(HARBOR_POINT)
    await worker.checks()
    assert await worker.announcements() == []
    assert await worker.orders() == []

    (request,) = receiver.requests
    assert verify(webhook["signing_secret"], request)
    body = json.loads(request.content)
    assert body["type"] == "carrier.compliance_changed"
    assert body["data"]["carrier_id"] == carrier["id"]
    assert (body["data"]["previous_status"], body["data"]["status"]) == ("unchecked", "blocked")
    assert "broker_id" not in request.content.decode()
    (delivery,) = await admin.get(f"/v1/webhooks/{webhook['id']}/deliveries")
    assert (delivery["state"], delivery["attempts"]) == ("delivered", 1)
    assert delivery["event_id"] == body["id"] == request.headers["webhook-id"]


async def test_a_receiver_that_fails_is_tried_again_with_the_same_id(
    admin: Client, worker: Worker, receiver: Receiver, container: Container
) -> None:
    receiver.answers = [500]
    webhook = await admin.post("/v1/webhooks", {"url": "https://tms.example.com/in"}, expect=201)
    await admin.add_carrier(HARBOR_POINT)
    await worker.checks()
    await worker.announcements()
    (order,) = await worker.orders()
    path = f"/v1/webhooks/{webhook['id']}/deliveries"
    (delivery,) = await admin.get(path)
    assert (delivery["state"], delivery["last_result"]) == ("retrying", "HTTP 500")

    message = DeliveryOrder.model_validate_json(order)
    await container.webhook_delivery.deliver(message, attempt=2)
    await container.webhook_delivery.deliver(message, attempt=3)  # a duplicate from the queue
    assert [item.headers["webhook-id"] for item in receiver.requests] == [
        delivery["event_id"],
        delivery["event_id"],
    ]
    (delivery,) = await admin.get(path)
    assert (delivery["state"], delivery["attempts"]) == ("delivered", 2)


async def test_after_the_last_attempt_the_message_is_let_go(
    admin: Client, worker: Worker, receiver: Receiver, container: Container
) -> None:
    receiver.answers = [500, 503]
    webhook = await admin.post("/v1/webhooks", {"url": "https://tms.example.com/in"}, expect=201)
    await admin.add_carrier(HARBOR_POINT)
    await worker.checks()
    await worker.announcements()
    (order,) = await worker.orders()

    message = DeliveryOrder.model_validate_json(order)
    await container.webhook_delivery.deliver(message, attempt=WEBHOOK_ATTEMPTS)
    (delivery,) = await admin.get(f"/v1/webhooks/{webhook['id']}/deliveries")
    assert (delivery["state"], delivery["last_result"]) == ("gave_up", "HTTP 503")


async def test_an_endpoint_removed_in_the_meantime_gets_nothing(
    admin: Client, worker: Worker, receiver: Receiver
) -> None:
    webhook = await admin.post("/v1/webhooks", {"url": "https://tms.example.com/in"}, expect=201)
    await admin.add_carrier(HARBOR_POINT)
    await worker.checks()
    await worker.announcements()
    await admin.delete(f"/v1/webhooks/{webhook['id']}")
    assert await worker.orders() == []
    assert receiver.requests == []


@pytest.mark.parametrize(
    "url", ["http://tms.example.com", "https://user:pw@tms.example.com", "ftp://example.com"]
)
async def test_webhook_addresses_that_are_refused(admin: Client, url: str) -> None:
    response = await admin.send("POST", "/v1/webhooks", {"url": url})
    assert response.status_code in (409, 422)


async def test_a_broker_can_have_five_endpoints(admin: Client) -> None:
    for number in range(5):
        await admin.post("/v1/webhooks", {"url": f"https://example.com/{number}"}, expect=201)
    await admin.post("/v1/webhooks", {"url": "https://example.com/6"}, expect=409)


async def test_carriers_are_paged_newest_first(admin: Client, worker: Worker) -> None:
    added = [(await admin.add_carrier(99_100_000 + number))["id"] for number in range(5)]
    first = await admin.get("/v1/carriers?limit=2")
    second = await admin.get(f"/v1/carriers?limit=2&before={first['next_before']}")
    third = await admin.get(f"/v1/carriers?limit=2&before={second['next_before']}")
    seen = [item["id"] for page in (first, second, third) for item in page["items"]]
    assert seen == added[::-1]
    assert third["next_before"] is None
    await admin.get("/v1/carriers?limit=0", expect=422)
    await admin.delete(f"/v1/carriers/{added[0]}")
    await admin.get(f"/v1/carriers/{added[0]}", expect=404)
    await worker.checks()


async def test_the_correlation_id_follows_the_work(
    admin: Client, worker: Worker, receiver: Receiver
) -> None:
    await admin.post("/v1/webhooks", {"url": "https://tms.example.com/in"}, expect=201)
    response = await admin.http.post(
        "/v1/carriers",
        json={"usdot_number": HARBOR_POINT},
        headers={"authorization": f"Bearer {admin.token}", "x-correlation-id": "ticket-4711"},
    )
    assert response.headers["x-correlation-id"] == "ticket-4711"
    await worker.checks()
    await worker.announcements()
    await worker.orders()
    assert receiver.requests[0].headers["x-correlation-id"] == "ticket-4711"
