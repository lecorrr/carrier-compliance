import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

from carrier_compliance.aws.table import CheckEntry, CheckHistory, FederalRecordCache
from carrier_compliance.aws.telemetry import Metric, correlation_id, count
from carrier_compliance.core.events import (
    CarrierPayload,
    DomainEvent,
    EventType,
    finding_payload,
)
from carrier_compliance.core.ids import new_id
from carrier_compliance.core.model import Assessment, ComplianceStatus, FederalRecord, Finding
from carrier_compliance.core.rules import assess
from carrier_compliance.db import carriers as carrier_queries
from carrier_compliance.db.certificates import certificates_in_use
from carrier_compliance.db.events import add_to_outbox
from carrier_compliance.db.models import Carrier
from carrier_compliance.db.session import Database, Tenant
from carrier_compliance.services.outbox import OutboxPublisher

# Policies and notices take effect on US calendar days.
US_EASTERN = ZoneInfo("America/New_York")

logger = logging.getLogger(__name__)


class Register(Protocol):
    async def fetch(self, usdot_numbers: Sequence[int]) -> dict[int, FederalRecord]: ...


class CheckService:
    def __init__(
        self,
        *,
        database: Database,
        register: Register,
        records: FederalRecordCache,
        history: CheckHistory,
        outbox: OutboxPublisher,
        clock: Callable[[], datetime],
    ) -> None:
        self._database = database
        self._register = register
        self._records = records
        self._history = history
        self._outbox = outbox
        self._clock = clock

    async def check(self, usdot_numbers: Sequence[int]) -> list[int]:
        """Fetches the federal record once and applies it for every broker that watches the
        carrier. Safe to repeat: the same facts lead to the same state and no second event.
        Returns the carriers it could not check, because their federal rows make no sense."""
        records = await self._fetch(usdot_numbers)
        async with self._database.across_brokers() as session:
            broker_ids = await carrier_queries.brokers_watching(session, list(records))
        for broker_id in broker_ids:
            await self._apply(broker_id, records)
        await self._outbox.publish_soon()
        return [number for number in usdot_numbers if number not in records]

    async def reassess(self, broker_id: UUID, usdot_number: int) -> None:
        """After a change on the broker's side, such as an accepted certificate."""
        record = await self.record_of(usdot_number)
        await self._apply(broker_id, {usdot_number: record})
        await self._outbox.publish_soon()

    async def record_of(self, usdot_number: int) -> FederalRecord:
        cached = await self._records.get(usdot_number)
        return cached or (await self._fetch([usdot_number]))[usdot_number]

    async def _fetch(self, usdot_numbers: Sequence[int]) -> dict[int, FederalRecord]:
        records = await self._register.fetch(usdot_numbers)
        async with asyncio.TaskGroup() as group:
            for record in records.values():
                group.create_task(self._records.put(record))
        return records

    async def _apply(self, broker_id: UUID, records: Mapping[int, FederalRecord]) -> None:
        entries: list[tuple[UUID, CheckEntry]] = []
        async with self._database.tenant(broker_id) as tenant:
            carriers = await carrier_queries.lock_carriers(tenant, list(records))
            requirements = await carrier_queries.get_requirements(tenant)
            certificates = await certificates_in_use(tenant, [item.id for item in carriers])
            now = self._clock()
            for carrier in carriers:
                record = records[carrier.usdot_number]
                if carrier.federal_as_of is not None and record.fetched_at < carrier.federal_as_of:
                    continue  # another worker has already applied newer facts
                assessment = assess(
                    record,
                    certificates.get(carrier.id),
                    requirements,
                    now.astimezone(US_EASTERN).date(),
                )
                await self._save(tenant, carrier, record, assessment, now)
                entries.append(
                    (
                        carrier.id,
                        CheckEntry(now, assessment.status, assessment.findings, record.fetched_at),
                    )
                )
        for carrier_id, entry in entries:
            await self._history.add(broker_id, carrier_id, entry)
        count(Metric.CARRIERS_CHECKED, len(entries))

    async def _save(
        self,
        tenant: Tenant,
        carrier: Carrier,
        record: FederalRecord,
        assessment: Assessment,
        now: datetime,
    ) -> None:
        previous_status = ComplianceStatus(carrier.status)
        known = {(item.code, item.subject, item.message) for item in carrier.findings}
        found = {(item.code, item.subject, item.message) for item in assessment.findings}
        carrier.legal_name = record.legal_name or carrier.legal_name
        carrier.status = assessment.status
        carrier.checked_at = now
        carrier.federal_as_of = record.fetched_at
        if known == found and previous_status == assessment.status:
            return
        carrier.revision += 1
        await carrier_queries.replace_findings(tenant, carrier, assessment.findings)
        await add_to_outbox(
            tenant,
            DomainEvent(
                id=new_id(),
                broker_id=tenant.broker_id,
                type=EventType.CARRIER_COMPLIANCE_CHANGED,
                occurred_at=now,
                correlation_id=correlation_id.get(),
                data=_payload(carrier, previous_status, assessment.findings, now),
            ),
        )
        logger.info(
            "carrier compliance changed",
            extra={
                "carrier_id": str(carrier.id),
                "previous_status": previous_status,
                "status": assessment.status,
                "findings": sorted(item.code for item in assessment.findings),
            },
        )


def _payload(
    carrier: Carrier,
    previous_status: ComplianceStatus,
    findings: Sequence[Finding],
    now: datetime,
) -> CarrierPayload:
    return {
        "carrier_id": str(carrier.id),
        "usdot_number": carrier.usdot_number,
        "legal_name": carrier.legal_name,
        "status": carrier.status,
        "previous_status": previous_status.value,
        "revision": carrier.revision,
        "checked_at": now.isoformat(),
        "findings": [finding_payload(item) for item in findings],
    }
