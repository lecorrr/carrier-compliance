"""What the CloudFormation templates promise. Needs Node, as the CDK does."""

import importlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import aws_cdk as cdk
import pytest
from aws_cdk import aws_s3 as s3
from aws_cdk.assertions import Match, Template

from carrier_compliance.config import build_settings
from carrier_compliance.services.certificates import READING_LEASE
from infra.app import build
from infra.stage import ROOT, Stage, local, production
from scripts.preflight import QUESTIONS

REPOSITORY = "lecorrr@1/carrier-compliance@2"
SECRETS = {
    "carrier-compliance-prod-api": {"database_url", "jwt_key", "sealing_key"},
    "carrier-compliance-prod-routine": {"database_url"},
    "carrier-compliance-prod-check": {"database_url"},
    "carrier-compliance-prod-certificate": {"database_url", "openai_api_key"},
    "carrier-compliance-prod-announce": {"database_url", "sealing_key"},
    "carrier-compliance-prod-deliver": {"database_url", "sealing_key"},
    "carrier-compliance-prod-ops": {"owner_database_url"},
    "carrier-compliance-prod-release": set(),
}

type Resources = Mapping[str, Mapping[str, Any]]


@pytest.fixture(scope="session")
def code_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    path = tmp_path_factory.mktemp("bundle")
    (path / "handler.py").write_text("")
    return path


def synthesize(stage: Stage, outdir: Path) -> dict[str, Template]:
    app = cdk.App(outdir=str(outdir), context={"github_repository": REPOSITORY})
    build(app, stage)
    app.synth()
    return {
        stack.stack_name.rsplit("-", 1)[1]: Template.from_stack(stack)
        for stack in app.node.children
        if isinstance(stack, cdk.Stack)
    }


@pytest.fixture(scope="session")
def templates(code_path: Path, tmp_path_factory: pytest.TempPathFactory) -> dict[str, Template]:
    """The production stage. Building it also runs cdk-nag, and a finding would raise."""
    stage = production("111122223333", "eu-central-1", alarm_email=None, code_path=code_path)
    return synthesize(stage, tmp_path_factory.mktemp("cdk"))


def resources(template: Template, kind: str) -> Resources:
    return template.find_resources(kind)


@pytest.fixture(scope="session")
def functions(templates: dict[str, Template]) -> Resources:
    return {
        item["Properties"]["FunctionName"]: item["Properties"]
        for name in ("ops", "service")
        for item in resources(templates[name], "AWS::Lambda::Function").values()
    }


def test_every_function_runs_a_handler_that_exists(functions: Resources) -> None:
    assert set(functions) == set(SECRETS)
    for name, function in functions.items():
        module, handler = function["Handler"].rsplit(".", 1)
        assert callable(getattr(importlib.import_module(module), handler)), name


