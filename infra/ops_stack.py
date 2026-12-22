from typing import Any

from aws_cdk import CfnOutput, Stack
from constructs import Construct

from infra.functions import python_function
from infra.stage import Stage


class OpsStack(Stack):
    """Deployed and run before the service, so the schema is ready when the new code starts.
    The only function that can read the schema owner's password."""

    def __init__(self, scope: Construct, name: str, *, stage: Stage, **options: Any) -> None:
        super().__init__(scope, name, env=stage.environment, **options)
        self.function = python_function(
            self,
            "ops",
            stage=stage,
            handler="ops.handler",
            timeout_s=300,
            memory_mb=512,
            environment={},
            secrets=["owner_database_url"],
        )
        CfnOutput(self, "FunctionName", value=self.function.function_name)
