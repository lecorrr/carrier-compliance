"""Handles a batch of SQS messages one by one and tells Lambda which ones failed, so that one
bad message does not bring the good ones back."""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from carrier_compliance.aws.queues import Queue
from carrier_compliance.aws.telemetry import correlated
from carrier_compliance.core.errors import (
    ConfigError,
    FederalFormatError,
    FederalUnavailableError,
    ReaderUnavailableError,
    RetryLaterError,
    WorkInProgressError,
)
from carrier_compliance.core.retry import CHECK_DELAYS_S, delay_before_next

# Waiting does not repair these. They go to the dead-letter queue in seconds, where the alarm
# is, and not after an hour of retries.
_PERMANENT = (ConfigError, FederalFormatError, ValidationError)
_EXPECTED = (
    FederalUnavailableError,
    ReaderUnavailableError,
    RetryLaterError,
    WorkInProgressError,
)
_PERMANENT_DELAY_S = 1

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Message:
    id: str
    receipt_handle: str
    body: str
    attempt: int
    correlation_id: str


type Handle = Callable[[Message], Awaitable[None]]


def parse_messages(event: dict[str, Any]) -> list[Message]:
    return [
        Message(
            id=record["messageId"],
            receipt_handle=record["receiptHandle"],
            body=record["body"],
            attempt=int(record["attributes"]["ApproximateReceiveCount"]),
            correlation_id=record.get("messageAttributes", {})
            .get("correlation_id", {})
            .get("stringValue")
            or uuid4().hex,
        )
        for record in event["Records"]
    ]


async def process(event: dict[str, Any], handle: Handle, queue: Queue) -> dict[str, Any]:
    failed: list[str] = []
    for message in parse_messages(event):
        with correlated(message.correlation_id):
            try:
                await handle(message)
            except Exception as error:  # noqa: BLE001 - logged and handed back to the queue
                await _put_back(message, error, queue)
                failed.append(message.id)
    return {"batchItemFailures": [{"itemIdentifier": item} for item in failed]}


async def _put_back(message: Message, error: Exception, queue: Queue) -> None:
    delay_s = _delay(error, message.attempt)
    details = {"message_id": message.id, "attempt": message.attempt, "next_attempt_in_s": delay_s}
    if isinstance(error, _EXPECTED):
        logger.warning("message put back: %s", error, extra=details)
    else:
        logger.error("message failed", exc_info=error, extra=details)
    try:
        await queue.postpone(message.receipt_handle, delay_s)
    except Exception:
        # The message then comes back after the queue's own timeout.
        logger.exception("could not set the delay", extra=details)


def _delay(error: Exception, attempt: int) -> int:
    if isinstance(error, RetryLaterError):
        return error.delay_s
    if isinstance(error, _PERMANENT):
        return _PERMANENT_DELAY_S
    return delay_before_next(attempt, CHECK_DELAYS_S)
