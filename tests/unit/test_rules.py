from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from carrier_compliance.core.model import (
    Authority,
    AuthorityKind,
    Certificate,
    ComplianceStatus,
    Coverage,
    CoverageKind,
    FederalRecord,
    Filing,
    FilingKind,
    PreviousStatus,
    Requirements,
    SuspensionNotice,
)
from carrier_compliance.core.rules import assess

TODAY = date(2026, 12, 22)
STANDARD = Requirements()

HAULING = Authority(
    docket="MC123456",
    kind=AuthorityKind.PROPERTY,
    status="Active",
    required_liability_usd=750_000,
    liability_on_file_usd=1_000_000,
    cargo_filing_required=False,
    cargo_filing_on_file=False,
)
FILING = Filing(
    kind=FilingKind.LIABILITY,
    policy_number="PSA-001",
    insurer="PRAIRIE STATE INS CO",
    limit_usd=1_000_000,
    effective_on=date(2026, 6, 1),
    filed_on=date(2026, 6, 1),
)
RECORD = FederalRecord(
    usdot_number=99_000_001,
    legal_name="PRAIRIE WIND TRANSPORT LLC",
    dba_name=None,
    authorities=(HAULING,),
    filings=(FILING,),
    notices=(),
    fetched_at=datetime(2026, 12, 22, 12, tzinfo=UTC),
)
AUTO = Coverage(
    kind=CoverageKind.AUTO_LIABILITY,
    insurer="Prairie State Insurance Company",
    policy_number="PSA 001",
    effective_on=date(2026, 6, 1),
    expires_on=date(2027, 6, 1),
    limit_usd=1_000_000,
)
CARGO = Coverage(
    kind=CoverageKind.CARGO,
    insurer="Lakeshore Marine",
    policy_number="LM-7",
    effective_on=date(2026, 6, 1),
    expires_on=date(2027, 6, 1),
    limit_usd=100_000,
)
CERTIFICATE = Certificate(
    insured_name="Prairie Wind Transport",
    certificate_holder=None,
    issued_on=TODAY,
    coverages=(AUTO, CARGO),
)


def codes(
    record: FederalRecord = RECORD,
    certificate: Certificate | None = CERTIFICATE,
    requirements: Requirements = STANDARD,
    today: date = TODAY,
) -> list[str]:
    return [item.code for item in assess(record, certificate, requirements, today).findings]


def with_authorities(*authorities: Authority) -> FederalRecord:
    return replace(RECORD, authorities=authorities)


def with_coverages(*coverages: Coverage) -> Certificate:
    return replace(CERTIFICATE, coverages=coverages)


def test_a_carrier_that_meets_everything_is_clear() -> None:
    result = assess(RECORD, CERTIFICATE, STANDARD, TODAY)
    assert result.status is ComplianceStatus.CLEAR
    assert result.findings == ()


@pytest.mark.parametrize(
    ("record", "code"),
    [
        (with_authorities(replace(HAULING, status="Inactive")), "authority_inactive"),
        (with_authorities(replace(HAULING, status="Withdrawn")), "authority_inactive"),
        (with_authorities(replace(HAULING, status="Pending")), "authority_pending"),
        (with_authorities(replace(HAULING, kind=AuthorityKind.BROKER)), "broker_authority_only"),
        (
            with_authorities(replace(HAULING, kind=AuthorityKind.HOUSEHOLD_GOODS)),
            "authority_other_only",
        ),
        (
            with_authorities(replace(HAULING, liability_on_file_usd=500_000)),
            "federal_liability_short",
        ),
        (with_authorities(replace(HAULING, cargo_filing_required=True)), "federal_cargo_missing"),
    ],
)
def test_what_the_register_says_can_block(record: FederalRecord, code: str) -> None:
    result = assess(record, CERTIFICATE, STANDARD, TODAY)
    assert result.status is ComplianceStatus.BLOCKED
    assert [item.code for item in result.findings] == [code]


