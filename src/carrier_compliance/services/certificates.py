import asyncio
import hashlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from carrier_compliance.aws.documents import DocumentKey, DocumentStore, UploadForm
from carrier_compliance.aws.table import OnceStore
from carrier_compliance.aws.telemetry import Metric, correlation_id, count
from carrier_compliance.core.access import Principal
from carrier_compliance.core.errors import ConflictError, NotFoundError, ReadingFailedError
from carrier_compliance.core.events import DomainEvent, EventType
from carrier_compliance.core.ids import new_id
from carrier_compliance.core.model import (
    Certificate,
    CertificateStatus,
    CoverageKind,
    FederalRecord,
    ReadingIssue,
)
from carrier_compliance.core.names import same_company
from carrier_compliance.core.reading import check_reading
from carrier_compliance.core.rules import matches_federal_filing
from carrier_compliance.db import certificates as queries
from carrier_compliance.db.carriers import get_carrier
from carrier_compliance.db.events import add_audit_event, add_to_outbox
from carrier_compliance.db.models import CertificateRow
from carrier_compliance.db.session import Database, Tenant
from carrier_compliance.reader.contract import CertificateReader, Reading
from carrier_compliance.reader.pdf import extract_text
from carrier_compliance.services.checks import US_EASTERN, CheckService
from carrier_compliance.services.outbox import OutboxPublisher

# Longer than the reading function may run, so a lease never ends under a working one.
READING_LEASE = timedelta(minutes=3)
_ONCE_SCOPE = "read-certificate"

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class _Outcome:
    reading: Reading | None
    issues: tuple[ReadingIssue, ...]


class CertificateService:
    def __init__(
        self,
        *,
        database: Database,
        documents: DocumentStore,
        once: OnceStore,
        reader: CertificateReader,
        checks: CheckService,
        outbox: OutboxPublisher,
        clock: Callable[[], datetime],
    ) -> None:
        self._database = database
        self._documents = documents
        self._once = once
        self._reader = reader
        self._checks = checks
        self._outbox = outbox
        self._clock = clock

    async def read_upload(self, key: DocumentKey, version: str) -> None:
        """Handles one uploaded file. The reading is paid for, so a message that S3 or SQS
        delivers twice must not lead to a second one."""
        once_key = f"{key.certificate_id}#{version}"
        if not await self._once.claim(_ONCE_SCOPE, once_key, READING_LEASE):
            logger.info("already read", extra={"certificate_id": str(key.certificate_id)})
            return
        try:
            await self._read(key, version)
        except Exception:
            await self._once.release(_ONCE_SCOPE, once_key)
            raise
        await self._once.done(_ONCE_SCOPE, once_key)

    async def _read(self, key: DocumentKey, version: str) -> None:
        usdot_number = await self._start(key, version)
        if usdot_number is None:
            return
        data = await self._documents.fetch(key, version)
        record = await self._checks.record_of(usdot_number)
        outcome = await self._examine(data)
        accepted = (
            outcome.reading is not None
            and not outcome.issues
            and self._agrees_with_register(outcome.reading.certificate, record)
        )
        async with self._database.tenant(key.broker_id) as tenant:
            row = await queries.get_certificate(tenant, key.certificate_id, for_update=True)
            if row is None or row.status != CertificateStatus.READING:
                return
            row.file_sha256 = hashlib.sha256(data).digest()
            row.issues = [{"field": item.field, "problem": item.problem} for item in outcome.issues]
            if outcome.reading is not None:
                await queries.store_reading(
                    tenant, row, outcome.reading.certificate, read_by=outcome.reading.read_by
                )
            if accepted:
                queries.decide(row, CertificateStatus.ACCEPTED, now=self._clock())
            else:
                row.status = CertificateStatus.NEEDS_REVIEW
            await self._announce(tenant, row, usdot_number)
        self._measure(outcome, accepted=accepted)
        if accepted:
            await self._checks.reassess(key.broker_id, usdot_number)
        else:
            await self._outbox.publish_soon()

    async def _start(self, key: DocumentKey, version: str) -> int | None:
        """The carrier's number, or None when there is nothing to do: the carrier was removed,
        or a later upload used the same form after the first file was taken."""
        async with self._database.tenant(key.broker_id) as tenant:
            row = await queries.get_certificate(tenant, key.certificate_id, for_update=True)
            if row is None:
                return None
            if row.status == CertificateStatus.AWAITING_UPLOAD:
                row.status = CertificateStatus.READING
                row.file_version = version
            elif row.status != CertificateStatus.READING or row.file_version != version:
                logger.warning(
                    "upload ignored, this certificate already has its file",
                    extra={"certificate_id": str(key.certificate_id)},
                )
                return None
            carrier = await get_carrier(tenant, row.carrier_id)
            return carrier.usdot_number if carrier else None

    async def _examine(self, data: bytes) -> _Outcome:
        try:
            text = await asyncio.to_thread(extract_text, data)
            if not text:
                return _Outcome(None, (ReadingIssue("document", "scanned_without_text"),))
            reading = await self._reader.read(text)
        except ReadingFailedError as error:
            logger.info("certificate not readable", extra={"reason": str(error)})
            return _Outcome(None, (ReadingIssue("document", str(error)),))
        return _Outcome(reading, check_reading(reading.certificate, text))

    def _agrees_with_register(self, certificate: Certificate, record: FederalRecord) -> bool:
        names = [name for name in (record.legal_name, record.dba_name) if name]
        today = self._clock().astimezone(US_EASTERN).date()
        return any(
            same_company(certificate.insured_name, name) for name in names
        ) and matches_federal_filing(record, certificate, today)

    @staticmethod
    def _measure(outcome: _Outcome, *, accepted: bool) -> None:
        count(Metric.CERTIFICATES_ACCEPTED if accepted else Metric.CERTIFICATES_FOR_REVIEW)
        if outcome.reading is not None:
            count(Metric.MODEL_COST_MICRO_USD, outcome.reading.cost_micro_usd)

    async def _announce(self, tenant: Tenant, row: CertificateRow, usdot_number: int) -> None:
        await add_to_outbox(
            tenant,
            DomainEvent(
                id=new_id(),
                broker_id=tenant.broker_id,
                type=EventType.CERTIFICATE_PROCESSED,
                occurred_at=self._clock(),
                correlation_id=correlation_id.get(),
                data={
                    "certificate_id": str(row.id),
                    "carrier_id": str(row.carrier_id),
                    "usdot_number": usdot_number,
                    "status": row.status,
                    "issues": row.issues,
                },
            ),
        )


