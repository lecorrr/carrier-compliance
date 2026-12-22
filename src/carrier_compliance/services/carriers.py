from collections.abc import Callable, Sequence
from datetime import datetime
from itertools import batched
from uuid import UUID

from carrier_compliance.aws.queues import Queue
from carrier_compliance.aws.table import CheckEntry, CheckHistory
from carrier_compliance.aws.telemetry import correlation_id
from carrier_compliance.core.access import Principal
from carrier_compliance.core.errors import NotFoundError
from carrier_compliance.core.model import ComplianceStatus, Requirements
from carrier_compliance.db import carriers as queries
from carrier_compliance.db.events import add_audit_event
from carrier_compliance.db.models import Carrier
from carrier_compliance.db.session import Database, Tenant
from carrier_compliance.federal.client import MAX_NUMBERS_PER_FETCH


class CarrierService:
    def __init__(
        self,
        *,
        database: Database,
        checks: Queue,
        history: CheckHistory,
        clock: Callable[[], datetime],
    ) -> None:
        self._database = database
        self._checks = checks
        self._history = history
        self._clock = clock

    async def add(self, principal: Principal, usdot_number: int) -> tuple[Carrier, bool]:
        """Returns the carrier and whether it is new. When queueing the first check fails the
        caller gets an error, and repeating the request queues it again."""
        async with self._database.tenant(principal.broker_id) as tenant:
            carrier, created = await queries.add_carrier(tenant, usdot_number)
            if created:
                await self._audit(tenant, principal, "carrier.added", carrier.id)
        if carrier.status == ComplianceStatus.UNCHECKED:
            await self._request_checks([usdot_number])
        return carrier, created

    async def get(self, principal: Principal, carrier_id: UUID) -> Carrier:
        async with self._database.tenant(principal.broker_id) as tenant:
            return await _require(tenant, carrier_id)

    async def list(
        self,
        principal: Principal,
        *,
        status: ComplianceStatus | None,
        finding: str | None,
        before: UUID | None,
        limit: int,
    ) -> Sequence[Carrier]:
        async with self._database.tenant(principal.broker_id) as tenant:
            return await queries.list_carriers(
                tenant, status=status, finding=finding, before=before, limit=limit
            )

    async def remove(self, principal: Principal, carrier_id: UUID) -> None:
        async with self._database.tenant(principal.broker_id) as tenant:
            if not await queries.remove_carrier(tenant, carrier_id):
                raise NotFoundError("no such carrier")
            await self._audit(tenant, principal, "carrier.removed", carrier_id)

    async def check_now(self, principal: Principal, carrier_id: UUID) -> None:
        carrier = await self.get(principal, carrier_id)
        await self._request_checks([carrier.usdot_number])

    async def history(
        self, principal: Principal, carrier_id: UUID, *, before: datetime | None, limit: int
    ) -> Sequence[CheckEntry]:
        carrier = await self.get(principal, carrier_id)
        return await self._history.newest_first(
            principal.broker_id, carrier.id, before=before, limit=limit
        )

    async def requirements(self, principal: Principal) -> Requirements:
        async with self._database.tenant(principal.broker_id) as tenant:
            return await queries.get_requirements(tenant)

    async def set_requirements(self, principal: Principal, requirements: Requirements) -> None:
        """Every carrier of the broker is assessed again against the new requirements."""
        async with self._database.tenant(principal.broker_id) as tenant:
            await queries.set_requirements(tenant, requirements, self._clock())
            await self._audit(tenant, principal, "requirements.changed")
            usdot_numbers = await queries.usdot_numbers_of_broker(tenant)
        await self._request_checks(usdot_numbers)

    async def _request_checks(self, usdot_numbers: Sequence[int]) -> None:
        await self._checks.send(check_requests(usdot_numbers), correlation_id.get())

    async def _audit(
        self, tenant: Tenant, principal: Principal, action: str, subject_id: UUID | None = None
    ) -> None:
        await add_audit_event(tenant, principal, action, now=self._clock(), subject_id=subject_id)


def check_requests(usdot_numbers: Sequence[int]) -> list[dict[str, list[int]]]:
    """One message per federal query, which takes up to fifty carriers."""
    return [
        {"usdot_numbers": list(chunk)}
        for chunk in batched(usdot_numbers, MAX_NUMBERS_PER_FETCH, strict=False)
    ]


async def _require(tenant: Tenant, carrier_id: UUID) -> Carrier:
    carrier = await queries.get_carrier(tenant, carrier_id)
    if carrier is None:
        raise NotFoundError("no such carrier")
    return carrier
