import json
import logging
from collections.abc import Sequence
from itertools import batched
from typing import TYPE_CHECKING
from uuid import UUID

from carrier_compliance.aws.clients import call
from carrier_compliance.core.events import SOURCE, DomainEvent

if TYPE_CHECKING:
    from types_boto3_events import EventBridgeClient

_BATCH_SIZE = 10  # the most PutEvents takes

logger = logging.getLogger(__name__)


class EventBus:
    def __init__(self, client: "EventBridgeClient", name: str) -> None:
        self._client = client
        self._name = name

    async def publish(self, events: Sequence[DomainEvent]) -> list[UUID]:
        """Returns the ids that EventBridge took. It answers 200 even when it refuses some."""
        taken: list[UUID] = []
        for chunk in batched(events, _BATCH_SIZE, strict=False):
            answer = await call(
                self._client.put_events,
                Entries=[
                    {
                        "EventBusName": self._name,
                        "Source": SOURCE,
                        "DetailType": event.type,
                        "Time": event.occurred_at,
                        "Detail": json.dumps(
                            {
                                "broker_id": str(event.broker_id),
                                "correlation_id": event.correlation_id,
                                "event": event.body(),
                            }
                        ),
                    }
                    for event in chunk
                ],
            )
            for event, entry in zip(chunk, answer["Entries"], strict=True):
                if "ErrorCode" in entry:
                    logger.warning(
                        "event refused by the bus",
                        extra={"event_id": str(event.id), "error_code": entry["ErrorCode"]},
                    )
                else:
                    taken.append(event.id)
        return taken
