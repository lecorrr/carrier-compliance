"""The scheduled work."""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from carrier_compliance.aws.queues import Queue
from carrier_compliance.aws.telemetry import Metric, correlation_id, count
from carrier_compliance.db import carriers as queries
from carrier_compliance.db.session import Database
from carrier_compliance.services.carriers import check_requests

_PAGE = 1000
# A day between two sweeps, plus time for the queue to drain.
STALE_AFTER = timedelta(hours=26)
_KEEP_PUBLISHED_EVENTS = timedelta(days=30)
_KEEP_UNUSED_UPLOADS = timedelta(days=1)

logger = logging.getLogger(__name__)


class RoutineService:
    def __init__(self, *, database: Database, checks: Queue, clock: Callable[[], datetime]) -> None:
        self._database = database
        self._checks = checks
        self._clock = clock

    async def queue_daily_checks(self) -> int:
        """Queues every carrier that any broker watches, each number once."""
        last, total = 0, 0
        while True:
            async with self._database.across_brokers() as session:
                numbers = await queries.watched_usdot_numbers(session, after=last, limit=_PAGE)
            if not numbers:
                break
            await self._checks.send(check_requests(numbers), correlation_id.get())
            last = numbers[-1]
            total += len(numbers)
        logger.info("daily checks queued", extra={"carriers": total})
        return total

    async def tidy_up(self) -> int:
        """Reports carriers that were not checked in time and removes what has expired."""
        now = self._clock()
        async with self._database.across_brokers() as session:
            stale = await queries.count_stale_carriers(session, now - STALE_AFTER)
            await queries.purge_expired(
                session,
                events_before=now - _KEEP_PUBLISHED_EVENTS,
                uploads_before=now - _KEEP_UNUSED_UPLOADS,
            )
        count(Metric.STALE_CARRIERS, stale)
        if stale:
            logger.warning("carriers not checked in time", extra={"carriers": stale})
        return stale
