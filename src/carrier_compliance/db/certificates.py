from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import Select, delete, insert, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import selectinload

from carrier_compliance.core.ids import new_id
from carrier_compliance.core.model import Certificate, CertificateStatus, Coverage, CoverageKind
from carrier_compliance.db.models import CertificateRow, CoverageRow
from carrier_compliance.db.session import Tenant


async def add_certificate(tenant: Tenant, carrier_id: UUID) -> CertificateRow:
    row = CertificateRow(id=new_id(), broker_id=tenant.broker_id, carrier_id=carrier_id)
    tenant.session.add(row)
    await tenant.session.flush()
    found = await get_certificate(tenant, row.id)
    assert found is not None  # noqa: S101 - inserted above, in the same transaction
    return found


async def get_certificate(
    tenant: Tenant, certificate_id: UUID, *, for_update: bool = False
) -> CertificateRow | None:
    query = _with_coverages().where(
        CertificateRow.id == certificate_id, CertificateRow.broker_id == tenant.broker_id
    )
    if for_update:
        query = query.with_for_update(of=CertificateRow)
    return await tenant.session.scalar(query.execution_options(populate_existing=True))


async def list_certificates(
    tenant: Tenant, carrier_id: UUID, *, limit: int
) -> Sequence[CertificateRow]:
    query = (
        _with_coverages()
        .where(
            CertificateRow.carrier_id == carrier_id, CertificateRow.broker_id == tenant.broker_id
        )
        .order_by(CertificateRow.id.desc())
        .limit(limit)
    )
    return (await tenant.session.scalars(query)).all()


async def certificates_in_use(
    tenant: Tenant, carrier_ids: Sequence[UUID]
) -> dict[UUID, Certificate]:
    """The most recently accepted certificate of each carrier that has one."""
    query = (
        _with_coverages()
        .where(
            CertificateRow.carrier_id.in_(carrier_ids),
            CertificateRow.broker_id == tenant.broker_id,
            CertificateRow.status == CertificateStatus.ACCEPTED,
        )
        .ext(distinct_on(CertificateRow.carrier_id))
        .order_by(CertificateRow.carrier_id, CertificateRow.decided_at.desc())
    )
    rows = (await tenant.session.scalars(query)).all()
    return {row.carrier_id: to_certificate(row) for row in rows}


async def store_reading(
    tenant: Tenant, row: CertificateRow, certificate: Certificate, *, read_by: str | None = None
) -> None:
    row.insured_name = certificate.insured_name
    row.certificate_holder = certificate.certificate_holder
    row.issued_on = certificate.issued_on
    if read_by is not None:
        row.read_by = read_by
    await tenant.session.execute(
        delete(CoverageRow).where(
            CoverageRow.certificate_id == row.id, CoverageRow.broker_id == tenant.broker_id
        )
    )
    if certificate.coverages:
        await tenant.session.execute(
            insert(CoverageRow),
            [
                {
                    "certificate_id": row.id,
                    "position": position,
                    "broker_id": tenant.broker_id,
                    "kind": coverage.kind,
                    "insurer": coverage.insurer,
                    "policy_number": coverage.policy_number,
                    "effective_on": coverage.effective_on,
                    "expires_on": coverage.expires_on,
                    "limit_usd": coverage.limit_usd,
                }
                for position, coverage in enumerate(certificate.coverages)
            ],
        )


def decide(
    row: CertificateRow,
    status: CertificateStatus,
    *,
    now: datetime,
    decided_by: UUID | None = None,
    note: str | None = None,
) -> None:
    row.status = status
    row.decided_at = now
    row.decided_by = decided_by
    row.decision_note = note


def to_certificate(row: CertificateRow) -> Certificate:
    return Certificate(
        insured_name=row.insured_name or "",
        certificate_holder=row.certificate_holder,
        issued_on=row.issued_on,
        coverages=tuple(
            Coverage(
                kind=CoverageKind(coverage.kind),
                insurer=coverage.insurer,
                policy_number=coverage.policy_number,
                effective_on=coverage.effective_on,
                expires_on=coverage.expires_on,
                limit_usd=coverage.limit_usd,
            )
            for coverage in row.coverages
        ),
    )


def _with_coverages() -> Select[CertificateRow]:
    return select(CertificateRow).options(selectinload(CertificateRow.coverages))