def unlisted(previous_status: PreviousStatus) -> FederalRecord:
    """The register that replaced another one in May 2026 left most of its carriers out."""
    return replace(RECORD, authorities=(), filings=(), previous_status=previous_status)


@pytest.mark.parametrize(
    ("previous_status", "status", "code", "text"),
    [
        (
            PreviousStatus.AUTHORIZED,
            ComplianceStatus.REVIEW,
            "register_entry_missing",
            "showed an active authority",
        ),
        (
            PreviousStatus.UNKNOWN,
            ComplianceStatus.REVIEW,
            "register_entry_missing",
            "could not be read",
        ),
        (
            PreviousStatus.NOT_AUTHORIZED,
            ComplianceStatus.BLOCKED,
            "not_registered",
            "USDOT 99000001",
        ),
    ],
)
def test_a_carrier_the_register_does_not_list(
    previous_status: PreviousStatus, status: ComplianceStatus, code: str, text: str
) -> None:
    result = assess(unlisted(previous_status), CERTIFICATE, STANDARD, TODAY)
    assert result.status is status
    # Not a word about the policy: there is no filing to compare it with.
    assert [item.code for item in result.findings] == [code]
    assert text in result.findings[0].message


@pytest.mark.parametrize("previous_status", [PreviousStatus.AUTHORIZED, PreviousStatus.UNKNOWN])
def test_the_previous_register_never_clears_a_carrier(previous_status: PreviousStatus) -> None:
    nothing_required = Requirements(0, 0, 0, certificate_required=False)
    result = assess(unlisted(previous_status), None, nothing_required, TODAY)
    assert result.status is ComplianceStatus.REVIEW


def test_what_the_previous_register_said_does_not_matter_for_a_listed_carrier() -> None:
    inactive = with_authorities(replace(HAULING, status="Inactive"))
    before = replace(inactive, previous_status=PreviousStatus.AUTHORIZED)
    assert codes(before) == ["authority_inactive"]


def test_one_active_authority_is_enough_beside_an_old_one() -> None:
    assert codes(with_authorities(replace(HAULING, status="Inactive"), HAULING)) == []


def test_an_active_broker_licence_does_not_replace_a_pending_carrier_one() -> None:
    broker = replace(HAULING, kind=AuthorityKind.BROKER)
    pending = replace(HAULING, status="Pending")
    assert codes(with_authorities(broker, pending)) == ["broker_authority_only"]


NOTICE = SuspensionNotice(
    docket="MC123456",
    kind=AuthorityKind.PROPERTY,
    served_on=TODAY - timedelta(days=10),
    effective_on=TODAY + timedelta(days=20),
)


def test_a_suspension_notice_warns_before_it_takes_effect() -> None:
    result = assess(replace(RECORD, notices=(NOTICE,)), CERTIFICATE, STANDARD, TODAY)
    assert result.status is ComplianceStatus.REVIEW
    assert result.findings[0].code == "suspension_scheduled"
    assert result.findings[0].effective_on == NOTICE.effective_on


def test_a_notice_that_has_taken_effect_leaves_the_word_to_the_authority_status() -> None:
    past = replace(NOTICE, effective_on=TODAY)
    assert codes(replace(RECORD, notices=(past,))) == []


def test_a_notice_about_another_authority_does_not_count() -> None:
    other = replace(NOTICE, kind=AuthorityKind.BROKER)
    assert codes(replace(RECORD, notices=(other,))) == []


def test_a_filing_made_after_the_notice_answers_it() -> None:
    new_filing = replace(FILING, filed_on=NOTICE.served_on, policy_number="PSA-002")
    record = replace(RECORD, notices=(NOTICE,), filings=(FILING, new_filing))
    result = assess(record, CERTIFICATE, STANDARD, TODAY)
    assert result.status is ComplianceStatus.CLEAR
    assert [item.code for item in result.findings] == ["suspension_answered"]


def test_a_filing_that_starts_after_the_suspension_does_not_answer_it() -> None:
    late = replace(
        FILING, filed_on=NOTICE.served_on, effective_on=NOTICE.effective_on + timedelta(days=1)
    )
    record = replace(RECORD, notices=(NOTICE,), filings=(FILING, late))
    assert codes(record) == ["suspension_scheduled"]


