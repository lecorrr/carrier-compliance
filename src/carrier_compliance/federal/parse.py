"""Turns rows of the federal datasets into the domain's vocabulary.

The three datasets are written by different systems: one says "MC1115046" where another says
"MC-424836", days are "20261225", and amounts are "750000.000000000000000000".
"""

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from carrier_compliance.core.errors import FederalFormatError
from carrier_compliance.core.model import (
    Authority,
    AuthorityKind,
    FederalRecord,
    Filing,
    FilingKind,
    SuspensionNotice,
)

type Row = Mapping[str, object]

# BMC-35 rows are cancellation notices, not policies, and have not been updated since the
# register moved to its new system in May 2026, so they are left out.
_FILING_KINDS = {
    "BMC-91": FilingKind.LIABILITY,
    "BMC-91X": FilingKind.LIABILITY,
    "BMC-34": FilingKind.CARGO,
    "BMC-83": FilingKind.CARGO,
    "BMC-82": FilingKind.BOND,
    "BMC-84": FilingKind.BOND,
    "BMC-85": FilingKind.BOND,
}
_INVOLUNTARY = "Operating Authority Involuntary Suspension Notice"
# The only authority to haul general freight for others inside the United States. Enterprise and
# Mexico-domiciled carriers may move international cargo only, private ones only their own.
_PROPERTY = "motor carrier of property (except household goods)"


def build_records(
    usdot_numbers: Sequence[int],
    *,
    authorities: Iterable[Row],
    filings: Iterable[Row],
    notices: Iterable[Row],
    fetched_at: datetime,
) -> dict[int, FederalRecord]:
    """One record per number asked for. A number the register does not know gets an empty one."""
    names: dict[int, tuple[str | None, str | None]] = {}
    authorities_of: defaultdict[int, list[Authority]] = defaultdict(list)
    filings_of: defaultdict[int, list[Filing]] = defaultdict(list)
    notices_of: defaultdict[int, list[SuspensionNotice]] = defaultdict(list)
    for row in authorities:
        number = _usdot(row)
        names.setdefault(number, (_optional(row, "legal_name"), _optional(row, "dba_name")))
        authorities_of[number].append(parse_authority(row))
    for row in filings:
        if (filing := parse_filing(row)) is not None:
            filings_of[_usdot(row)].append(filing)
    for row in notices:
        if (notice := parse_notice(row)) is not None:
            notices_of[_usdot(row)].append(notice)
    return {
        number: FederalRecord(
            usdot_number=number,
            legal_name=names.get(number, (None, None))[0],
            dba_name=names.get(number, (None, None))[1],
            authorities=tuple(authorities_of[number]),
            filings=tuple(filings_of[number]),
            notices=tuple(notices_of[number]),
            fetched_at=fetched_at,
        )
        for number in usdot_numbers
    }


def parse_authority(row: Row) -> Authority:
    return Authority(
        docket=_docket(row),
        kind=_authority_kind(_required(row, "op_auth_type")),
        status=_required(row, "op_auth_status"),
        required_liability_usd=_amount(row, "min_cov_amount"),
        liability_on_file_usd=_amount(row, "bipd_file"),
        cargo_filing_required=_flag(row, "cargo_req"),
        cargo_filing_on_file=_flag(row, "cargo_file"),
    )


def parse_filing(row: Row) -> Filing | None:
    kind = _FILING_KINDS.get(_required(row, "ins_form_code"))
    if kind is None:
        return None
    return Filing(
        kind=kind,
        policy_number=_optional(row, "policy_no") or "",
        insurer=_optional(row, "insurance_company_name") or "",
        limit_usd=_amount(row, "max_cov_amount"),
        effective_on=_day(row, "effective_date"),
        filed_on=_day(row, "trans_date"),
    )


def parse_notice(row: Row) -> SuspensionNotice | None:
    """None for a voluntary suspension: the carrier asked for it, and the authority's own
    status shows it. Those rows carry no effective date."""
    if _required(row, "order1_type_desc") != _INVOLUNTARY:
        return None
    authority = _optional(row, "op_auth_type")
    return SuspensionNotice(
        docket=_docket(row),
        kind=_authority_kind(authority) if authority else None,
        served_on=_day(row, "order1_serve_date"),
        effective_on=_day(row, "order1_effective_date"),
    )


def _authority_kind(description: str) -> AuthorityKind:
    text = description.casefold()
    if text == _PROPERTY:
        return AuthorityKind.PROPERTY
    if "broker" in text:
        return AuthorityKind.BROKER
    if "freight forwarder" in text:
        return AuthorityKind.FREIGHT_FORWARDER
    if "passenger" in text:
        return AuthorityKind.PASSENGERS
    if text == "motor carrier of household goods":
        return AuthorityKind.HOUSEHOLD_GOODS
    return AuthorityKind.OTHER


def _usdot(row: Row) -> int:
    value = _required(row, "usdot_number")
    if not value.isdecimal():
        raise FederalFormatError(f"usdot_number is {value!r}, not a number")
    return int(value)


def _docket(row: Row) -> str | None:
    value = _optional(row, "docket_number")
    return value.replace("-", "") if value else None


def _amount(row: Row, field: str) -> int:
    value = _optional(row, field)
    if value is None:
        return 0
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise FederalFormatError(f"{field} is {value!r}, not an amount") from None
    if not amount.is_finite() or amount < 0:
        raise FederalFormatError(f"{field} is {value!r}, not an amount")
    return int(amount)


def _day(row: Row, field: str) -> date:
    value = _required(row, field)
    try:
        return datetime.strptime(value, "%Y%m%d").date()  # noqa: DTZ007 - a day has no zone
    except ValueError:
        raise FederalFormatError(f"{field} is {value!r}, not a day like 20261225") from None


def _flag(row: Row, field: str) -> bool:
    value = _required(row, field)
    if value not in ("Y", "N"):
        raise FederalFormatError(f"{field} is {value!r}, not Y or N")
    return value == "Y"


def _required(row: Row, field: str) -> str:
    value = _optional(row, field)
    if value is None:
        raise FederalFormatError(f"{field} is missing from a row with {sorted(row)}")
    return value


def _optional(row: Row, field: str) -> str | None:
    """The portal leaves empty fields out of its JSON altogether."""
    value = row.get(field)
    text = "" if value is None else str(value).strip()
    return text or None
