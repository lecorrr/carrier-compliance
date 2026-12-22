"""The outbox, the webhook endpoints it feeds and the audit trail."""

from collections.abc import Sequence
from datetime import datetime
from typing import cast
from uuid import UUID

from sqlalchemy import delete, func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from carrier_compliance.core.access import Principal
from carrier_compliance.core.events import DomainEvent, EventData
from carrier_compliance.core.ids import new_id
from carrier_compliance.db.models import AuditEvent, OutboxEvent, WebhookEndpoint
from carrier_compliance.db.session import Tenant


async def add_to_outbox(tenant: Tenant, event: DomainEvent) -> None:
    """In the caller's transaction: the change and its announcement are saved together."""
    await tenant.session.execute(
        insert(OutboxEvent).values(
            id=event.id,
            broker_id=tenant.broker_id,
            type=event.type,
            data=event.data,
            correlation_id=event.correlation_id,
            occurred_at=event.occurred_at,
        )
    )


async def claim_outbox(session: AsyncSession, *, limit: int, lease_s: int) -> list[DomainEvent]:
    rows = await session.execute(
        text("SELECT * FROM claim_outbox_events(:limit, :lease_s) ORDER BY id"),
        {"limit": limit, "lease_s": lease_s},
    )
    return [
        DomainEvent(
            id=row.id,
            broker_id=row.broker_id,
            type=row.type,
            occurred_at=row.occurred_at,
            correlation_id=row.correlation_id,
            data=cast(EventData, row.data),
        )
        for row in rows
    ]


async def mark_published(session: AsyncSession, event_ids: Sequence[UUID]) -> None:
    await session.execute(
        text("SELECT mark_outbox_published(CAST(:ids AS uuid[]))"), {"ids": list(event_ids)}
    )


async def add_endpoint(
    tenant: Tenant, *, endpoint_id: UUID, url: str, sealed_secret: bytes
) -> WebhookEndpoint:
    endpoint = WebhookEndpoint(
        id=endpoint_id, broker_id=tenant.broker_id, url=url, sealed_secret=sealed_secret
    )
    tenant.session.add(endpoint)
    await tenant.session.flush()
    await tenant.session.refresh(endpoint)
    return endpoint


async def list_endpoints(tenant: Tenant) -> Sequence[WebhookEndpoint]:
    query = (
        select(WebhookEndpoint)
        .where(WebhookEndpoint.broker_id == tenant.broker_id)
        .order_by(WebhookEndpoint.id)
    )
    return (await tenant.session.scalars(query)).all()


async def count_endpoints(tenant: Tenant) -> int:
    query = select(func.count()).where(WebhookEndpoint.broker_id == tenant.broker_id)
    return await tenant.session.scalar(query) or 0


async def get_endpoint(tenant: Tenant, endpoint_id: UUID) -> WebhookEndpoint | None:
    query = select(WebhookEndpoint).where(
        WebhookEndpoint.id == endpoint_id, WebhookEndpoint.broker_id == tenant.broker_id
    )
    return await tenant.session.scalar(query)


async def remove_endpoint(tenant: Tenant, endpoint_id: UUID) -> bool:
    result = await tenant.session.execute(
        delete(WebhookEndpoint)
        .where(WebhookEndpoint.id == endpoint_id, WebhookEndpoint.broker_id == tenant.broker_id)
        .returning(WebhookEndpoint.id)
    )
    return result.first() is not None


async def add_audit_event(
    tenant: Tenant,
    principal: Principal,
    action: str,
    *,
    now: datetime,
    subject_id: UUID | None = None,
) -> None:
    await tenant.session.execute(
        insert(AuditEvent).values(
            id=new_id(),
            broker_id=tenant.broker_id,
            actor_kind=principal.kind,
            actor_id=principal.id,
            action=action,
            subject_id=subject_id,
            happened_at=now,
        )
    )
