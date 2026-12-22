import base64
from dataclasses import replace
from datetime import date
from uuid import RFC_4122, UUID, uuid4

import pytest
from hypothesis import given
from hypothesis import strategies as st

from carrier_compliance.core.access import API_KEY_PERMISSIONS, ROLE_PERMISSIONS, Permission, Role
from carrier_compliance.core.ids import new_id
from carrier_compliance.core.model import Certificate, Coverage, CoverageKind
from carrier_compliance.core.names import (
    normalise_company,
    normalise_policy_number,
    same_company,
)
from carrier_compliance.core.reading import amounts_in, check_reading, dates_in
from carrier_compliance.core.retry import WEBHOOK_DELAYS_S, delay_before_next
from carrier_compliance.core.signing import new_signing_secret, sign
from carrier_compliance.core.tokens import OpaqueToken, TokenPrefix, issue_token, parse_token


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("PRAIRIE WIND TRANSPORT LLC", "Prairie Wind Transport, L.L.C."),
        ("ALLIED WORLD INSURANCE COMPANY", "Allied World Ins. Co."),
        ("SMITH & SONS TRUCKING INC", "Smith and Sons Trucking"),
        ("JOHN DOE DBA ACME HAULING", "Acme Hauling LLC"),
        ("John Doe d/b/a Acme Hauling", "JOHN DOE"),
        ("THE BLUE LINE CO", "Blue Line Company"),
    ],
)
def test_the_same_company_written_two_ways(left: str, right: str) -> None:
    assert same_company(left, right)
    assert same_company(right, left)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("PRAIRIE WIND TRANSPORT LLC", "PRAIRIE WIND LOGISTICS LLC"),
        ("ACME", "ACME WEST"),
        ("", ""),
        ("LLC", "INC"),
        ("DBA", "DBA"),
    ],
)
def test_different_or_empty_names_do_not_match(left: str, right: str) -> None:
    assert not same_company(left, right)


@given(st.text(max_size=60))
def test_normalising_a_name_twice_changes_nothing(name: str) -> None:
    once = normalise_company(name)
    assert normalise_company(once) == once


def test_a_policy_number_is_the_same_with_and_without_separators() -> None:
    assert normalise_policy_number("psa 001-A") == normalise_policy_number("PSA001A") == "PSA001A"


def test_amounts_and_dates_are_found_in_every_usual_form() -> None:
    text = "$1,000,000 and 750000.00, not 12.50 or 1,00 | 06/05/2026 6/5/27 2026-12-19 Dec 3, 2026"
    text += " | January 14, 2027"
    assert amounts_in(text) == {1_000_000, 750_000, 2026, 2027}
    assert dates_in(text) == {
        date(2026, 6, 5),
        date(2027, 6, 5),
        date(2026, 12, 19),
        date(2026, 12, 3),
        date(2027, 1, 14),
    }


def test_impossible_dates_are_not_dates() -> None:
    assert dates_in("13/45/2026 2026-02-30 Foo 12, 2026") == set()


PAGE = """INSURED: Prairie Wind Transport, LLC   ISSUED 12/19/2026
AUTO LIABILITY  Prairie State Insurance   PSA-001  06/05/2026 06/05/2027 $1,000,000"""
AUTO = Coverage(
    kind=CoverageKind.AUTO_LIABILITY,
    insurer="Prairie State Insurance",
    policy_number="PSA-001",
    effective_on=date(2026, 6, 5),
    expires_on=date(2027, 6, 5),
    limit_usd=1_000_000,
)
READ = Certificate(
    insured_name="prairie wind transport, llc",
    certificate_holder=None,
    issued_on=date(2026, 12, 19),
    coverages=(AUTO,),
)


def test_a_reading_whose_values_are_all_on_the_page_has_no_issues() -> None:
    assert check_reading(READ, PAGE) == ()


