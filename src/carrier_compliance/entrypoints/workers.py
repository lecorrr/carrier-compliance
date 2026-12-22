"""One handler per queue, and one for the schedules."""

import json
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field

from carrier_compliance.aws.documents import DocumentKey
from carrier_compliance.aws.telemetry import correlated
from carrier_compliance.entrypoints.batch import Handle, Message, process
from carrier_compliance.entrypoints.runtime import container, on_lambda, run
from carrier_compliance.federal.client import MAX_NUMBERS_PER_FETCH
from carrier_compliance.services.carriers import check_requests
from carrier_compliance.services.webhooks import Announcement, DeliveryOrder


class CheckRequest(BaseModel):
    usdot_numbers: Annotated[list[int], Field(min_length=1, max_length=MAX_NUMBERS_PER_FETCH)]


class StoredObject(BaseModel):
    key: str
    # S3 always names the version for a versioned bucket. The local emulator leaves it out.
    version_id: Annotated[str | None, Field(alias="version-id")] = None


class ObjectCreatedDetail(BaseModel):
    object: StoredObject


class ObjectCreated(BaseModel):
    """The event S3 puts on the default bus for every new object."""

    detail: ObjectCreatedDetail


class ScheduledJob(BaseModel):
    job: Literal["queue_daily_checks", "publish_outbox", "tidy_up"]


async def _check(message: Message) -> None:
    request = CheckRequest.model_validate_json(message.body)
    unchecked = await container().checks.check(request.usdot_numbers)
    if unchecked:
        # In a message of their own they fail alone and end up among the dead letters.
        await container().checks_queue.send(check_requests(unchecked), message.correlation_id)


async def _read_certificates(message: Message) -> None:
    uploaded = ObjectCreated.model_validate_json(message.body).detail.object
    key = DocumentKey.parse(uploaded.key)
    with correlated(str(key.certificate_id)):
        version = uploaded.version_id or await container().documents.newest_version(key)
        await container().certificates.read_upload(key, version)


async def _announce(message: Message) -> None:
    announcement = Announcement.model_validate(json.loads(message.body)["detail"])
    with correlated(announcement.correlation_id):
        await container().webhook_delivery.fan_out(announcement)


async def _deliver(message: Message) -> None:
    order = DeliveryOrder.model_validate_json(message.body)
    await container().webhook_delivery.deliver(order, message.attempt)


async def _run_job(event: dict[str, Any]) -> dict[str, Any]:
    job = ScheduledJob.model_validate(event).job
    with correlated(f"{job}-{container().clock():%Y%m%dT%H%M%S}"):
        match job:
            case "queue_daily_checks":
                return {"carriers": await container().routine.queue_daily_checks()}
            case "publish_outbox":
                return {"events": await container().outbox.publish_pending()}
            case "tidy_up":
                return {"stale_carriers": await container().routine.tidy_up()}


def _consume(event: dict[str, Any], handle: Handle) -> dict[str, Any]:
    return run(process(event, handle, container().own_queue))


def on_checks(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    return _consume(event, _check)


def on_certificates(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    return _consume(event, _read_certificates)


def on_announcements(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    return _consume(event, _announce)


def on_orders(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    return _consume(event, _deliver)


def on_schedule(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    return run(_run_job(event))


if on_lambda():
    container()
