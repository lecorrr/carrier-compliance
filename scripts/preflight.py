"""Asks AWS whether this account can run the stacks, before anything is created. Changes nothing.

    python -m scripts.preflight

AWS publishes which services its Free plan includes, but the account itself has the last word:
CodeDeploy is on that list and refused all the same. So every service gets a harmless question.
"""

from collections.abc import Callable
from dataclasses import dataclass

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from scripts.put_secrets import MAKERS, Secrets

# By the name a service has in CloudFormation. An account that may not use a service is refused
# whatever it asks. ECR is for cdk bootstrap.
QUESTIONS: dict[str, Callable[[], object]] = {
    "ApiGatewayV2": lambda: boto3.client("apigatewayv2").get_apis(MaxResults="1"),
    "CloudFormation": lambda: boto3.client("cloudformation").list_stacks(),
    "CloudWatch": lambda: boto3.client("cloudwatch").describe_alarms(MaxRecords=1),
    "DynamoDB": lambda: boto3.client("dynamodb").list_tables(Limit=1),
    "ECR": lambda: boto3.client("ecr").describe_repositories(maxResults=1),
    "Events": lambda: boto3.client("events").list_event_buses(Limit=1),
    "IAM": lambda: boto3.client("iam").list_roles(MaxItems=1),
    "Lambda": lambda: boto3.client("lambda").list_functions(MaxItems=1),
    "Logs": lambda: boto3.client("logs").describe_log_groups(limit=1),
    "S3": lambda: boto3.client("s3").list_buckets(),
    "SNS": lambda: boto3.client("sns").list_topics(),
    "SQS": lambda: boto3.client("sqs").list_queues(MaxResults=1),
    "SSM": lambda: boto3.client("ssm").describe_parameters(MaxResults=1),
    "Scheduler": lambda: boto3.client("scheduler").list_schedules(MaxResults=1),
}
# Two for each of the four queues, and two for the API and the scheduled jobs.
FUNCTIONS_AT_A_TIME = 10


@dataclass(frozen=True)
class Found:
    text: str
    is_in_the_way: bool = False


def account(region: str) -> str:
    try:
        caller = boto3.client("sts").get_caller_identity()
    except (BotoCoreError, ClientError) as error:
        raise SystemExit(f"not signed in to AWS ({_reason(error)}); try: aws login") from None
    who = caller["Arn"].rsplit(":", 1)[1]
    advice = "; work as a user of your own instead" if who == "root" else ""
    return f"{caller['Account']} in {region}, signed in as {who}{advice}"


def plan() -> Found:
    state = boto3.client("freetier", region_name="us-east-1").get_account_plan_state()
    if state["accountPlanType"] != "FREE":
        return Found(state["accountPlanType"])
    left = state["accountPlanRemainingCredits"]
    end = state["accountPlanExpirationDate"]
    return Found(f"FREE, {left['amount']:.2f} {left['unit']} of credits left, until {end:%Y-%m-%d}")


def functions() -> Found:
    limit = boto3.client("lambda").get_account_settings()["AccountLimit"]["ConcurrentExecutions"]
    return Found(
        f"{limit} at a time, the stacks need {FUNCTIONS_AT_A_TIME}",
        is_in_the_way=limit < FUNCTIONS_AT_A_TIME,
    )


def services() -> Found:
    refused = []
    for service, ask in QUESTIONS.items():
        try:
            ask()
        except (BotoCoreError, ClientError) as error:
            refused.append(f"{service} ({_reason(error)})")
    if refused:
        return Found(f"refused: {', '.join(refused)}", is_in_the_way=True)
    return Found(f"all {len(QUESTIONS)} answer")


def bootstrap() -> Found:
    try:
        version = boto3.client("ssm").get_parameter(Name="/cdk-bootstrap/hnb659fds/version")
    except ClientError as error:
        if error.response["Error"]["Code"] != "ParameterNotFound":
            raise
        return Found("to do: npx cdk bootstrap -c stage=prod")
    return Found(f"done, version {version['Parameter']['Value']}")


def secrets() -> Found:
    stored = Secrets().names()
    missing = [name for name in MAKERS if name not in stored]
    return Found(f"to do: make secrets (missing: {', '.join(missing)})" if missing else "done")


def main() -> None:
    region = boto3.session.Session().region_name
    if not region:
        raise SystemExit("no region is set; for Frankfurt: aws configure set region eu-central-1")
    print(f"{'account':<10} {account(region)}")
    is_blocked = False
    for look in (plan, functions, services, bootstrap, secrets):
        try:
            found = look()
        except (BotoCoreError, ClientError) as error:
            found = Found(f"unknown ({_reason(error)})")
        print(f"{look.__name__:<10} {found.text}")
        is_blocked |= found.is_in_the_way
    if is_blocked:
        raise SystemExit("this account cannot run the stacks as they are")


def _reason(error: BotoCoreError | ClientError) -> str:
    if isinstance(error, ClientError):
        return f"{error.response['Error']['Code']}: {error.response['Error']['Message']}"
    return str(error)


if __name__ == "__main__":
    main()
