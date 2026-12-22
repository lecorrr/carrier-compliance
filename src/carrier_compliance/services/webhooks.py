import json
import logging
from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel

from carrier_compliance.aws.queues import Queue
from carrier_compliance.aws.table import Delivery, DeliveryLog, DeliveryState
from carrier_compliance.aws.telemetry import Metric, correlation_id, count
from carrier_compliance.core.access import Principal
from carrier_compliance.core.errors import ConflictError, NotFoundError, RetryLaterError
from carrier_compliance.core.ids import new_id
from carrier_compliance.core.retry import WEBHOOK_ATTEMPTS, WEBHOOK_DELAYS_S, delay_before_next
from carrier_compliance.core.signing import new_signing_secret, signature_headers
from carrier_compliance.db import events as queries
from carrier_compliance.db.models import WebhookEndpoint
from carrier_compliance.db.session import Database
from carrier_compliance.outbound.sender import WebhookSender
from carrier_compliance.security.seal import SecretBox

_MAX_ENDPOINTS = 5

logger = logging.getLogger(__name__)


class Announcement(BaseModel):
    """The detail of an event on the bus."""

    broker_id: UUID
    correlation_id: str
    event: dict[str, Any]


class DeliveryOrder(BaseModel):
    """One event for one endpoint, so a receiver that is down delays nobody else."""

    broker_id: UUID
    endpoint_id: UUID
    event: dict[str, Any]


class WebhookEndpoints:
    def __init__(
        self,
        *,
        database: Database,
        log: DeliveryLog,
        box: SecretBox,
        clock: Callable[[], datetime],
        allow_http: bool = False,
    ) -> None:
        self._database = database
        self._log = log
        self._box = box
        self._clock = clock
        self._schemes = {"https", "http"} if allow_http else {"https"}

    async def add(self, principal: Principal, url: str) -> tuple[WebhookEndpoint, str]:
        """Returns the endpoint and its signing secret, which is shown this one time."""
        parts = urlsplit(url)
        if parts.scheme not in self._schemes or not parts.hostname or "@" in parts.netloc:
            raise ConflictError("the address must be a plain https URL")
        endpoint_id = new_id()
        secret = new_signing_secret()
        async with self._database.tenant(principal.broker_id) as tenant:
            if await queries.count_endpoints(tenant) >= _MAX_ENDPOINTS:
                raise ConflictError(f"a broker can have {_MAX_ENDPOINTS} endpoints")
            endpoint = await queries.add_endpoint(
                tenant,
                endpoint_id=endpoint_id,
                url=url,
                sealed_secret=self._box.seal(secret, endpoint_id),
            )
            await queries.add_audit_event(
                tenant, principal, "webhook.added", now=self._clock(), subject_id=endpoint_id
            )
        return endpoint, secret

    async def list(self, principal: Principal) -> Sequence[WebhookEndpoint]:
        async with self._database.tenant(principal.broker_id) as tenant:
            return await queries.list_endpoints(tenant)

    async def remove(self, principal: Principal, endpoint_id: UUID) -> None:
        async with self._database.tenant(principal.broker_id) as tenant:
            if not await queries.remove_endpoint(tenant, endpoint_id):
                raise NotFoundError("no such webhook")
            await queries.add_audit_event(
                tenant, principal, "webhook.removed", now=self._clock(), subject_id=endpoint_id
            )

    async def deliveries(
        self, principal: Principal, endpoint_id: UUID, limit: int
    ) -> Sequence[Delivery]:
        async with self._database.tenant(principal.broker_id) as tenant:
            if await queries.get_endpoint(tenant, endpoint_id) is None:
                raise NotFoundError("no such webhook")
        return await self._log.newest_first(principal.broker_id, endpoint_id, limit)


class WebhookDelivery:
    def __init__(
        self,
        *,
        database: Database,
        orders: Queue,
        log: DeliveryLog,
        box: SecretBox,
        sender: WebhookSender,
        clock: Callable[[], datetime],
    ) -> None:
        self._database = database
        self._orders = orders
        self._log = log
        self._box = box
        self._sender = sender
        self._clock = clock

    async def fan_out(self, announcement: Announcement) -> None:
        async with self._database.tenant(announcement.broker_id) as tenant:
            endpoints = await queries.list_endpoints(tenant)
        orders = [
            DeliveryOrder(
                broker_id=announcement.broker_id, endpoint_id=item.id, event=announcement.event
            ).model_dump(mode="json")
            for item in endpoints
        ]
        await self._orders.send(orders, correlation_id.get())

    async def deliver(self, order: DeliveryOrder, attempt: int) -> None:
        event_id = str(order.event["id"])
        event_type = str(order.event["type"])
        if await self._log.is_delivered(order.broker_id, order.endpoint_id, event_id):
            return
        async with self._database.tenant(order.broker_id) as tenant:
            endpoint = await queries.get_endpoint(tenant, order.endpoint_id)
        if endpoint is None:
            return  # removed since the event was announced
        body = json.dumps(order.event, separators=(",", ":")).encode()
        headers = signature_headers(
            self._box.open(endpoint.sealed_secret, endpoint.id),
            event_id,
            int(self._clock().timestamp()),
            body,
        )
        headers["x-correlation-id"] = correlation_id.get()
        result = await self._sender.post(endpoint.url, body, headers)

        state = _state(ok=result.ok, attempt=attempt)
        await self._log.record(
            order.broker_id,
            order.endpoint_id,
            event_id,
            event_type=event_type,
            state=state,
            result=result.summary,
        )
        if state is DeliveryState.RETRYING:
            delay_s = delay_before_next(attempt, WEBHOOK_DELAYS_S)
            raise RetryLaterError(f"webhook answered {result.summary}", delay_s=delay_s)
        if state is DeliveryState.DELIVERED:
            count(Metric.WEBHOOKS_DELIVERED)
            return
        # The receiver's outage, not ours: visible in the delivery log, not in our alarms.
        count(Metric.WEBHOOKS_GAVE_UP)
        logger.warning(
            "gave up on a webhook",
            extra={"endpoint_id": str(order.endpoint_id), "result": result.summary},
        )


def _state(*, ok: bool, attempt: int) -> DeliveryState:
    if ok:
        return DeliveryState.DELIVERED
    return DeliveryState.GAVE_UP if attempt >= WEBHOOK_ATTEMPTS else DeliveryState.RETRYING
