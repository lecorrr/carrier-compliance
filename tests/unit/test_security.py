import base64
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import jwt
import pytest

from carrier_compliance.core.access import ROLE_PERMISSIONS, Role
from carrier_compliance.core.errors import AuthenticationError, ConfigError, ConflictError
from carrier_compliance.security.access_tokens import LIFETIME, AccessTokens
from carrier_compliance.security.passwords import hash_password, verify_password
from carrier_compliance.security.seal import SecretBox

KEY = "k" * 32
NOW = datetime(2026, 12, 22, 12, tzinfo=UTC)


def tokens(now: datetime = NOW, key: str = KEY) -> AccessTokens:
    return AccessTokens(key, lambda: now)


def test_a_token_says_who_and_what_they_may_do() -> None:
    user_id, broker_id = uuid4(), uuid4()
    token = tokens().issue(user_id=user_id, broker_id=broker_id, role=Role.DISPATCHER)
    principal = tokens().verify(token)
    assert (principal.id, principal.broker_id) == (user_id, broker_id)
    assert principal.permissions == ROLE_PERMISSIONS[Role.DISPATCHER]


def test_a_token_works_until_its_last_second() -> None:
    token = tokens().issue(user_id=uuid4(), broker_id=uuid4(), role=Role.ADMIN)
    tokens(NOW + LIFETIME - timedelta(seconds=1)).verify(token)
    with pytest.raises(AuthenticationError, match="expired"):
        tokens(NOW + LIFETIME).verify(token)


def claims(**changes: object) -> dict[str, object]:
    return {
        "iss": "carrier-compliance",
        "aud": "carrier-compliance-api",
        "sub": str(uuid4()),
        "broker": str(uuid4()),
        "role": "admin",
        "iat": NOW,
        "exp": NOW + LIFETIME,
        **changes,
    }


@pytest.mark.parametrize(
    "token",
    [
        "",
        "not.a.token",
        jwt.encode(claims(), "x" * 32, algorithm="HS256"),
        jwt.encode(claims(), KEY + "k" * 32, algorithm="HS512"),
        jwt.encode(claims(), "", algorithm="none"),
        jwt.encode(claims(aud="another-api"), KEY, algorithm="HS256"),
        jwt.encode(claims(iss="someone-else"), KEY, algorithm="HS256"),
        jwt.encode(claims(role="owner"), KEY, algorithm="HS256"),
        jwt.encode(claims(sub="1 OR 1=1"), KEY, algorithm="HS256"),
        jwt.encode({k: v for k, v in claims().items() if k != "exp"}, KEY, algorithm="HS256"),
    ],
)
def test_other_tokens_are_refused(token: str) -> None:
    with pytest.raises(AuthenticationError, match="not valid"):
        tokens().verify(token)


def test_a_short_key_is_refused_at_startup() -> None:
    with pytest.raises(ConfigError, match="at least 32"):
        tokens(key="short")


def test_passwords_are_stored_as_argon2id_and_checked() -> None:
    stored = hash_password("correct horse battery", email="ann@example.com")
    assert stored.startswith("$argon2id$v=19$m=19456,t=2,p=1$")
    assert verify_password("correct horse battery", stored)
    assert not verify_password("incorrect horse battery", stored)
    assert not verify_password("correct horse battery", None)
    assert not verify_password("correct horse battery", "not a hash")


@pytest.mark.parametrize("password", ["aaaaaaaaaaaaaaaaaa", "Ann.Smith likes trucks"])
def test_passwords_that_are_easy_to_guess_are_refused(password: str) -> None:
    with pytest.raises(ConflictError, match="harder to guess"):
        hash_password(password, email="ann.smith@example.com")


def test_a_sealed_secret_opens_only_for_its_owner_and_key() -> None:
    owner = uuid4()
    box = SecretBox(base64.b64encode(b"a" * 32).decode())
    sealed = box.seal("whsec_secret", owner)
    assert b"whsec" not in sealed
    assert box.open(sealed, owner) == "whsec_secret"
    with pytest.raises(ConfigError, match="does not open"):
        box.open(sealed, uuid4())
    with pytest.raises(ConfigError, match="does not open"):
        SecretBox(base64.b64encode(b"b" * 32).decode()).open(sealed, owner)


@pytest.mark.parametrize("key", ["not base64!", base64.b64encode(b"short").decode()])
def test_a_malformed_sealing_key_is_refused(key: str) -> None:
    with pytest.raises(ConfigError, match="sealing key"):
        SecretBox(key)
