"""The commands of docs/aws.md, as far as they can be tried without an AWS account."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import boto3
import pytest
from botocore.exceptions import ClientError, NoCredentialsError

from scripts import preflight
from scripts.put_secrets import MAKERS


def test_the_scripts_accept_a_sign_in_without_a_stored_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What `aws login` leaves behind. boto3 needs an extra package to read it."""
    session = "arn:aws:iam::111122223333:user/somebody"
    config = tmp_path / "config"
    config.write_text(f"[default]\nlogin_session = {session}\nregion = eu-central-1\n")
    token = {
        "accessToken": {
            "accessKeyId": "temporary",
            "secretAccessKey": "s",
            "sessionToken": "t",
            "accountId": "111122223333",
            "expiresAt": (datetime.now(tz=UTC) + timedelta(hours=1)).isoformat(),
        },
        "clientId": "c",
        "refreshToken": "r",
        "dpopKey": "only for a new token",
    }
    cached = tmp_path / f"{hashlib.sha256(session.encode()).hexdigest()}.json"
    cached.write_text(json.dumps(token))
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_DEFAULT_REGION", "AWS_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_LOGIN_CACHE_DIRECTORY", str(tmp_path))

    signed_in = boto3.session.Session()

    credentials = signed_in.get_credentials()
    assert credentials is not None
    assert credentials.access_key == "temporary"
    assert signed_in.region_name == "eu-central-1"


def refusal(code: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": "no"}}, "Operation")


@pytest.fixture
def account(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """An account on the Free plan where everything works and nothing is set up yet."""
    account = Mock()
    account.get_caller_identity.return_value = {
        "Account": "111122223333",
        "Arn": "arn:aws:iam::111122223333:user/somebody",
    }
    account.get_account_plan_state.return_value = {
        "accountPlanType": "FREE",
        "accountPlanRemainingCredits": {"amount": 97.5, "unit": "USD"},
        "accountPlanExpirationDate": datetime(2027, 5, 25, tzinfo=UTC),
    }
    account.get_account_settings.return_value = {"AccountLimit": {"ConcurrentExecutions": 10}}
    account.get_parameter.side_effect = refusal("ParameterNotFound")
    account.get_paginator.return_value.paginate.return_value = []
    monkeypatch.setattr(boto3, "client", lambda *_args, **_options: account)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-central-1")
    return account


def output(capsys: pytest.CaptureFixture[str]) -> dict[str, str]:
    lines = capsys.readouterr().out.splitlines()
    return {line[:11].strip(): line[11:] for line in lines}


def test_preflight_says_what_the_account_has_and_what_is_left_to_do(
    account: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    preflight.main()
    assert output(capsys) == {
        "account": "111122223333 in eu-central-1, signed in as user/somebody",
        "plan": "FREE, 97.50 USD of credits left, until 2027-05-25",
        "functions": "10 at a time, the stacks need 10",
        "services": f"all {len(preflight.QUESTIONS)} answer",
        "bootstrap": "to do: npx cdk bootstrap -c stage=prod",
        "secrets": "to do: make secrets (missing: owner_database_url, database_url, jwt_key, "
        "sealing_key, openai_api_key)",
    }


def test_preflight_after_the_setup(account: Mock, capsys: pytest.CaptureFixture[str]) -> None:
    account.get_parameter.side_effect = None
    account.get_parameter.return_value = {"Parameter": {"Value": "34"}}
    stored = [{"Name": f"/carrier-compliance/prod/{name}"} for name in MAKERS]
    account.get_paginator.return_value.paginate.return_value = [{"Parameters": stored}]
    preflight.main()
    shown = output(capsys)
    assert (shown["bootstrap"], shown["secrets"]) == ("done, version 34", "done")


def test_a_refused_service_is_named_and_stops_the_setup(
    account: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    account.list_schedules.side_effect = refusal("SubscriptionRequiredException")
    with pytest.raises(SystemExit) as stopped:
        preflight.main()
    assert stopped.value.code
    assert output(capsys)["services"] == "refused: Scheduler (SubscriptionRequiredException: no)"


def test_too_few_functions_at_a_time_stop_the_setup(account: Mock) -> None:
    account.get_account_settings.return_value = {"AccountLimit": {"ConcurrentExecutions": 5}}
    with pytest.raises(SystemExit):
        preflight.main()


def test_an_account_without_a_plan_is_fine(
    account: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    """Accounts from before July 2025 have none."""
    account.get_account_plan_state.side_effect = refusal("ResourceNotFoundException")
    preflight.main()
    assert output(capsys)["plan"] == "unknown (ResourceNotFoundException: no)"


def test_a_refused_lambda_does_not_hide_the_rest(
    account: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    account.get_account_settings.side_effect = refusal("SubscriptionRequiredException")
    account.list_functions.side_effect = refusal("SubscriptionRequiredException")
    with pytest.raises(SystemExit):
        preflight.main()
    shown = output(capsys)
    assert shown["functions"] == "unknown (SubscriptionRequiredException: no)"
    assert shown["services"] == "refused: Lambda (SubscriptionRequiredException: no)"
    assert shown["secrets"].startswith("to do")


def test_the_root_user_is_told_to_step_aside(
    account: Mock, capsys: pytest.CaptureFixture[str]
) -> None:
    arn = "arn:aws:iam::111122223333:root"
    account.get_caller_identity.return_value = {"Account": "111122223333", "Arn": arn}
    preflight.main()
    assert "work as a user of your own" in output(capsys)["account"]


@pytest.mark.parametrize(
    ("problem", "advice"),
    [(NoCredentialsError(), "aws login"), (refusal("ExpiredToken"), "aws login")],
)
def test_nobody_signed_in(account: Mock, problem: Any, advice: str) -> None:
    account.get_caller_identity.side_effect = problem
    with pytest.raises(SystemExit, match=advice):
        preflight.main()


def test_no_region(account: Mock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("AWS_DEFAULT_REGION")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    with pytest.raises(SystemExit, match="aws configure set region"):
        preflight.main()
