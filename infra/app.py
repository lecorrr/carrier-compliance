"""The CDK application.

cdk deploy --all -c stage=local
cdk deploy --all -c stage=prod -c alarm_email=you@example.com

The stack that lets GitHub deploy is only there when the repository is named:
cdk deploy carrier-compliance-prod-pipeline -c stage=prod -c github_repository=owner@id/name@id
"""

import os
from pathlib import Path

import aws_cdk as cdk
import cdk_nag

from infra.accepted import accept_findings
from infra.data_stack import DataStack
from infra.ops_stack import OpsStack
from infra.pipeline_stack import PipelineStack
from infra.service_stack import ServiceStack
from infra.stage import ROOT, Stage, local, production


def build(app: cdk.App, stage: Stage) -> None:
    name = f"carrier-compliance-{stage.name}"
    data = DataStack(app, f"{name}-data", stage=stage)
    ops = OpsStack(app, f"{name}-ops", stage=stage)
    service = ServiceStack(
        app, f"{name}-service", stage=stage, table=data.table, bucket=data.bucket
    )
    stacks: list[cdk.Stack] = [data, ops, service]
    if repository := app.node.try_get_context("github_repository"):
        stacks.append(PipelineStack(app, f"{name}-pipeline", stage=stage, repository=repository))
    for stack in stacks:
        cdk.Tags.of(stack).add("project", "carrier-compliance")
        cdk.Tags.of(stack).add("stage", stage.name)
        accept_findings(stack)
    cdk.Validations.of(app).add_plugins(cdk_nag.AwsSolutionsChecks(app))


def stage_from_context(app: cdk.App) -> Stage:
    name = app.node.try_get_context("stage")
    if name == "local":
        return local(
            federal_base_url=app.node.try_get_context("federal_base_url")
            or "http://127.0.0.1:8099",
            code_path=ROOT / "build/lambda-x86_64",
        )
    if name == "prod":
        return production(
            os.environ["CDK_DEFAULT_ACCOUNT"],
            os.environ["CDK_DEFAULT_REGION"],
            alarm_email=app.node.try_get_context("alarm_email"),
            code_path=ROOT / "build/lambda-arm64",
        )
    raise SystemExit("choose a stage: -c stage=local or -c stage=prod")


def main() -> None:
    app = cdk.App()
    stage = stage_from_context(app)
    if not Path(stage.code_path).is_dir():
        raise SystemExit(f"{stage.code_path} is missing; run make bundle first")
    build(app, stage)
    app.synth()


if __name__ == "__main__":
    main()
