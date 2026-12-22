import asyncio
from collections.abc import Callable
from functools import cached_property, partial
from typing import TYPE_CHECKING

import boto3
from botocore.config import Config

if TYPE_CHECKING:
    from types_boto3_codedeploy import CodeDeployClient
    from types_boto3_dynamodb import DynamoDBClient
    from types_boto3_events import EventBridgeClient
    from types_boto3_lambda import LambdaClient
    from types_boto3_s3 import S3Client
    from types_boto3_sqs import SQSClient
    from types_boto3_ssm import SSMClient

_CONFIG = Config(
    connect_timeout=3,
    read_timeout=10,
    retries={"mode": "standard", "max_attempts": 3},
    signature_version="v4",
)


async def call[**P, T](function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """boto3 blocks, so its calls run in a thread and never on the event loop."""
    return await asyncio.to_thread(partial(function, *args, **kwargs))


class AwsClients:
    """Created on first use, so a function pays only for the services it calls. The endpoint
    comes from AWS_ENDPOINT_URL when that is set, which is how the emulator is reached."""

    @cached_property
    def dynamodb(self) -> "DynamoDBClient":
        return boto3.client("dynamodb", config=_CONFIG)

    @cached_property
    def sqs(self) -> "SQSClient":
        return boto3.client("sqs", config=_CONFIG)

    @cached_property
    def events(self) -> "EventBridgeClient":
        return boto3.client("events", config=_CONFIG)

    @cached_property
    def s3(self) -> "S3Client":
        return boto3.client("s3", config=_CONFIG.merge(Config(signature_version="s3v4")))

    @cached_property
    def ssm(self) -> "SSMClient":
        return boto3.client("ssm", config=_CONFIG)

    @cached_property
    def functions(self) -> "LambdaClient":
        # Waits for the other function's whole run, a cold start included.
        return boto3.client("lambda", config=_CONFIG.merge(Config(read_timeout=20)))

    @cached_property
    def deployments(self) -> "CodeDeployClient":
        return boto3.client("codedeploy", config=_CONFIG)
