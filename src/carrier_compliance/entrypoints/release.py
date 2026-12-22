"""Asked by CloudFormation about a new version of the API before that version gets any traffic.
If it is not ready, CloudFormation undoes the release, and the old version has never stopped
answering."""

import json
import logging
import os
import time
from typing import TYPE_CHECKING, Any, Protocol

import httpx
from botocore.exceptions import BotoCoreError, ClientError

from carrier_compliance import __version__
from carrier_compliance.aws.clients import AwsClients
from carrier_compliance.aws.telemetry import configure_logging

if TYPE_CHECKING:
    from types_boto3_lambda import LambdaClient

# What the gateway sends for GET /health/ready, which tries the database and the table.
_READY = {
    "version": "2.0",
    "routeKey": "$default",
    "rawPath": "/health/ready",
    "rawQueryString": "",
    "headers": {"host": "release-check"},
    "requestContext": {
        "http": {
            "method": "GET",
            "path": "/health/ready",
            "protocol": "HTTP/1.1",
            "sourceIp": "127.0.0.1",
        },
        "stage": "$default",
    },
    "isBase64Encoded": False,
}

_PAUSE_S = 3
# A pause, a call as long as the API may take, and the answer to CloudFormation.
_ONE_MORE_TRY_MS = 25_000
# CloudFormation refuses an answer of more than 4096 bytes.
_REASON_LENGTH = 1000

logger = logging.getLogger(__name__)


class LambdaContext(Protocol):
    def get_remaining_time_in_millis(self) -> int: ...


def handler(event: dict[str, Any], context: LambdaContext) -> None:
    configure_logging(component="release", version=__version__, stage=os.environ["CC_STAGE"])
    problem: str | None = "the check itself failed; its log group has the reason"
    try:
        # A question about a version is deleted when the version goes, also when a release is
        # undone. There is nothing to ask then, and nothing that may stand in the way.
        is_going = event["RequestType"] == "Delete"
        problem = None if is_going else _wait_until_ready(event, context)
    finally:
        # Without an answer CloudFormation would wait until its limit.
        _answer(event, problem)


def _wait_until_ready(event: dict[str, Any], context: LambdaContext) -> str | None:
    """What is wrong with the version, or None. It gets some time, because rights that were
    given a moment ago do not work everywhere at once, and a database may have to wake up."""
    functions = AwsClients().functions
    version = event["ResourceProperties"]["Version"]
    while problem := _ask(functions, version):
        logger.warning("new version is not ready", extra={"reason": problem})
        if context.get_remaining_time_in_millis() < _ONE_MORE_TRY_MS:
            return f"the new version is not ready: {problem}"
        _pause()
    logger.info("new version is ready")
    return None


def _ask(functions: "LambdaClient", version: str) -> str | None:
    try:
        answer = functions.invoke(FunctionName=version, Payload=json.dumps(_READY))
        response = json.loads(answer["Payload"].read())
    except (BotoCoreError, ClientError) as error:
        return f"{type(error).__name__}: {error}"
    if response.get("statusCode") == 200:
        return None
    if "errorMessage" in response:
        return f"it stopped with {response.get('errorType')}: {response['errorMessage']}"
    return f"it answered {response.get('statusCode')}: {response.get('body')}"


def _pause() -> None:
    time.sleep(_PAUSE_S)


def _answer(event: dict[str, Any], problem: str | None) -> None:
    """Goes to the address that came with the question, in the form CloudFormation expects."""
    answer = {
        "Status": "FAILED" if problem else "SUCCESS",
        "Reason": (problem or "ready")[:_REASON_LENGTH],
        "PhysicalResourceId": event.get("PhysicalResourceId", event["LogicalResourceId"]),
        "StackId": event["StackId"],
        "RequestId": event["RequestId"],
        "LogicalResourceId": event["LogicalResourceId"],
    }
    # The address is signed for a request without a content type, so none is sent.
    httpx.put(event["ResponseURL"], content=json.dumps(answer), timeout=10).raise_for_status()
