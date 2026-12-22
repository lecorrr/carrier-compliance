import logging
from typing import Any, cast

import pytest

from carrier_compliance.aws.queues import Queue
from carrier_compliance.aws.telemetry import correlation_id
from carrier_compliance.config import build_settings, secrets_to_read
from carrier_compliance.core.errors import (
    ConfigError,
    FederalFormatError,
    FederalUnavailableError,
    RetryLaterError,
)
from carrier_compliance.entrypoints.batch import Message, process
from carrier_compliance.entrypoints.workers import CheckRequest, ScheduledJob


class RecordingQueue:
    def __init__(self) -> None:
        self.postponed: dict[str, int] = {}

    async def postpone(self, receipt_handle: str, delay_s: int) -> None:
        self.postponed[receipt_handle] = delay_s


def event(*bodies: str, attempt: int = 1) -> dict[str, Any]:
    return {
        "Records": [
            {
                "messageId": f"m{index}",
                "receiptHandle": f"r{index}",
                "body": body,
                "attributes": {"ApproximateReceiveCount": str(attempt)},
                "messageAttributes": {"correlation_id": {"stringValue": f"c{index}"}},
            }
            for index, body in enumerate(bodies)
        ]
    }


async def test_only_the_failed_messages_come_back() -> None:
    queue = RecordingQueue()
    seen: list[tuple[str, str]] = []

    async def handle(message: Message) -> None:
        seen.append((message.body, correlation_id.get()))
        if message.body == "bad":
            raise RuntimeError("no")

    result = await process(event("a", "bad", "c"), handle, cast(Queue, queue))
    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}]}
    assert seen == [("a", "c0"), ("bad", "c1"), ("c", "c2")]
    assert correlation_id.get() == ""


@pytest.mark.parametrize(
    ("error", "attempt", "delay_s"),
    [
        (RetryLaterError("busy", delay_s=77), 1, 77),
        (FederalUnavailableError("down"), 1, 60),
        (FederalUnavailableError("down"), 3, 900),
        (RuntimeError("a bug or a lost connection"), 2, 300),
        # Nothing to wait for: straight on to the dead-letter queue.
        (FederalFormatError("a column was renamed"), 1, 1),
        (ConfigError("no key"), 1, 1),
    ],
)
async def test_the_delay_depends_on_what_went_wrong(
    error: Exception, attempt: int, delay_s: int
) -> None:
    queue = RecordingQueue()

    async def handle(_message: Message) -> None:
        raise error

    await process(event("x", attempt=attempt), handle, cast(Queue, queue))
    assert queue.postponed == {"r0": delay_s}


async def test_expected_failures_are_warnings_and_others_are_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def handle(message: Message) -> None:
        raise FederalUnavailableError("down") if message.body == "known" else KeyError("bug")

    await process(event("known", "bug"), handle, cast(Queue, RecordingQueue()))
    assert [record.levelno for record in caplog.records] == [logging.WARNING, logging.ERROR]
    assert caplog.records[1].exc_info is not None


@pytest.mark.parametrize("body", ["{}", '{"usdot_numbers": []}', '{"usdot_numbers": ["x"]}', "no"])
def test_a_malformed_check_request_is_refused(body: str) -> None:
    with pytest.raises(ValueError, match="validation error"):
        CheckRequest.model_validate_json(body)


def test_an_unknown_job_is_refused() -> None:
    with pytest.raises(ValueError, match="validation error"):
        ScheduledJob.model_validate({"job": "drop_everything"})


REQUIRED = {
    "CC_TABLE_NAME": "t",
    "CC_BUCKET_NAME": "b",
    "CC_BUS_NAME": "e",
    "CC_CHECKS_QUEUE_URL": "https://q/1",
    "CC_ORDERS_QUEUE_URL": "https://q/2",
}


def test_settings_name_what_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ConfigError, match="CC_TABLE_NAME: Field required"):
        build_settings({})
    for name, value in REQUIRED.items():
        monkeypatch.setenv(name, value)
    settings = build_settings({"jwt_key": "secret"})
    assert settings.secret("jwt_key") == "secret"
    assert "secret" not in repr(settings)
    with pytest.raises(ConfigError, match="CC_SEALING_KEY is not set"):
        settings.secret("sealing_key")


@pytest.mark.parametrize(
    ("name", "value"), [("CC_ALLOW_PRIVATE_WEBHOOKS", "true"), ("CC_READER", "template")]
)
def test_local_shortcuts_are_refused_in_production(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    for key, setting in {**REQUIRED, "CC_STAGE": "prod", name: value}.items():
        monkeypatch.setenv(key, setting)
    with pytest.raises(ConfigError, match=name):
        build_settings({})


@pytest.mark.parametrize("value", ["http//127.0.0.1:8099", "data.example.gov", "https://", ""])
def test_an_address_with_a_typo_stops_the_start(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """And not the first request much later. A release with it then never gets any traffic."""
    for key, setting in {**REQUIRED, "CC_FEDERAL_BASE_URL": value}.items():
        monkeypatch.setenv(key, setting)
    with pytest.raises(ConfigError, match=r"CC_FEDERAL_BASE_URL.*expected http"):
        build_settings({})


def test_a_function_reads_only_the_secrets_it_names(monkeypatch: pytest.MonkeyPatch) -> None:
    assert secrets_to_read() is None
    monkeypatch.setenv("CC_SECRETS_PREFIX", "/carrier-compliance/prod")
    monkeypatch.setenv("CC_SECRETS", "database_url,jwt_key")
    assert secrets_to_read() == ("/carrier-compliance/prod", ["database_url", "jwt_key"])
    with pytest.raises(ConfigError, match="unknown secrets: password"):
        build_settings({"password": "x"})
