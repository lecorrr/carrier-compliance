"""The vocabulary shared by every module.

Conventions: amounts are whole US dollars, because insurance limits are stated that way.
Dates are calendar days in the United States; moments are timezone-aware and in UTC.
"""

from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum


class AuthorityKind(StrEnum):
    PROPERTY = "property"
    HOUSEHOLD_GOODS = "household_goods"
    PASSENGERS = "passengers"
    BROKER = "broker"
    FREIGHT_FORWARDER = "freight_forwarder"
    OTHER = "other"


class FilingKind(StrEnum):
    LIABILITY = "liability"
    CARGO = "cargo"
    BOND = "bond"


class PreviousStatus(StrEnum):
    """What the register that was closed in May 2026 last said about hauling freight for
    others."""

    AUTHORIZED = "authorized"
    NOT_AUTHORIZED = "not_authorized"
    UNKNOWN = "unknown"


class CoverageKind(StrEnum):
    AUTO_LIABILITY = "auto_liability"
    CARGO = "cargo"
    GENERAL_LIABILITY = "general_liability"
    UMBRELLA = "umbrella"


class Severity(StrEnum):
    BLOCKING = "blocking"
    REVIEW = "review"
    INFO = "info"


class ComplianceStatus(StrEnum):
    UNCHECKED = "unchecked"
    CLEAR = "clear"
    REVIEW = "review"
    BLOCKED = "blocked"


class CertificateStatus(StrEnum):
    AWAITING_UPLOAD = "awaiting_upload"
    READING = "reading"
    NEEDS_REVIEW = "needs_review"
    ACCEPTED = "accepted"
    REJECTED = "rejected"


@dataclass(frozen=True, slots=True)
class Authority:
    """One operating authority as the federal register states it."""

    docket: str | None
    kind: AuthorityKind
    status: str
    required_liability_usd: int
    liability_on_file_usd: int
    cargo_filing_required: bool
    cargo_filing_on_file: bool

    @property
    def is_active(self) -> bool:
        return self.status == "Active"

    @property
    def is_pending(self) -> bool:
        return self.status == "Pending"


@dataclass(frozen=True, slots=True)
class Filing:
    """One insurance policy or bond an insurer has filed with the federal register."""

    kind: FilingKind
    policy_number: str
    insurer: str
    limit_usd: int
    effective_on: date
    filed_on: date
    # 0 for a policy that pays from the first dollar, more for one on top of another.
    # A default, because records cached by version 0.1.0 do not have it.
    underlying_usd: int = 0


@dataclass(frozen=True, slots=True)
class SuspensionNotice:
    """Served in advance: the authority is suspended on the effective date unless the
    carrier fixes what the notice is about."""

    docket: str | None
    kind: AuthorityKind | None
    served_on: date
    effective_on: date


@dataclass(frozen=True, slots=True)
class FederalRecord:
    usdot_number: int
    legal_name: str | None
    dba_name: str | None
    authorities: tuple[Authority, ...]
    filings: tuple[Filing, ...]
    notices: tuple[SuspensionNotice, ...]
    fetched_at: datetime
    # A default for the same reason.
    previous_status: PreviousStatus = PreviousStatus.UNKNOWN


@dataclass(frozen=True, slots=True)
class Coverage:
    """One policy on a certificate. It ends at 12:01 a.m. on `expires_on`, so the last
    covered day is the day before."""

    kind: CoverageKind
    insurer: str
    policy_number: str
    effective_on: date
    expires_on: date
    limit_usd: int

    def in_force_on(self, day: date) -> bool:
        return self.effective_on <= day < self.expires_on


@dataclass(frozen=True, slots=True)
class Certificate:
    insured_name: str
    certificate_holder: str | None
    issued_on: date | None
    coverages: tuple[Coverage, ...]


@dataclass(frozen=True, slots=True)
class Requirements:
    """What one broker asks of a carrier, on top of the federal rules."""

    auto_liability_usd: int = 1_000_000
    cargo_usd: int = 100_000
    expiry_notice_days: int = 30
    certificate_required: bool = True


@dataclass(frozen=True, slots=True)
class Finding:
    code: str
    severity: Severity
    message: str
    subject: str = ""
    effective_on: date | None = None


@dataclass(frozen=True, slots=True)
class Assessment:
    status: ComplianceStatus
    findings: tuple[Finding, ...]


@dataclass(frozen=True, slots=True)
class ReadingIssue:
    """One value a person has to look at before the certificate counts."""

    field: str
    problem: str
