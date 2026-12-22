from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import Select, delete, insert, select, text
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from carrier_compliance.core.ids import new_id
from carrier_compliance.core.model import ComplianceStatus, Finding, Requirements
from carrier_compliance.db.models import BrokerRequirements, Carrier, CarrierFinding
from carrier_compliance.db.session import Tenant


async def add_carrier(tenant: Tenant, usdot_number: int) -> tuple[Carrier, bool]:
    """Returns the carrier and whether it is new. Adding one twice is not an error."""
    created = await tenant.session.scalar(
        postgres_insert(Carrier)
        .values(id=new_id(), broker_id=tenant.broker_id, usdot_number=usdot_number)
        .on_conflict_do_nothing(constraint="carriers_one_per_broker")
        .returning(Carrier.id)
    )
    query = _with_findings().where(
        Carrier.broker_id == tenant.broker_id, Carrier.usdot_number == usdot_number
    )
    carrier = (await tenant.session.scalars(query)).one()
    return carrier, created is not None


async def get_carrier(tenant: Tenant, carrier_id: UUID) -> Carrier | None:
    query = _with_findings().where(Carrier.id == carrier_id, Carrier.broker_id == tenant.broker_id)
    return await tenant.session.scalar(query)


async def list_carriers(
    tenant: Tenant,
    *,
    status: ComplianceStatus | None,
    finding: str | None,
    before: UUID | None,
    limit: int,
) -> Sequence[Carrier]:
    query = _with_findings().where(Carrier.broker_id == tenant.broker_id)
    if status is not None:
        query = query.where(Carrier.status == status)
    if finding is not None:
        query = query.where(
            select(CarrierFinding.carrier_id)
            .where(
                CarrierFinding.carrier_id == Carrier.id,
                CarrierFinding.broker_id == tenant.broker_id,
                CarrierFinding.code == finding,
            )
            .exists()
        )
    if before is not None:
        query = query.where(Carrier.id < before)
    return (await tenant.session.scalars(query.order_by(Carrier.id.desc()).limit(limit))).all()


async def lock_carriers(tenant: Tenant, usdot_numbers: Sequence[int]) -> Sequence[Carrier]:
    """In id order, so two workers that share carriers cannot wait for each other."""
    query = (
        _with_findings()
        .where(Carrier.broker_id == tenant.broker_id, Carrier.usdot_number.in_(usdot_numbers))
        .order_by(Carrier.id)
        .with_for_update(of=Carrier)
    )
    return (await tenant.session.scalars(query)).all()


async def remove_carrier(tenant: Tenant, carrier_id: UUID) -> bool:
    result = await tenant.session.execute(
        delete(Carrier)
        .where(Carrier.id == carrier_id, Carrier.broker_id == tenant.broker_id)
        .returning(Carrier.id)
    )
    return result.first() is not None


async def replace_findings(tenant: Tenant, carrier: Carrier, findings: Sequence[Finding]) -> None:
    await tenant.session.execute(
        delete(CarrierFinding).where(
            CarrierFinding.carrier_id == carrier.id, CarrierFinding.broker_id == tenant.broker_id
        )
    )
    if findings:
        await tenant.session.execute(
            insert(CarrierFinding),
            [
                {
                    "carrier_id": carrier.id,
                    "broker_id": tenant.broker_id,
                    "code": finding.code,
                    "subject": finding.subject,
                    "severity": finding.severity,
                    "message": finding.message,
                    "effective_on": finding.effective_on,
                }
                for finding in findings
            ],
        )


async def get_requirements(tenant: Tenant) -> Requirements:
    row = await tenant.session.get(BrokerRequirements, tenant.broker_id)
    if row is None:
        return Requirements()
    return Requirements(
        auto_liability_usd=row.auto_liability_usd,
        cargo_usd=row.cargo_usd,
        expiry_notice_days=row.expiry_notice_days,
        certificate_required=row.certificate_required,
    )


async def set_requirements(tenant: Tenant, requirements: Requirements, now: datetime) -> None:
    values = {
        "auto_liability_usd": requirements.auto_liability_usd,
        "cargo_usd": requirements.cargo_usd,
        "expiry_notice_days": requirements.expiry_notice_days,
        "certificate_required": requirements.certificate_required,
        "updated_at": now,
    }
    await tenant.session.execute(
        postgres_insert(BrokerRequirements)
        .values(broker_id=tenant.broker_id, **values)
        .on_conflict_do_update(index_elements=[BrokerRequirements.broker_id], set_=values)
    )


async def usdot_numbers_of_broker(tenant: Tenant) -> Sequence[int]:
    query = select(Carrier.usdot_number).where(Carrier.broker_id == tenant.broker_id)
    return (await tenant.session.scalars(query.order_by(Carrier.usdot_number))).all()


async def watched_usdot_numbers(session: AsyncSession, *, after: int, limit: int) -> list[int]:
    rows = await session.scalars(
        text("SELECT usdot_number FROM watched_usdot_numbers(:after, :limit)"),
        {"after": after, "limit": limit},
    )
    return list(rows)


async def brokers_watching(session: AsyncSession, usdot_numbers: Sequence[int]) -> list[UUID]:
    rows = await session.scalars(
        text("SELECT broker_id FROM brokers_watching(CAST(:numbers AS integer[]))"),
        {"numbers": list(usdot_numbers)},
    )
    return list(rows)


async def count_stale_carriers(session: AsyncSession, before: datetime) -> int:
    count = await session.scalar(text("SELECT count_stale_carriers(:before)"), {"before": before})
    return count or 0


async def purge_expired(
    session: AsyncSession, *, events_before: datetime, uploads_before: datetime
) -> None:
    await session.execute(
        text("SELECT purge_expired(:events, :uploads)"),
        {"events": events_before, "uploads": uploads_before},
    )


def _with_findings() -> Select[Carrier]:
    return select(Carrier).options(selectinload(Carrier.findings))
