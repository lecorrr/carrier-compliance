"""Findings of cdk-nag's AWS Solutions rules that are accepted here, each with its reason."""

from aws_cdk import Acknowledgment, Stack, Validations

_ACCEPTED = {
    "AwsSolutions-APIG4": "The application checks every request itself, and a test walks all "
    "routes to prove it. An authorizer at the gateway would be a second set of rules.",
    "AwsSolutions-IAM4": "Two managed policies: one lets a function write logs, the other lets "
    "CodeDeploy move an alias between versions.",
    "AwsSolutions-IAM5": "The wildcards are object keys below certificates/, function versions, "
    "traces, which cannot be named in advance, and the roles of cdk bootstrap, held to their tag.",
    "AwsSolutions-L1": "Python 3.13 is what the tests run on. Lambda supports it until 2029.",
    "AwsSolutions-S1": "Access logs would need a second bucket. Files are only read by one "
    "function, whose own log names each one.",
    "AwsSolutions-SQS3": "The queues without a dead-letter queue are the dead-letter queues.",
}


def accept_findings(stack: Stack) -> None:
    Validations.of(stack).acknowledge(
        *(Acknowledgment(id=rule, reason=reason) for rule, reason in _ACCEPTED.items())
    )