def test_every_function_can_start_with_what_it_is_given(
    functions: Resources, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A setting that is missing or misspelt here would only show when the function starts."""
    for name, function in functions.items():
        if name.endswith(("-ops", "-release")):  # they read the little they need by themselves
            continue
        with monkeypatch.context() as patch:
            for key, value in function["Environment"]["Variables"].items():
                patch.setenv(key, value if isinstance(value, str) else "https://example.com/queue")
            settings = build_settings(dict.fromkeys(SECRETS[name], "value"))
        assert settings.stage == "prod"
        assert (settings.own_queue_url == "") == name.endswith(("-api", "-routine")), name


def test_a_function_reads_its_own_secrets_and_no_others(
    templates: dict[str, Template], functions: Resources
) -> None:
    allowed: dict[str, set[str]] = {name: set() for name in SECRETS}
    for stack in ("ops", "service"):
        roles = {
            item["Properties"]["Role"]["Fn::GetAtt"][0]: item["Properties"]["FunctionName"]
            for item in resources(templates[stack], "AWS::Lambda::Function").values()
        }
        for policy in resources(templates[stack], "AWS::IAM::Policy").values():
            names = set(re.findall(r"parameter/carrier-compliance/prod/(\w+)", json.dumps(policy)))
            for role in policy["Properties"]["Roles"]:
                if role["Ref"] in roles:
                    allowed[roles[role["Ref"]]].update(names)
    assert allowed == SECRETS
    for name, function in functions.items():
        told = function["Environment"]["Variables"]["CC_SECRETS"]
        assert {secret for secret in told.split(",") if secret} == SECRETS[name]


def test_every_function_that_requests_a_check_may_do_so(templates: dict[str, Template]) -> None:
    """The emulator checks no permissions, so a missing one would only show on AWS."""
    template = templates["service"]
    allowed = {
        role["Ref"]
        for policy in resources(template, "AWS::IAM::Policy").values()
        for statement in policy["Properties"]["PolicyDocument"]["Statement"]
        if "sqs:SendMessage" in statement["Action"] and "ChecksQueue" in json.dumps(statement)
        for role in policy["Properties"]["Roles"]
    }
    functions = {
        item["Properties"]["FunctionName"]
        for item in resources(template, "AWS::Lambda::Function").values()
        if item["Properties"]["Role"]["Fn::GetAtt"][0] in allowed
    }
    prefix = "carrier-compliance-prod"
    assert functions == {f"{prefix}-api", f"{prefix}-routine", f"{prefix}-check"}


def test_a_message_that_cannot_be_handled_is_kept(templates: dict[str, Template]) -> None:
    queues = resources(templates["service"], "AWS::SQS::Queue")
    working = {
        key: queue["Properties"]
        for key, queue in queues.items()
        if not queue["Properties"]["QueueName"].endswith("-dead-letters")
    }
    assert len(working) == 4
    for queue in working.values():
        target = queue["RedrivePolicy"]["deadLetterTargetArn"]["Fn::GetAtt"][0]
        kept = queues[target]["Properties"]
        assert kept["QueueName"] == queue["QueueName"] + "-dead-letters"
        assert kept["MessageRetentionPeriod"] > queue["MessageRetentionPeriod"]


def test_a_message_stays_hidden_far_longer_than_its_function_may_run(
    templates: dict[str, Template],
) -> None:
    template = templates["service"]
    queues = resources(template, "AWS::SQS::Queue")
    functions = resources(template, "AWS::Lambda::Function")
    mappings = resources(template, "AWS::Lambda::EventSourceMapping")
    assert len(mappings) == 4
    for mapping in mappings.values():
        properties = mapping["Properties"]
        queue = queues[properties["EventSourceArn"]["Fn::GetAtt"][0]]["Properties"]
        function = functions[properties["FunctionName"]["Ref"]]["Properties"]
        assert queue["VisibilityTimeout"] >= 6 * function["Timeout"]
        assert properties["FunctionResponseTypes"] == ["ReportBatchItemFailures"]


def test_a_reading_cannot_outlive_its_lease(functions: Resources) -> None:
    timeout = functions["carrier-compliance-prod-certificate"]["Timeout"]
    assert timeout < READING_LEASE.total_seconds()


def test_every_alarm_leads_to_a_page_of_the_runbook(templates: dict[str, Template]) -> None:
    headings = re.findall(r"^## (.+)$", (ROOT / "docs/runbook.md").read_text(), re.MULTILINE)
    pages = {heading.lower().replace(" ", "-") for heading in headings}
    alarms = resources(templates["service"], "AWS::CloudWatch::Alarm")
    assert len(alarms) == 10  # what CloudWatch includes for free
    for alarm in alarms.values():
        page = alarm["Properties"]["AlarmDescription"].rsplit("#", 1)[1]
        assert page in pages
        assert alarm["Properties"]["AlarmActions"]


def test_preflight_asks_about_every_service_the_stacks_use(
    templates: dict[str, Template],
) -> None:
    kinds = {
        tuple(resource["Type"].split("::"))
        for template in templates.values()
        for resource in template.to_json()["Resources"].values()
    }
    services = {kind[1] for kind in kinds if kind[0] == "AWS" and kind[1] != "CDK"}
    assert "Lambda" in services
    assert services <= set(QUESTIONS)


def test_a_new_version_is_asked_before_it_gets_traffic(templates: dict[str, Template]) -> None:
    template = templates["service"]
    (alias,) = resources(template, "AWS::Lambda::Alias").values()
    ((name, question),) = resources(template, "Custom::VersionCheck").items()
    version = alias["Properties"]["FunctionVersion"]["Fn::GetAtt"][0]
    assert question["Properties"]["Version"] == {"Ref": version}
    assert name in alias["DependsOn"]
    # Its name says which version it asks about. A release then adds a question, and undoing the
    # release deletes it. With one name for all, going back would ask the old version again, and
    # a closed database would leave the stack stuck halfway.
    assert version in name


def test_the_answer_comes_before_cloudformation_stops_waiting(
    templates: dict[str, Template], functions: Resources
) -> None:
    (question,) = resources(templates["service"], "Custom::VersionCheck").values()
    asked = functions["carrier-compliance-prod-release"]
    assert int(question["Properties"]["ServiceTimeout"]) > asked["Timeout"]
    # One try takes as long as the API may run.
    assert asked["Timeout"] > 2 * functions["carrier-compliance-prod-api"]["Timeout"]


def test_data_survives_its_stack(templates: dict[str, Template]) -> None:
    for kind in ("AWS::DynamoDB::GlobalTable", "AWS::S3::Bucket"):
        (resource,) = resources(templates["data"], kind).values()
        assert resource["DeletionPolicy"] == "RetainExceptOnCreate", kind
        assert resource["UpdateReplacePolicy"] == "Retain", kind


def test_a_first_release_that_fails_leaves_nothing_behind(templates: dict[str, Template]) -> None:
    """What stays keeps its name, and the next attempt would stop at 'already exists'."""
    left_behind = [
        name
        for template in templates.values()
        for name, resource in template.to_json()["Resources"].items()
        if resource.get("DeletionPolicy") == "Retain"
    ]
    assert left_behind == []


def test_only_the_deploy_job_of_this_repository_is_trusted(
    templates: dict[str, Template],
) -> None:
    templates["pipeline"].has_resource_properties(
        "AWS::IAM::Role",
        {
            "AssumeRolePolicyDocument": {
                "Statement": [
                    Match.object_like(
                        {
                            "Action": "sts:AssumeRoleWithWebIdentity",
                            "Condition": {
                                "StringEquals": {
                                    "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                                    "token.actions.githubusercontent.com:sub": (
                                        f"repo:{REPOSITORY}:environment:aws"
                                    ),
                                }
                            },
                        }
                    )
                ]
            }
        },
    )


def test_a_repository_without_its_numbers_is_refused(code_path: Path, tmp_path: Path) -> None:
    stage = production("111122223333", "eu-central-1", alarm_email=None, code_path=code_path)
    app = cdk.App(outdir=str(tmp_path), context={"github_repository": "lecorrr/carrier-compliance"})
    with pytest.raises(SystemExit, match="expected owner@id/name@id"):
        build(app, stage)


def test_the_rules_really_run(code_path: Path, tmp_path: Path) -> None:
    """A check that passes on anything would look the same as a clean template."""
    app = cdk.App(outdir=str(tmp_path))
    stage = production("111122223333", "eu-central-1", alarm_email=None, code_path=code_path)
    build(app, stage)
    s3.Bucket(cdk.Stack(app, "Careless"), "Open")
    with pytest.raises(RuntimeError, match="does not require requests to use SSL"):
        app.synth()


def test_the_local_stage_differs_only_where_it_says_so(
    code_path: Path, tmp_path: Path, functions: Resources
) -> None:
    stage = local(federal_base_url="http://127.0.0.1:8099", code_path=code_path)
    templates = synthesize(stage, tmp_path)
    found = {
        item["Properties"]["FunctionName"]: item["Properties"]
        for name in ("ops", "service")
        for item in resources(templates[name], "AWS::Lambda::Function").values()
    }
    overrides = {name for name, _ in stage.overrides}
    for name, function in functions.items():
        twin = found[name.replace("-prod-", "-local-")]
        extra = set(twin["Environment"]["Variables"]) - set(function["Environment"]["Variables"])
        assert extra == overrides
        for setting in ("Handler", "Timeout", "MemorySize"):
            assert twin[setting] == function[setting]
