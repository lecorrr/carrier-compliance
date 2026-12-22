from collections.abc import Mapping, Sequence

from aws_cdk import Duration, RemovalPolicy, Stack
from aws_cdk import aws_iam as iam
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from constructs import Construct

from infra.stage import Stage


def python_function(
    scope: Construct,
    name: str,
    *,
    stage: Stage,
    handler: str,
    timeout_s: int,
    memory_mb: int,
    environment: Mapping[str, str],
    secrets: Sequence[str],
) -> lambda_.Function:
    """One role and one log group per function. Every function runs the same bundle, so what
    was tested together is deployed together."""
    function = lambda_.Function(
        scope,
        name.title().replace("-", ""),
        function_name=stage.resource_name(name),
        runtime=lambda_.Runtime.PYTHON_3_13,
        architecture=stage.architecture,
        code=lambda_.Code.from_asset(str(stage.code_path)),
        handler=f"carrier_compliance.entrypoints.{handler}",
        timeout=Duration.seconds(timeout_s),
        memory_size=memory_mb,
        tracing=lambda_.Tracing.ACTIVE,
        log_group=logs.LogGroup(
            scope,
            f"{name.title().replace('-', '')}Logs",
            log_group_name=f"/aws/lambda/{stage.resource_name(name)}",
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        ),
        environment={
            "CC_STAGE": stage.name,
            "CC_COMPONENT": name,
            "CC_SECRETS_PREFIX": stage.secrets_prefix,
            "CC_SECRETS": ",".join(secrets),
            **environment,
            **dict(stage.overrides),
        },
    )
    if not secrets:
        return function
    function.add_to_role_policy(
        iam.PolicyStatement(
            actions=["ssm:GetParameters"],
            resources=[
                Stack.of(scope).format_arn(
                    service="ssm",
                    resource="parameter",
                    resource_name=f"{stage.secrets_prefix.lstrip('/')}/{secret}",
                )
                for secret in secrets
            ],
        )
    )
    return function
