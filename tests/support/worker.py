"""Does what Lambda's queue pollers do: takes messages, calls the handler with the event Lambda
would build, deletes what succeeded and leaves the rest."""

import json
from typing import TYPE_CHECKING, Any, Protocol

import boto3
import pytest

from carrier_compliance.aws.queues import Queue
from carrier_compliance.container import Container
from carrier_compliance.entrypoints import workers
from carrier_compliance.entrypoints.batch import Handle, process

if TYPE_CHECKING:
    from types_boto3_sqs.type_defs import MessageTypeDef


class Queues(Protocol):
    @property
    def bucket(self) -> str: ...
    @property
    def checks_queue(self) -> str: ...
    @property
    def orders_queue(self) -> str: ...
    @property
    def announcements_queue(self) -> str: ...


class Worker:
    def __init__(
        self, container: Container, queues: Queues, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._queues = queues
        self._sqs = boto3.client("sqs")
        monkeypatch.setattr(workers, "container", lambda: container)
        for url in (queues.checks_queue, queues.orders_queue, queues.announcements_queue):
            self._empty(url)

    async def checks(self) -> list[str]:
        return await self._drain(self._queues.checks_queue, workers._check)

    async def announcements(self) -> list[str]:
        return await self._drain(self._queues.announcements_queue, workers._announce)

    async def orders(self) -> list[str]:
        return await self._drain(self._queues.orders_queue, workers._deliver)

    async def certificate(self, form: dict[str, Any], version: str | None) -> dict[str, Any]:
        """S3's event for one uploaded file, as EventBridge puts it on the queue. Without a
        version it is the event of the local emulator."""
        stored = {"key": form["fields"]["key"]} | ({"version-id": version} if version else {})
        body = {
            "source": "aws.s3",
            "detail-type": "Object Created",
            "detail": {
                "bucket": {"name": self._queues.bucket},
                "object": stored,
            },
        }
        message: MessageTypeDef = {
            "MessageId": "upload",
            "ReceiptHandle": "none",
            "Body": json.dumps(body),
            "Attributes": {"ApproximateReceiveCount": "1"},
        }
        queue = Queue(self._sqs, self._queues.checks_queue)
        return await process(_event([message]), workers._read_certificates, queue)

    async def _drain(self, url: str, handle: Handle) -> list[str]:
        """Returns the bodies of the messages that failed, each tried once."""
        failed: list[str] = []
        while messages := self._receive(url):
            result = await process(_event(messages), handle, Queue(self._sqs, url))
            bad = {item["itemIdentifier"] for item in result["batchItemFailures"]}
            for message in messages:
                if message["MessageId"] in bad:
                    failed.append(message["Body"])
                else:
                    self._sqs.delete_message(QueueUrl=url, ReceiptHandle=message["ReceiptHandle"])
        return failed

    def _receive(self, url: str) -> "list[MessageTypeDef]":
        answer = self._sqs.receive_message(
            QueueUrl=url,
            MaxNumberOfMessages=10,
            MessageAttributeNames=["All"],
            MessageSystemAttributeNames=["All"],
            VisibilityTimeout=30,
        )
        return answer.get("Messages", [])

    def _empty(self, url: str) -> None:
        while messages := self._receive(url):
            for message in messages:
                self._sqs.delete_message(QueueUrl=url, ReceiptHandle=message["ReceiptHandle"])


def _event(messages: "list[MessageTypeDef]") -> dict[str, Any]:
    return {
        "Records": [
            {
                "messageId": message["MessageId"],
                "receiptHandle": message["ReceiptHandle"],
                "body": message["Body"],
                "attributes": message.get("Attributes", {}),
                "messageAttributes": {
                    name: {"stringValue": value.get("StringValue")}
                    for name, value in message.get("MessageAttributes", {}).items()
                },
            }
            for message in messages
        ]
    }
