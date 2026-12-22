"""The commands of docs/aws.md, as far as they can be tried without an AWS account."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
import pytest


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