def test_the_nearest_of_several_notices_is_reported() -> None:
    later = replace(NOTICE, effective_on=NOTICE.effective_on + timedelta(days=30))
    result = assess(replace(RECORD, notices=(later, NOTICE)), CERTIFICATE, STANDARD, TODAY)
    assert [item.effective_on for item in result.findings] == [NOTICE.effective_on]


def test_a_missing_certificate_needs_review_unless_the_broker_does_not_want_one() -> None:
    assert codes(certificate=None) == ["certificate_missing"]
    assert codes(certificate=None, requirements=Requirements(certificate_required=False)) == []


@pytest.mark.parametrize(
    ("coverages", "finding"),
    [
        ((CARGO,), ("coverage_missing", "auto_liability")),
        ((AUTO,), ("coverage_missing", "cargo")),
        ((AUTO, replace(CARGO, limit_usd=99_999)), ("coverage_below_requirement", "cargo")),
        ((AUTO, replace(CARGO, expires_on=TODAY)), ("coverage_expired", "cargo")),
        (
            (AUTO, replace(CARGO, effective_on=TODAY + timedelta(days=1))),
            ("coverage_not_started", "cargo"),
        ),
    ],
)
def test_certificate_problems_that_block(
    coverages: tuple[Coverage, ...], finding: tuple[str, str]
) -> None:
    result = assess(RECORD, with_coverages(*coverages), STANDARD, TODAY)
    assert result.status is ComplianceStatus.BLOCKED
    assert finding in [(item.code, item.subject) for item in result.findings]


@pytest.mark.parametrize(
    ("days_left", "expected"),
    [
        (0, ["coverage_expired"]),  # it ended at 12:01 this morning
        (1, ["coverage_expiring"]),
        (30, ["coverage_expiring"]),
        (31, []),
    ],
)
def test_a_policy_ends_at_the_start_of_its_last_day(days_left: int, expected: list[str]) -> None:
    ending = replace(CARGO, expires_on=TODAY + timedelta(days=days_left))
    assert codes(certificate=with_coverages(AUTO, ending)) == expected


def test_a_renewal_on_the_same_certificate_silences_the_expiry_warning() -> None:
    ending = replace(CARGO, expires_on=TODAY + timedelta(days=5))
    renewal = replace(
        CARGO,
        policy_number="LM-8",
        effective_on=ending.expires_on,
        expires_on=ending.expires_on + timedelta(days=365),
    )
    assert codes(certificate=with_coverages(AUTO, ending, renewal)) == []


def test_a_renewal_below_the_requirement_does_not_silence_it() -> None:
    ending = replace(CARGO, expires_on=TODAY + timedelta(days=5))
    small = replace(
        CARGO,
        effective_on=ending.expires_on,
        expires_on=TODAY + timedelta(days=370),
        limit_usd=5_000,
    )
    assert codes(certificate=with_coverages(AUTO, ending, small)) == ["coverage_expiring"]


def test_a_requirement_of_zero_switches_the_check_off() -> None:
    assert codes(certificate=with_coverages(AUTO), requirements=Requirements(cargo_usd=0)) == []


def test_a_certificate_for_another_company_needs_review() -> None:
    other = replace(CERTIFICATE, insured_name="Someone Else Hauling Inc")
    assert codes(certificate=other) == ["insured_name_differs"]


@pytest.mark.parametrize(
    "policy",
    [
        replace(AUTO, policy_number="PSA-999"),
        replace(AUTO, insurer="Another Insurance Company"),
    ],
)
def test_a_policy_the_insurer_never_filed_needs_review(policy: Coverage) -> None:
    assert codes(certificate=with_coverages(policy, CARGO)) == ["policy_not_on_federal_file"]


def test_a_filing_that_has_not_started_does_not_confirm_a_policy() -> None:
    pending = replace(FILING, effective_on=TODAY + timedelta(days=1))
    assert codes(replace(RECORD, filings=(pending,))) == ["policy_not_on_federal_file"]