class CertificateDesk:
    """What people do with certificates. Kept apart from reading them, so the API needs
    neither the model provider's key nor its library."""

    def __init__(
        self,
        *,
        database: Database,
        documents: DocumentStore,
        checks: CheckService,
        clock: Callable[[], datetime],
    ) -> None:
        self._database = database
        self._documents = documents
        self._checks = checks
        self._clock = clock

    async def request_upload(
        self, principal: Principal, carrier_id: UUID
    ) -> tuple[CertificateRow, UploadForm]:
        async with self._database.tenant(principal.broker_id) as tenant:
            if await get_carrier(tenant, carrier_id) is None:
                raise NotFoundError("no such carrier")
            row = await queries.add_certificate(tenant, carrier_id)
            await add_audit_event(
                tenant, principal, "certificate.requested", now=self._clock(), subject_id=row.id
            )
        form = await self._documents.upload_form(DocumentKey(principal.broker_id, row.id))
        return row, form

    async def get(self, principal: Principal, certificate_id: UUID) -> CertificateRow:
        async with self._database.tenant(principal.broker_id) as tenant:
            row = await queries.get_certificate(tenant, certificate_id)
        if row is None:
            raise NotFoundError("no such certificate")
        return row

    async def of_carrier(
        self, principal: Principal, carrier_id: UUID, *, limit: int
    ) -> Sequence[CertificateRow]:
        async with self._database.tenant(principal.broker_id) as tenant:
            if await get_carrier(tenant, carrier_id) is None:
                raise NotFoundError("no such carrier")
            return await queries.list_certificates(tenant, carrier_id, limit=limit)

    async def accept(
        self,
        principal: Principal,
        certificate_id: UUID,
        *,
        corrected: Certificate | None,
        note: str | None,
    ) -> CertificateRow:
        """A person vouches for the values, either as read or as corrected."""
        async with self._database.tenant(principal.broker_id) as tenant:
            row = await self._for_decision(tenant, certificate_id)
            if corrected is not None:
                await queries.store_reading(tenant, row, corrected)
            certificate = corrected or queries.to_certificate(row)
            if not certificate.insured_name or not any(
                item.kind is CoverageKind.AUTO_LIABILITY for item in certificate.coverages
            ):
                raise ConflictError("enter the insured company and its auto liability policy")
            queries.decide(
                row,
                CertificateStatus.ACCEPTED,
                now=self._clock(),
                decided_by=principal.id,
                note=note,
            )
            await add_audit_event(
                tenant, principal, "certificate.accepted", now=self._clock(), subject_id=row.id
            )
            carrier = await get_carrier(tenant, row.carrier_id)
        if carrier is not None:
            await self._checks.reassess(principal.broker_id, carrier.usdot_number)
        return await self.get(principal, certificate_id)

    async def reject(
        self, principal: Principal, certificate_id: UUID, *, note: str
    ) -> CertificateRow:
        async with self._database.tenant(principal.broker_id) as tenant:
            row = await self._for_decision(tenant, certificate_id)
            queries.decide(
                row,
                CertificateStatus.REJECTED,
                now=self._clock(),
                decided_by=principal.id,
                note=note,
            )
            await add_audit_event(
                tenant, principal, "certificate.rejected", now=self._clock(), subject_id=row.id
            )
        return await self.get(principal, certificate_id)

    @staticmethod
    async def _for_decision(tenant: Tenant, certificate_id: UUID) -> CertificateRow:
        row = await queries.get_certificate(tenant, certificate_id, for_update=True)
        if row is None:
            raise NotFoundError("no such certificate")
        if row.status != CertificateStatus.NEEDS_REVIEW:
            raise ConflictError(f"the certificate is {row.status}, not waiting for review")
        return row
