"""Decides whether a broker may give a carrier a load. Pure: facts and today's date in,
findings out."""

from collections.abc import Iterator
from datetime import date, timedelta

from carrier_compliance.core.model import (
    Assessment,
    Authority,
    AuthorityKind,
    Certificate,
    ComplianceStatus,
    Coverage,
    CoverageKind,
    FederalRecord,
    Filing,
    FilingKind,
    Finding,
    PreviousStatus,
    Requirements,
    Severity,
    SuspensionNotice,
)
from carrier_compliance.core.names import normalise_policy_number, same_company

_ORDER = {Severity.BLOCKING: 0, Severity.REVIEW: 1, Severity.INFO: 2}
_LABELS = {CoverageKind.AUTO_LIABILITY: "auto liability", CoverageKind.CARGO: "cargo"}
# The least that federal law asks of anyone who hauls freight for others: the limit for those
# with nothing heavier than a van (49 CFR 387.303). For some active carriers the register states
# no requirement at all.
_LOWEST_LIABILITY_USD = 300_000


def assess(
    record: FederalRecord,
    certificate: Certificate | None,
    requirements: Requirements,
    today: date,
) -> Assessment:
    findings = [
        *_authority_findings(record),
        *_suspension_findings(record, today),
        *_federal_insurance_findings(record),
        *_certificate_findings(certificate, requirements, today),
    ]
    if certificate is not None:
        findings += _comparison_findings(record, certificate, today)
    findings.sort(key=lambda finding: (_ORDER[finding.severity], finding.code, finding.subject))
    return Assessment(status=_status(findings), findings=tuple(findings))


def _status(findings: list[Finding]) -> ComplianceStatus:
    severities = {finding.severity for finding in findings}
    if Severity.BLOCKING in severities:
        return ComplianceStatus.BLOCKED
    if Severity.REVIEW in severities:
        return ComplianceStatus.REVIEW
    return ComplianceStatus.CLEAR


def _property_authorities(record: FederalRecord) -> list[Authority]:
    return [item for item in record.authorities if item.kind is AuthorityKind.PROPERTY]


def _authority_findings(record: FederalRecord) -> Iterator[Finding]:
    if not record.authorities:
        yield _not_listed(record)
        return
    hauling = _property_authorities(record)
    if any(item.is_active for item in hauling):
        return
    arranging = {AuthorityKind.BROKER, AuthorityKind.FREIGHT_FORWARDER}
    if any(item.is_active and item.kind in arranging for item in record.authorities):
        yield Finding(
            "broker_authority_only",
            Severity.BLOCKING,
            "It may arrange freight but not haul it, so a load given to it would be passed on.",
        )
    elif any(item.is_pending for item in hauling):
        yield Finding(
            "authority_pending",
            Severity.BLOCKING,
            "Its authority to haul property has been applied for and not granted yet.",
        )
    elif hauling:
        statuses = ", ".join(sorted({item.status.lower() for item in hauling}))
        yield Finding(
            "authority_inactive",
            Severity.BLOCKING,
            f"Its authority to haul property is {statuses}.",
        )
    else:
        yield Finding(
            "authority_other_only",
            Severity.BLOCKING,
            "It has no authority to haul general freight inside the United States.",
        )


def _not_listed(record: FederalRecord) -> Finding:
    """Being absent proves nothing by itself: the register that replaced another one in May 2026
    leaves out most carriers of the old one, among them many that are still authorized. It lists a
    company with all its authorities or not at all."""
    if record.previous_status is PreviousStatus.NOT_AUTHORIZED:
        return Finding(
            "not_registered",
            Severity.BLOCKING,
            "Neither the federal register nor the one before it shows an authority to haul "
            f"freight for USDOT {record.usdot_number}.",
        )
    known = (
        "showed an active authority"
        if record.previous_status is PreviousStatus.AUTHORIZED
        else "could not be read"
    )
    return Finding(
        "register_entry_missing",
        Severity.REVIEW,
        f"The federal register does not list it. The one before it, closed in May 2026, {known}. "
        "Look it up at safer.fmcsa.dot.gov before giving it a load.",
    )


def _suspension_findings(record: FederalRecord, today: date) -> Iterator[Finding]:
    upcoming = [
        notice
        for notice in record.notices
        if notice.effective_on > today and notice.kind in (AuthorityKind.PROPERTY, None)
    ]
    if not upcoming:
        return
    notice = min(upcoming, key=lambda item: item.effective_on)
    if _answered(record, notice):
        yield Finding(
            "suspension_answered",
            Severity.INFO,
            f"A new liability filing followed the suspension notice for {notice.effective_on}.",
            effective_on=notice.effective_on,
        )
    else:
        yield Finding(
            "suspension_scheduled",
            Severity.REVIEW,
            f"Its authority will be suspended on {notice.effective_on} unless it acts.",
            effective_on=notice.effective_on,
        )


def _answered(record: FederalRecord, notice: SuspensionNotice) -> bool:
    return any(
        filing.kind is FilingKind.LIABILITY
        and filing.filed_on >= notice.served_on
        and filing.effective_on <= notice.effective_on
        for filing in record.filings
    )


