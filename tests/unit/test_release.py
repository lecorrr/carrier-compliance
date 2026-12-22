"""The check before a new version of the API gets traffic."""

import asyncio
import io
import json
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from mangum import Mangum

from carrier_compliance.entrypoints import release

EVENT = {"DeploymentId": "d-1", "LifecycleEventHookExecutionId": "hook-1"}


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Mock:
    clients = Mock()
    monkeypatch.setattr(release, "AwsClients", lambda: clients)
    monkeypatch.setenv("CC_STAGE", "local")
    monkeypatch.setenv("CC_NEW_VERSION", "arn:aws:lambda:x:1:function:api:7")
    return clients


def verdict(aws: Mock) -> str:
    aws.deployments.put_lifecycle_event_hook_execution_status.assert_called_once()
    told = aws.deployments.put_lifecycle_event_hook_execution_status.call_args.kwargs
    assert told["deploymentId"] == "d-1"
    assert told["lifecycleEventHookExecutionId"] == "hook-1"
    status: str = told["status"]
    return status


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ({"statusCode": 200}, "Succeeded"),
        ({"statusCode": 503}, "Failed"),
        ({"errorType": "ConfigError", "errorMessage": "missing parameters"}, "Failed"),
    ],
)
def test_only_a_ready_version_may_go_on(aws: Mock, answer: dict[str, Any], expected: str) -> None:
    aws.functions.invoke.return_value = {"Payload": io.BytesIO(json.dumps(answer).encode())}
    release.handler(EVENT, None)
    assert verdict(aws) == expected
    assert aws.functions.invoke.call_args.kwargs["FunctionName"].endswith(":api:7")


def test_no_answer_at_all_stops_the_release(aws: Mock) -> None:
    aws.functions.invoke.side_effect = TimeoutError("no answer")
    with pytest.raises(TimeoutError):
        release.handler(EVENT, None)
    assert verdict(aws) == "Failed"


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