def test_what_starts_today_counts_today() -> None:
    today = replace(CARGO, effective_on=TODAY)
    assert codes(certificate=with_coverages(AUTO, today)) == []
    assert codes(replace(RECORD, filings=(replace(FILING, effective_on=TODAY),))) == []


NEXT_POLICY = replace(FILING, policy_number="PSA-002", effective_on=TODAY)


def test_a_replaced_policy_no_longer_confirms_a_certificate() -> None:
    """The register went on listing the old policy of about 950 carriers in December 2026. An
    old certificate with new dates on it would show that number."""
    record = replace(RECORD, filings=(NEXT_POLICY, FILING))
    assert codes(record) == ["policy_not_on_federal_file"]
    renewed = replace(AUTO, policy_number="PSA-002", effective_on=TODAY)
    assert codes(record, with_coverages(renewed, CARGO)) == []


def test_a_policy_counts_until_the_day_the_next_one_starts() -> None:
    tomorrow = replace(NEXT_POLICY, effective_on=TODAY + timedelta(days=1))
    assert codes(replace(RECORD, filings=(FILING, tomorrow))) == []


def test_a_policy_on_top_of_another_does_not_replace_it() -> None:
    excess = replace(NEXT_POLICY, underlying_usd=1_000_000)
    assert codes(replace(RECORD, filings=(FILING, excess))) == []


def test_a_filing_that_starts_on_the_day_of_the_suspension_answers_it() -> None:
    in_time = replace(FILING, filed_on=NOTICE.served_on, effective_on=NOTICE.effective_on)
    record = replace(RECORD, notices=(NOTICE,), filings=(FILING, in_time))
    result = assess(record, CERTIFICATE, STANDARD, TODAY)
    assert [(item.code, item.effective_on) for item in result.findings] == [
        ("suspension_answered", NOTICE.effective_on)
    ]


def test_exactly_the_federal_minimum_is_enough() -> None:
    least = replace(HAULING, liability_on_file_usd=HAULING.required_liability_usd)
    assert codes(with_authorities(least)) == []


@pytest.mark.parametrize(
    ("on_file_usd", "expected"),
    [(0, ["federal_liability_short"]), (299_999, ["federal_liability_short"]), (300_000, [])],
)
def test_a_register_that_asks_for_nothing_does_not_lower_the_federal_minimum(
    on_file_usd: int, expected: list[str]
) -> None:
    """In December 2026 it stated $0 for 5,009 active carriers, 441 of them with $0 on file."""
    silent = replace(HAULING, required_liability_usd=0, liability_on_file_usd=on_file_usd)
    assert codes(with_authorities(silent)) == expected


def test_of_several_authorities_the_best_insured_one_counts() -> None:
    """A second docket that asks for more, for hazardous freight, does not take the first away."""
    hazardous = replace(HAULING, required_liability_usd=5_000_000)
    assert codes(with_authorities(HAULING, hazardous)) == []
    assert codes(with_authorities(hazardous, HAULING)) == []


