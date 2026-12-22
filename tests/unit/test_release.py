"""The check before a new version of the API gets traffic."""

import asyncio
import io
import json
from typing import Any
from unittest.mock import Mock

import httpx
import pytest
import respx
from botocore.exceptions import ClientError
from fastapi import FastAPI
from mangum import Mangum

from carrier_compliance.entrypoints import release

VERSION = "arn:aws:lambda:eu-central-1:111122223333:function:api:7"
ADDRESS = "https://cloudformation.example/answer?signature=abc"
DENIED = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "Invoke")


def question(kind: str = "Create", **more: str) -> dict[str, Any]:
    """What CloudFormation sends."""
    return {
        "RequestType": kind,
        "ResponseURL": ADDRESS,
        "StackId": "stack-1",
        "RequestId": "request-1",
        "LogicalResourceId": "PassedApi7",
        "ResourceProperties": {"ServiceToken": "arn:release", "Version": VERSION},
        **more,
    }


class Context:
    """The function's time, of which every look at the clock uses up some."""

    def __init__(self, *, seconds: int, per_look: int = 5) -> None:
        self._left_ms = seconds * 1000
        self._per_look_ms = per_look * 1000

    def get_remaining_time_in_millis(self) -> int:
        self._left_ms -= self._per_look_ms
        return self._left_ms


@pytest.fixture
def invoke(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Calls the new version, and nobody waits between the tries."""
    clients = Mock()
    monkeypatch.setattr(release, "AwsClients", lambda: clients)
    monkeypatch.setattr(release, "_pause", lambda: None)
    monkeypatch.setenv("CC_STAGE", "local")
    invoke: Mock = clients.functions.invoke
    return invoke


@pytest.fixture
def verdict(respx_mock: respx.MockRouter) -> respx.Route:
    return respx_mock.put(ADDRESS).mock(return_value=httpx.Response(200))


def answers(*responses: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"Payload": io.BytesIO(json.dumps(response).encode())} for response in responses]


def told(verdict: respx.Route) -> dict[str, Any]:
    (call,) = verdict.calls
    # The address is signed for a request without a content type.
    assert "content-type" not in call.request.headers
    body: dict[str, Any] = json.loads(call.request.content)
    assert (body["StackId"], body["RequestId"]) == ("stack-1", "request-1")
    assert body["LogicalResourceId"] == "PassedApi7"
    return body


def test_a_ready_version_may_go_on(invoke: Mock, verdict: respx.Route) -> None:
    invoke.side_effect = answers({"statusCode": 200})
    release.handler(question(), Context(seconds=60))
    assert told(verdict)["Status"] == "SUCCESS"
    assert invoke.call_args.kwargs["FunctionName"] == VERSION


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (
            {"statusCode": 503, "body": '{"database": "failing"}'},
            'answered 503: {"database": "failing"}',
        ),
        (
            {"errorType": "ConfigError", "errorMessage": "CC_X is not set", "stackTrace": ["file"]},
            "stopped with ConfigError: CC_X is not set",
        ),
    ],
)
def test_a_version_that_stays_broken_is_refused(
    invoke: Mock, verdict: respx.Route, answer: dict[str, Any], reason: str
) -> None:
    invoke.side_effect = lambda **_: answers(answer)[0]
    release.handler(question(), Context(seconds=60))
    assert told(verdict)["Status"] == "FAILED"
    assert told(verdict)["Reason"] == f"the new version is not ready: it {reason}"
    assert invoke.call_count > 1


def test_a_version_gets_some_time_to_become_ready(invoke: Mock, verdict: respx.Route) -> None:
    """Rights given a moment ago do not work everywhere at once, and a database may be asleep."""
    invoke.side_effect = [DENIED, *answers({"statusCode": 503}, {"statusCode": 200})]
    release.handler(question(), Context(seconds=60))
    assert told(verdict)["Status"] == "SUCCESS"


def test_the_answer_is_given_before_the_time_is_up(invoke: Mock, verdict: respx.Route) -> None:
    invoke.side_effect = DENIED
    context = Context(seconds=60)
    release.handler(question(), context)
    assert "AccessDenied" in told(verdict)["Reason"]
    assert context.get_remaining_time_in_millis() > 0


def test_a_long_reason_is_cut_to_what_cloudformation_takes(
    invoke: Mock, verdict: respx.Route
) -> None:
    invoke.side_effect = lambda **_: answers({"statusCode": 500, "body": "x" * 10_000})[0]
    release.handler(question(), Context(seconds=60))
    (call,) = verdict.calls
    assert len(call.request.content) < 4096
    assert told(verdict)["Status"] == "FAILED"


def test_undoing_a_release_asks_nobody(invoke: Mock, verdict: respx.Route) -> None:
    """Then the database may be closed or the version gone, and going back has to work."""
    release.handler(question("Delete", PhysicalResourceId="known"), Context(seconds=60))
    invoke.assert_not_called()
    assert told(verdict)["Status"] == "SUCCESS"
    assert told(verdict)["PhysicalResourceId"] == "known"


def test_a_bug_in_the_check_stops_the_release(invoke: Mock, verdict: respx.Route) -> None:
    """Without an answer CloudFormation would wait until its limit, and tell nobody why."""
    invoke.side_effect = KeyError("bug")
    with pytest.raises(KeyError):
        release.handler(question(), Context(seconds=60))
    assert told(verdict)["Status"] == "FAILED"


def test_the_question_looks_like_a_request_from_the_gateway() -> None:
    app = FastAPI()

    @app.get("/health/ready")
    def ready() -> str:
        return "yes"

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        answer = Mangum(app, lifespan="off")(json.loads(json.dumps(release._READY)), Mock())
    finally:
        asyncio.set_event_loop(None)
        loop.close()
    assert (answer["statusCode"], answer["body"]) == (200, '"yes"')
