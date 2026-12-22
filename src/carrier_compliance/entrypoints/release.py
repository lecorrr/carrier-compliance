"""Asked by CodeDeploy before a new version of the API gets any traffic. With few requests, a
canary alone would see no error and let a broken version through."""

import json
import logging
import os
from typing import Any

from carrier_compliance import __version__
from carrier_compliance.aws.clients import AwsClients
from carrier_compliance.aws.telemetry import configure_logging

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

logger = logging.getLogger(__name__)


def handler(event: dict[str, str], _context: Any) -> None:
    configure_logging(component="release", version=__version__, stage=os.environ["CC_STAGE"])
    aws = AwsClients()
    is_ready = False
    try:
        answer = aws.functions.invoke(
            FunctionName=os.environ["CC_NEW_VERSION"], Payload=json.dumps(_READY)
        )
        response = json.loads(answer["Payload"].read())
        is_ready = response.get("statusCode") == 200
        logger.info("new version answered", extra={"ready": is_ready, "response": response})
    finally:
        # Without an answer from here CodeDeploy would wait for an hour.
        aws.deployments.put_lifecycle_event_hook_execution_status(
            deploymentId=event["DeploymentId"],
            lifecycleEventHookExecutionId=event["LifecycleEventHookExecutionId"],
            status="Succeeded" if is_ready else "Failed",
        )