def _federal_insurance_findings(record: FederalRecord) -> Iterator[Finding]:
    active = [item for item in _property_authorities(record) if item.is_active]
    if not active:
        return
    best = max(active, key=lambda item: item.liability_on_file_usd - _required_liability(item))
    if best.liability_on_file_usd < _required_liability(best):
        yield Finding(
            "federal_liability_short",
            Severity.BLOCKING,
            f"The federal register shows ${best.liability_on_file_usd:,} of liability insurance; "
            f"at least ${_required_liability(best):,} is required.",
        )
    if all(item.cargo_filing_required and not item.cargo_filing_on_file for item in active):
        yield Finding(
            "federal_cargo_missing",
            Severity.BLOCKING,
            "Its authority requires a cargo insurance filing and none is on file.",
        )


def _required_liability(authority: Authority) -> int:
    return max(authority.required_liability_usd, _LOWEST_LIABILITY_USD)


def _certificate_findings(
    certificate: Certificate | None, requirements: Requirements, today: date
) -> Iterator[Finding]:
    if certificate is None:
        if requirements.certificate_required:
            yield Finding(
                "certificate_missing",
                Severity.REVIEW,
                "No certificate of insurance has been accepted for it.",
            )
        return
    for kind, limit_usd in (
        (CoverageKind.AUTO_LIABILITY, requirements.auto_liability_usd),
        (CoverageKind.CARGO, requirements.cargo_usd),
    ):
        if limit_usd > 0:
            yield from _coverage_findings(certificate, kind, limit_usd, requirements, today)


def _coverage_findings(
    certificate: Certificate,
    kind: CoverageKind,
    required_usd: int,
    requirements: Requirements,
    today: date,
) -> Iterator[Finding]:
    label = _LABELS[kind]
    policies = [item for item in certificate.coverages if item.kind is kind]
    if not policies:
        yield Finding(
            "coverage_missing",
            Severity.BLOCKING,
            f"The certificate shows no {label} insurance.",
            subject=kind,
        )
        return
    current = [item for item in policies if item.in_force_on(today)]
    if not current:
        yield _not_in_force(max(policies, key=lambda item: item.expires_on), label, today)
        return
    # The policy that covers the broker longest, among the largest ones.
    policy = max(current, key=lambda item: (item.limit_usd, item.expires_on))
    if policy.limit_usd < required_usd:
        yield Finding(
            "coverage_below_requirement",
            Severity.BLOCKING,
            f"Its {label} limit is ${policy.limit_usd:,}; you require ${required_usd:,}.",
            subject=kind,
        )
    covered_until = _covered_until(policies, policy, required_usd)
    if covered_until - today <= timedelta(days=requirements.expiry_notice_days):
        yield Finding(
            "coverage_expiring",
            Severity.REVIEW,
            f"Its {label} policy ends on {covered_until}.",
            subject=kind,
            effective_on=covered_until,
        )


def _covered_until(policies: list[Coverage], current: Coverage, required_usd: int) -> date:
    """Follows renewals listed on the same certificate that start before the policy ends."""
    until = current.expires_on
    for renewal in sorted(policies, key=lambda item: item.effective_on):
        if renewal.effective_on <= until and renewal.limit_usd >= required_usd:
            until = max(until, renewal.expires_on)
    return until


def _not_in_force(policy: Coverage, label: str, today: date) -> Finding:
    if policy.effective_on > today:
        return Finding(
            "coverage_not_started",
            Severity.BLOCKING,
            f"Its {label} policy starts on {policy.effective_on}.",
            subject=policy.kind,
            effective_on=policy.effective_on,
        )
    return Finding(
        "coverage_expired",
        Severity.BLOCKING,
        f"Its {label} policy ended on {policy.expires_on}.",
        subject=policy.kind,
        effective_on=policy.expires_on,
    )


def _comparison_findings(
    record: FederalRecord, certificate: Certificate, today: date
) -> Iterator[Finding]:
    names = [name for name in (record.legal_name, record.dba_name) if name]
    if names and not any(same_company(certificate.insured_name, name) for name in names):
        yield Finding(
            "insured_name_differs",
            Severity.REVIEW,
            f'The certificate is for "{certificate.insured_name}"; '
            f'the federal register says "{names[0]}".',
        )
    # Without an entry in the register there is no filing to compare with.
    if record.authorities and not matches_federal_filing(record, certificate, today):
        yield Finding(
            "policy_not_on_federal_file",
            Severity.REVIEW,
            "The auto liability policy on the certificate is not the one its insurer filed "
            "with the federal register.",
        )


def matches_federal_filing(record: FederalRecord, certificate: Certificate, today: date) -> bool:
    """The strongest check there is against an altered certificate: the filing comes from
    the insurer, not from the carrier."""
    filed = {
        normalise_policy_number(filing.policy_number): filing.insurer
        for filing in _liability_in_force(record, today)
    }
    return any(
        (insurer := filed.get(normalise_policy_number(policy.policy_number))) is not None
        and same_company(policy.insurer, insurer)
        for policy in certificate.coverages
        if policy.kind is CoverageKind.AUTO_LIABILITY
    )


def _liability_in_force(record: FederalRecord, today: date) -> list[Filing]:
    """The newest policy of each layer. The register goes on listing some policies that another
    one has replaced, and leaves them out of its own total too."""
    started = [
        filing
        for filing in record.filings
        if filing.kind is FilingKind.LIABILITY and filing.effective_on <= today
    ]
    newest = {
        filing.underlying_usd: filing.effective_on
        for filing in sorted(started, key=lambda item: item.effective_on)
    }
    return [filing for filing in started if filing.effective_on == newest[filing.underlying_usd]]
