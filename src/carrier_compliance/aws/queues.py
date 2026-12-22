import json
from collections.abc import Mapping, Sequence
from itertools import batched
from typing import TYPE_CHECKING, Any

from carrier_compliance.aws.clients import call

if TYPE_CHECKING:
    from types_boto3_sqs import SQSClient

_BATCH_SIZE = 10  # the most SendMessageBatch takes
_MAX_DELAY_S = 43_200  # the longest a message can stay invisible

type Body = Mapping[str, Any]


class QueueError(Exception):
    """SQS refused some messages of a batch."""


class Queue:
    def __init__(self, client: "SQSClient", url: str) -> None:
        self._client = client
        self._url = url

    async def send(self, bodies: Sequence[Body], correlation_id: str) -> None:
        for chunk in batched(bodies, _BATCH_SIZE, strict=False):
            answer = await call(
                self._client.send_message_batch,
                QueueUrl=self._url,
                Entries=[
                    {
                        "Id": str(index),
                        "MessageBody": json.dumps(body),
                        "MessageAttributes": {
                            "correlation_id": {"DataType": "String", "StringValue": correlation_id}
                        },
                    }
                    for index, body in enumerate(chunk)
                ],
            )
            # The call itself succeeds when single messages are refused.
            if refused := answer.get("Failed"):
                codes = sorted({entry["Code"] for entry in refused})
                raise QueueError(f"SQS refused {len(refused)} messages: {', '.join(codes)}")

    async def postpone(self, receipt_handle: str, delay_s: int) -> None:
        """Hides a failed message for this long before its next attempt."""
        await call(
            self._client.change_message_visibility,
            QueueUrl=self._url,
            ReceiptHandle=receipt_handle,
            VisibilityTimeout=min(delay_s, _MAX_DELAY_S),
        )