@pytest.mark.parametrize(
    ("changed", "field"),
    [
        (replace(READ, insured_name="Invented Haulage"), "insured_name"),
        (replace(READ, issued_on=date(2026, 12, 1)), "issued_on"),
        (replace(READ, coverages=(replace(AUTO, insurer="Other"),)), "auto_liability.insurer"),
        (
            replace(READ, coverages=(replace(AUTO, policy_number="PSA-002"),)),
            "auto_liability.policy_number",
        ),
        (
            replace(READ, coverages=(replace(AUTO, limit_usd=2_000_000),)),
            "auto_liability.limit_usd",
        ),
        (
            replace(READ, coverages=(replace(AUTO, expires_on=date(2028, 6, 5)),)),
            "auto_liability.expires_on",
        ),
        (
            replace(READ, coverages=(replace(AUTO, effective_on=date(2026, 6, 6)),)),
            "auto_liability.effective_on",
        ),
    ],
)
def test_a_value_that_is_not_on_the_page_is_an_issue(changed: Certificate, field: str) -> None:
    (issue,) = check_reading(changed, PAGE)
    assert (issue.field, issue.problem) == (field, "not_in_document")


def test_a_certificate_without_auto_liability_is_an_issue() -> None:
    (issue,) = check_reading(replace(READ, coverages=()), PAGE)
    assert (issue.field, issue.problem) == ("auto_liability", "missing")


def test_tokens_survive_the_round_trip_and_nothing_else_does() -> None:
    token = issue_token(TokenPrefix.API_KEY, uuid4(), uuid4())
    assert parse_token(TokenPrefix.API_KEY, token.reveal()) == token
    assert token.matches(token.secret_hash)
    assert not token.matches(issue_token(TokenPrefix.API_KEY, uuid4(), uuid4()).secret_hash)
    assert parse_token(TokenPrefix.REFRESH, token.reveal()) is None


def test_a_token_may_contain_every_letter_of_its_alphabet() -> None:
    """Its body can hold the character that ends the prefix."""
    token = OpaqueToken(
        TokenPrefix.API_KEY, UUID(bytes=b"\xff" * 16), UUID(bytes=b"\xfb" * 16), b"\xef" * 32
    )
    text = token.reveal()
    assert {"_", "-"} <= set(text.removeprefix("cck_"))
    assert parse_token(TokenPrefix.API_KEY, text) == token
    assert parse_token(TokenPrefix.API_KEY, text + "!") is None
    assert parse_token(TokenPrefix.API_KEY, text[:-2]) is None


@given(st.text(max_size=120))
def test_parsing_a_made_up_token_never_raises(text: str) -> None:
    assert parse_token(TokenPrefix.REFRESH, text) is None
    assert parse_token(TokenPrefix.REFRESH, f"ccr_{text}") is None


def test_signatures_match_the_published_example() -> None:
    # https://docs.svix.com/receiving/verifying-payloads/how-manual
    signature = sign(
        "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw",
        "msg_p5jXN8AQM9LWM0D4loKWxJek",
        1614265330,
        b'{"test": 2432232314}',
    )
    assert signature == "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE="


def test_a_new_signing_secret_carries_32_random_bytes() -> None:
    first, second = new_signing_secret(), new_signing_secret()
    assert first != second
    assert len(base64.b64decode(first.removeprefix("whsec_"))) == 32


def test_ids_are_version_7_and_carry_their_time(monkeypatch: pytest.MonkeyPatch) -> None:
    moments = iter([1_797_948_494_681_999_999, 1_797_948_494_682_000_000])
    monkeypatch.setattr("time.time_ns", lambda: next(moments))
    monkeypatch.setattr("secrets.randbits", lambda bits: (1 << bits) - 1)
    first, second = new_id(), new_id()
    assert first < second
    # RFC 9562: 48 bits of milliseconds, the version, 12 random bits, the variant, 62 more.
    assert first.hex == f"{1_797_948_494_681:012x}7fffbfffffffffffffff"
    assert (first.version, first.variant) == (7, RFC_4122)


def test_retry_delays_grow_and_then_stay() -> None:
    delays = [delay_before_next(attempt, WEBHOOK_DELAYS_S) for attempt in range(1, 10)]
    assert delays[:6] == list(WEBHOOK_DELAYS_S)
    assert delays[6:] == [WEBHOOK_DELAYS_S[-1]] * 3


def test_only_people_decide_on_certificates_and_only_admins_manage_people() -> None:
    assert Permission.CERTIFICATES_REVIEW not in API_KEY_PERMISSIONS
    managing = {Permission.USERS_MANAGE, Permission.API_KEYS_MANAGE, Permission.WEBHOOKS_MANAGE}
    assert managing <= ROLE_PERMISSIONS[Role.ADMIN]
    assert not managing & ROLE_PERMISSIONS[Role.COMPLIANCE]
    assert ROLE_PERMISSIONS[Role.DISPATCHER] < ROLE_PERMISSIONS[Role.COMPLIANCE]