ALL_FINDINGS = [
    (with_authorities(replace(HAULING, status="Inactive")), CERTIFICATE, "inactive"),
    (with_authorities(replace(HAULING, status="Pending")), CERTIFICATE, "not granted yet"),
    (with_authorities(replace(HAULING, kind=AuthorityKind.BROKER)), CERTIFICATE, "not haul"),
    (with_authorities(replace(HAULING, kind=AuthorityKind.PASSENGERS)), CERTIFICATE, "general"),
    (
        with_authorities(replace(HAULING, liability_on_file_usd=500_000)),
        CERTIFICATE,
        "$500,000 of liability insurance; at least $750,000 is required",
    ),
    (with_authorities(replace(HAULING, cargo_filing_required=True)), CERTIFICATE, "cargo"),
    (replace(RECORD, notices=(NOTICE,)), CERTIFICATE, f"suspended on {NOTICE.effective_on}"),
    (
        replace(RECORD, notices=(NOTICE,), filings=(replace(FILING, filed_on=TODAY),)),
        CERTIFICATE,
        f"followed the suspension notice for {NOTICE.effective_on}",
    ),
    (RECORD, None, "No certificate"),
    (RECORD, with_coverages(AUTO), "no cargo insurance"),
    (
        RECORD,
        with_coverages(AUTO, replace(CARGO, limit_usd=50_000)),
        "cargo limit is $50,000; you require $100,000",
    ),
    (
        RECORD,
        with_coverages(AUTO, replace(CARGO, effective_on=date(2027, 1, 5))),
        "cargo policy starts on 2027-01-05",
    ),
    (
        RECORD,
        with_coverages(AUTO, replace(CARGO, expires_on=date(2026, 12, 1))),
        "cargo policy ended on 2026-12-01",
    ),
    (
        RECORD,
        with_coverages(AUTO, replace(CARGO, expires_on=date(2027, 1, 5))),
        "cargo policy ends on 2027-01-05",
    ),
    (
        RECORD,
        replace(CERTIFICATE, insured_name="Someone Else Inc"),
        '"Someone Else Inc"; the federal register says "PRAIRIE WIND TRANSPORT LLC"',
    ),
    (RECORD, with_coverages(replace(AUTO, policy_number="X"), CARGO), "not the one its insurer"),
]


@pytest.mark.parametrize(("record", "certificate", "says"), ALL_FINDINGS)
def test_a_finding_tells_a_person_what_is_wrong(
    record: FederalRecord, certificate: Certificate | None, says: str
) -> None:
    (finding,) = assess(record, certificate, STANDARD, TODAY).findings
    assert says in finding.message


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        (replace(CARGO, expires_on=date(2027, 1, 5)), date(2027, 1, 5)),
        (replace(CARGO, expires_on=date(2026, 12, 1)), date(2026, 12, 1)),
        (replace(CARGO, effective_on=date(2027, 1, 5)), date(2027, 1, 5)),
    ],
)
def test_a_finding_about_time_carries_its_policy_and_its_day(
    changed: Coverage, expected: date
) -> None:
    (finding,) = assess(RECORD, with_coverages(AUTO, changed), STANDARD, TODAY).findings
    assert (finding.subject, finding.effective_on) == (CoverageKind.CARGO, expected)


days = st.integers(min_value=-400, max_value=400).map(lambda offset: TODAY + timedelta(days=offset))


@st.composite
def coverages(draw: st.DrawFn) -> Coverage:
    start = draw(days)
    return Coverage(
        kind=draw(st.sampled_from(CoverageKind)),
        insurer="Prairie State Insurance Company",
        policy_number="PSA-001",
        effective_on=start,
        expires_on=start + timedelta(days=draw(st.integers(1, 800))),
        limit_usd=draw(st.integers(1, 5_000_000)),
    )


@given(items=st.lists(coverages(), max_size=5), extra=st.integers(1, 5_000_000))
def test_more_insurance_never_makes_a_carrier_worse(items: list[Coverage], extra: int) -> None:
    order = [ComplianceStatus.BLOCKED, ComplianceStatus.REVIEW, ComplianceStatus.CLEAR]
    before = assess(RECORD, with_coverages(*items), STANDARD, TODAY).status
    raised = [replace(item, limit_usd=item.limit_usd + extra) for item in items]
    after = assess(RECORD, with_coverages(*raised), STANDARD, TODAY).status
    assert order.index(after) >= order.index(before)


@given(items=st.lists(coverages(), max_size=5))
def test_clear_means_that_both_policies_are_in_force_and_large_enough(
    items: list[Coverage],
) -> None:
    if assess(RECORD, with_coverages(*items), STANDARD, TODAY).status is ComplianceStatus.CLEAR:
        for kind, required in (
            (CoverageKind.AUTO_LIABILITY, STANDARD.auto_liability_usd),
            (CoverageKind.CARGO, STANDARD.cargo_usd),
        ):
            assert any(
                item.kind is kind and item.in_force_on(TODAY) and item.limit_usd >= required
                for item in items
            )
