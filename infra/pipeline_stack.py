import re
from typing import Any

from aws_cdk import ArnFormat, CfnOutput, Duration, Stack
from aws_cdk import aws_iam as iam
from constructs import Construct

from infra.stage import Stage

_GITHUB = "token.actions.githubusercontent.com"
_ENVIRONMENT = "aws"
_IDENTITY = re.compile(r"[\w.-]+@\d+/[\w.-]+@\d+")


class PipelineStack(Stack):
    """Lets one repository's deploy job, and nothing else on GitHub, act in this account for
    an hour at a time. Deployed once by hand; there is no key to store or to leak.

    The repository is given as owner@id/name@id. GitHub puts the numbers into the tokens of
    every repository made after 15 July 2026, so whoever takes over a freed name gets nothing.
    """

    def __init__(
        self,
        scope: Construct,
        name: str,
        *,
        stage: Stage,
        repository: str,
        **options: Any,
    ) -> None:
        super().__init__(scope, name, env=stage.environment, **options)
        if not _IDENTITY.fullmatch(repository):
            raise SystemExit(f"github_repository is {repository!r}, expected owner@id/name@id")
        provider = iam.OidcProviderNative(
            self, "GitHub", url=f"https://{_GITHUB}", client_ids=["sts.amazonaws.com"]
        )
        role = iam.Role(
            self,
            "Deploy",
            role_name=stage.resource_name("deploy"),
            max_session_duration=Duration.hours(1),
            assumed_by=iam.FederatedPrincipal(
                provider.oidc_provider_arn,
                conditions={
                    "StringEquals": {
                        f"{_GITHUB}:aud": "sts.amazonaws.com",
                        # Only a job that runs in the protected environment gets this subject.
                        f"{_GITHUB}:sub": f"repo:{repository}:environment:{_ENVIRONMENT}",
                    }
                },
                assume_role_action="sts:AssumeRoleWithWebIdentity",
            ),
        )
        # The roles that cdk bootstrap made do the actual work.
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["sts:AssumeRole"],
                resources=[
                    self.format_arn(
                        service="iam", region="", resource="role", resource_name="cdk-*"
                    )
                ],
                conditions={
                    "StringEquals": {
                        "iam:ResourceTag/aws-cdk:bootstrap-role": [
                            "deploy",
                            "file-publishing",
                            "lookup",
                        ]
                    }
                },
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["lambda:InvokeFunction"],
                # Named and not referenced, so this stack can be deployed before all others.
                resources=[
                    self.format_arn(
                        service="lambda",
                        resource="function",
                        resource_name=stage.resource_name("ops"),
                        arn_format=ArnFormat.COLON_RESOURCE_NAME,
                    )
                ],
            )
        )
        role.add_to_policy(
            iam.PolicyStatement(
                actions=["cloudformation:DescribeStacks"],
                resources=[
                    self.format_arn(
                        service="cloudformation",
                        resource="stack",
                        resource_name=f"carrier-compliance-{stage.name}-*/*",
                    )
                ],
            )
        )
        CfnOutput(self, "DeployRoleArn", value=role.role_arn)
