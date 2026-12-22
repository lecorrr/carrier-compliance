"""Moves announced changes from the database to the event bus.

A change and its event are saved in one transaction, so neither can exist without the other.
Publishing follows right after the commit. If that fails or the process dies in between, the next
change of any broker or the next scheduled run, whichever comes first, publishes it. An event may
be published twice, never zero times.
"""

import logging

from carrier_compliance.aws.bus import EventBus
from carrier_compliance.db.events import claim_outbox, mark_published
from carrier_compliance.db.session import Database

_BATCH = 50
_LEASE_S = 60

logger = logging.getLogger(__name__)


class OutboxPublisher:
    def __init__(self, database: Database, bus: EventBus) -> None:
        self._database = database
        self._bus = bus

    async def publish_pending(self) -> int:
        published = 0
        while True:
            async with self._database.across_brokers() as session:
                events = await claim_outbox(session, limit=_BATCH, lease_s=_LEASE_S)
            if not events:
                return published
            taken = await self._bus.publish(events)
            async with self._database.across_brokers() as session:
                await mark_published(session, taken)
            published += len(taken)
            if len(taken) < len(events):
                # The refused ones become free again when their lease ends.
                return published

    async def publish_soon(self) -> None:
        """For callers whose own work is already saved: a failure here must not fail them."""
        try:
            await self.publish_pending()
        except Exception:
            logger.exception("publishing failed, a later run will do it")
