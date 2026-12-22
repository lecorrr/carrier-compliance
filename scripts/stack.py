"""Finds a deployed stack's parts by their outputs. Works on the emulator and on AWS, wherever
the AWS environment variables point."""

import json
from functools import cached_property
from typing import Any

import boto3
from botocore.config import Config


class Failed(Exception):
    """Something did not turn out as expected."""


def expect(met: bool, otherwise: object) -> None:
    if not met:
        raise Failed(str(otherwise))


class Stack:
    def __init__(self, stage: str) -> None:
        self.stage = stage

    @cached_property
    def outputs(self) -> dict[str, str]:
        found: dict[str, str] = {}
        cloudformation = boto3.client("cloudformation")
        for name in ("data", "ops", "service"):
            answer = cloudformation.describe_stacks(
                StackName=f"carrier-compliance-{self.stage}-{name}"
            )
            for output in answer["Stacks"][0].get("Outputs", []):
                found[output["OutputKey"]] = output["OutputValue"]
        return found

    @property
    def api_url(self) -> str:
        return self.outputs["ApiUrl"]

    def operate(self, request: dict[str, Any]) -> dict[str, Any]:
        """Calls the operations function and returns its answer, or raises with its error."""
        # As long as the function may run, and only once: by default boto3 gives up after a
        # minute and calls again, while the first migration is still running.
        patient = Config(read_timeout=310, retries={"total_max_attempts": 1})
        answer = boto3.client("lambda", config=patient).invoke(
            FunctionName=f"carrier-compliance-{self.stage}-ops", Payload=json.dumps(request)
        )
        payload: dict[str, Any] = json.loads(answer["Payload"].read())
        if "FunctionError" in answer:
            raise SystemExit(f"{payload.get('errorType')}: {payload.get('errorMessage')}")
        return payload
