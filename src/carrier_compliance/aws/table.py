"""The DynamoDB table: data read only by key, written often and expiring by itself.

| What | pk | sk |
|---|---|---|
| Latest federal record | USDOT#<number> | RECORD |
| Check history | BROKER#<id>#CARRIER#<id> | CHECK#<time> |
| Webhook deliveries | BROKER#<id>#ENDPOINT#<id> | EVENT#<event id> |
| Work done once | ONCE#<scope>#<key> | ONCE |
| Rate limits | RATE#<scope>#<subject> | WINDOW#<start> |
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, cast
from uuid import UUID

from pydantic import TypeAdapter

from carrier_compliance.aws.clients import call
from carrier_compliance.core.errors import TooManyRequestsError, WorkInProgressError
from carrier_compliance.core.model import ComplianceStatus, FederalRecord, Finding

if TYPE_CHECKING:
    from types_boto3_dynamodb import DynamoDBClient

type Clock = Callable[[], datetime]
type Item = Mapping[str, Any]  # DynamoDB's wire format; taken apart in this module only

_RECORD_LIFETIME = timedelta(days=7)
# Freight brokers keep records of each transaction for three years (49 CFR 371.3).
_HISTORY_LIFETIME = timedelta(days=3 * 365)
_DELIVERY_LIFETIME = timedelta(days=30)
_ONCE_LIFETIME = timedelta(days=30)

_RECORD: TypeAdapter[FederalRecord] = TypeAdapter(FederalRecord)


@dataclass(frozen=True, slots=True)
class CheckEntry:
    checked_at: datetime
    status: ComplianceStatus
    findings: tuple[Finding, ...]
    federal_as_of: datetime


_CHECK: TypeAdapter[CheckEntry] = TypeAdapter(CheckEntry)


class DeliveryState(StrEnum):
    RETRYING = "retrying"
    DELIVERED = "delivered"
    GAVE_UP = "gave_up"


@dataclass(frozen=True, slots=True)
class Delivery:
    event_id: str
    event_type: str
    state: DeliveryState
    attempts: int
    last_result: str
    updated_at: datetime


class _Table:
    def __init__(self, client: "DynamoDBClient", name: str, clock: Clock) -> None:
        self._client = client
        self._name = name
        self._clock = clock

    async def ping(self) -> None:
        await call(
            self._client.get_item,
            TableName=self._name,
            Key={"pk": {"S": "PING"}, "sk": {"S": "PING"}},
        )

    def _expiry(self, lifetime: timedelta) -> dict[str, str]:
        return {"N": str(int((self._clock() + lifetime).timestamp()))}


class FederalRecordCache(_Table):
    async def put(self, record: FederalRecord) -> None:
        """Keeps the newest: two workers may finish in the other order than they started."""
        try:
            await call(
                self._client.put_item,
                TableName=self._name,
                Item={
                    "pk": {"S": f"USDOT#{record.usdot_number}"},
                    "sk": {"S": "RECORD"},
                    "fetched_at": {"S": record.fetched_at.isoformat()},
                    "body": {"S": _RECORD.dump_json(record).decode()},
                    "expires_at": self._expiry(_RECORD_LIFETIME),
                },
                ConditionExpression="attribute_not_exists(pk) OR fetched_at < :fetched_at",
                ExpressionAttributeValues={":fetched_at": {"S": record.fetched_at.isoformat()}},
            )
        except self._client.exceptions.ConditionalCheckFailedException:
            return

    async def get(self, usdot_number: int) -> FederalRecord | None:
        answer = await call(
            self._client.get_item,
            TableName=self._name,
            Key={"pk": {"S": f"USDOT#{usdot_number}"}, "sk": {"S": "RECORD"}},
        )
        item: Item | None = answer.get("Item")
        return _RECORD.validate_json(item["body"]["S"]) if item else None


class CheckHistory(_Table):
    async def add(self, broker_id: UUID, carrier_id: UUID, entry: CheckEntry) -> None:
        await call(
            self._client.put_item,
            TableName=self._name,
            Item={
                "pk": {"S": self._key(broker_id, carrier_id)},
                "sk": {"S": f"CHECK#{entry.checked_at.isoformat()}"},
                "body": {"S": _CHECK.dump_json(entry).decode()},
                "expires_at": self._expiry(_HISTORY_LIFETIME),
            },
        )

    async def newest_first(
        self, broker_id: UUID, carrier_id: UUID, *, before: datetime | None, limit: int
    ) -> list[CheckEntry]:
        upper = f"CHECK#{before.isoformat()}" if before else "CHECK$"  # "$" sorts after "#"
        answer = await call(
            self._client.query,
            TableName=self._name,
            KeyConditionExpression="pk = :pk AND sk < :upper",
            ExpressionAttributeValues={
                ":pk": {"S": self._key(broker_id, carrier_id)},
                ":upper": {"S": upper},
            },
            ScanIndexForward=False,
            Limit=limit,
        )
        items: list[Item] = list(answer["Items"])
        return [_CHECK.validate_json(item["body"]["S"]) for item in items]

    @staticmethod
    def _key(broker_id: UUID, carrier_id: UUID) -> str:
        return f"BROKER#{broker_id}#CARRIER#{carrier_id}"


class DeliveryLog(_Table):
    async def is_delivered(self, broker_id: UUID, endpoint_id: UUID, event_id: str) -> bool:
        answer = await call(
            self._client.get_item,
            TableName=self._name,
            Key=self._item_key(broker_id, endpoint_id, event_id),
            ConsistentRead=True,
        )
        item: Item | None = answer.get("Item")
        return item is not None and item["state"]["S"] == DeliveryState.DELIVERED

    async def record(
        self,
        broker_id: UUID,
        endpoint_id: UUID,
        event_id: str,
        *,
        event_type: str,
        state: DeliveryState,
        result: str,
    ) -> None:
        await call(
            self._client.update_item,
            TableName=self._name,
            Key=self._item_key(broker_id, endpoint_id, event_id),
            UpdateExpression=(
                "SET #state = :state, event_type = :type, last_result = :result, "
                "updated_at = :now, expires_at = :expires ADD attempts :one"
            ),
            ExpressionAttributeNames={"#state": "state"},
            ExpressionAttributeValues={
                ":state": {"S": state},
                ":type": {"S": event_type},
                ":result": {"S": result},
                ":now": {"S": self._clock().isoformat()},
                ":expires": self._expiry(_DELIVERY_LIFETIME),
                ":one": {"N": "1"},
            },
        )

    async def newest_first(self, broker_id: UUID, endpoint_id: UUID, limit: int) -> list[Delivery]:
        answer = await call(
            self._client.query,
            TableName=self._name,
            KeyConditionExpression="pk = :pk AND begins_with(sk, :prefix)",
            ExpressionAttributeValues={
                ":pk": {"S": f"BROKER#{broker_id}#ENDPOINT#{endpoint_id}"},
                ":prefix": {"S": "EVENT#"},
            },
            ScanIndexForward=False,
            Limit=limit,
        )
        items: list[Item] = list(answer["Items"])
        return [
            Delivery(
                event_id=item["sk"]["S"].removeprefix("EVENT#"),
                event_type=item["event_type"]["S"],
                state=DeliveryState(item["state"]["S"]),
                attempts=int(item["attempts"]["N"]),
                last_result=item["last_result"]["S"],
                updated_at=datetime.fromisoformat(item["updated_at"]["S"]),
            )
            for item in items
        ]

    @staticmethod
    def _item_key(broker_id: UUID, endpoint_id: UUID, event_id: str) -> dict[str, Any]:
        return {
            "pk": {"S": f"BROKER#{broker_id}#ENDPOINT#{endpoint_id}"},
            "sk": {"S": f"EVENT#{event_id}"},
        }


class OnceStore(_Table):
    """SQS delivers a message at least once. This makes the expensive part of handling it
    happen once: a worker claims the key for the length of its lease, then marks it done."""

    async def claim(self, scope: str, key: str, lease: timedelta) -> bool:
        """True when the caller should do the work, False when it is already done.

        Raises WorkInProgressError while another worker's lease is running."""
        now = self._clock()
        try:
            await call(
                self._client.put_item,
                TableName=self._name,
                Item={
                    **self._item_key(scope, key),
                    "state": {"S": "claimed"},
                    "lease_until": {"N": str(int((now + lease).timestamp()))},
                    "expires_at": self._expiry(_ONCE_LIFETIME),
                },
                ConditionExpression=(
                    "attribute_not_exists(pk) OR (#state = :claimed AND lease_until < :now)"
                ),
                ExpressionAttributeNames={"#state": "state"},
                ExpressionAttributeValues={
                    ":claimed": {"S": "claimed"},
                    ":now": {"N": str(int(now.timestamp()))},
                },
                ReturnValuesOnConditionCheckFailure="ALL_OLD",
            )
        except self._client.exceptions.ConditionalCheckFailedException as error:
            existing = cast(Item, error.response.get("Item") or {})
            if existing.get("state", {}).get("S") == "done":
                return False
            raise WorkInProgressError(f"{scope} {key} is being handled by another worker") from None
        return True

    async def done(self, scope: str, key: str) -> None:
        await call(
            self._client.update_item,
            TableName=self._name,
            Key=self._item_key(scope, key),
            UpdateExpression="SET #state = :done REMOVE lease_until",
            ExpressionAttributeNames={"#state": "state"},
            ExpressionAttributeValues={":done": {"S": "done"}},
        )

    async def release(self, scope: str, key: str) -> None:
        """After a failure, so that the retry does not have to wait for the lease to end."""
        await call(self._client.delete_item, TableName=self._name, Key=self._item_key(scope, key))

    @staticmethod
    def _item_key(scope: str, key: str) -> dict[str, Any]:
        return {"pk": {"S": f"ONCE#{scope}#{key}"}, "sk": {"S": "ONCE"}}


class RateLimiter(_Table):
    async def hit(self, scope: str, subject: str, *, limit: int, window: timedelta) -> None:
        """Counts in fixed windows with an atomic add, so every function instance sees the
        same number."""
        now = int(self._clock().timestamp())
        window_s = int(window.total_seconds())
        start = now - now % window_s
        answer = await call(
            self._client.update_item,
            TableName=self._name,
            Key={"pk": {"S": f"RATE#{scope}#{subject}"}, "sk": {"S": f"WINDOW#{start}"}},
            UpdateExpression="ADD hits :one SET expires_at = :expires",
            ExpressionAttributeValues={
                ":one": {"N": "1"},
                ":expires": {"N": str(start + 2 * window_s)},
            },
            ReturnValues="UPDATED_NEW",
        )
        attributes: Item = answer["Attributes"]
        if int(attributes["hits"]["N"]) > limit:
            raise TooManyRequestsError(
                "too many attempts, try again later", retry_after_s=start + window_s - now
            )
