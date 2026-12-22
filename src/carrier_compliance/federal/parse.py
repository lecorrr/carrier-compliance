"""Turns rows of the federal datasets into the domain's vocabulary.

The datasets are written by different systems: one says "MC99000001" where another says
"MC-99000001", days are "20261225", and amounts are "750000.000000000000000000".
"""

import logging
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from carrier_compliance.core.errors import FederalFormatError
from carrier_compliance.core.model import (
    Authority,
    AuthorityKind,
    FederalRecord,
    Filing,
    FilingKind,
    PreviousStatus,
    SuspensionNotice,
)

type Row = Mapping[str, object]

# BMC-35 rows are cancellation notices, not policies. There are no new ones since the register
# moved to another system in May 2026, and where an old one took effect the carrier's status and
# its insurance on file already show it, so they are left out.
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
# From serving a notice to the suspension. In December 2026 that held for 60,864 of the 61,018
# notices with both days; another 295 did not say when they take effect.
_USUAL_NOTICE = timedelta(days=30)
# The only authority to haul general freight for others inside the United States. Enterprise and
# Mexico-domiciled carriers may move international cargo only, private ones only their own.
_PROPERTY = "motor carrier of property (except household goods)"

logger = logging.getLogger(__name__)


def build_records(
    usdot_numbers: Sequence[int],
    *,
    authorities: Iterable[Row],
    filings: Iterable[Row],
    notices: Iterable[Row],
    previous: Iterable[Row] | None,
    fetched_at: datetime,
) -> dict[int, FederalRecord]:
    """One record per number asked for, an empty one for a number that no register knows.
    `previous` holds the rows of the closed register, or None if it could not be read.

    A carrier whose rows make no sense is left out, so that it does not hold up the others. If
    that leaves nobody, the format has changed, and that is an error."""
    authorities_of = _by_number(authorities)
    filings_of = _by_number(filings)
    notices_of = _by_number(notices)
    previous_of = None if previous is None else _by_number(previous, "dot_number")
    records: dict[int, FederalRecord] = {}
    problem: FederalFormatError | None = None
    for number in usdot_numbers:
        try:
            records[number] = _build_record(
                number,
                authorities_of[number],
                filings_of[number],
                notices_of[number],
                None if previous_of is None else previous_of[number],
                fetched_at,
            )
        except FederalFormatError as error:
            problem = FederalFormatError(f"USDOT {number}: {error}")
            logger.warning("federal rows make no sense: %s", problem)
    if problem is not None and not records:
        raise problem
    return records


def _by_number(rows: Iterable[Row], column: str = "usdot_number") -> defaultdict[int, list[Row]]:
    grouped: defaultdict[int, list[Row]] = defaultdict(list)
    for row in rows:
        value = _required(row, column)
        if not value.isdecimal():
            raise FederalFormatError(f"{column} is {value!r}, not a number")
        grouped[int(value)].append(row)
    return grouped


def _build_record(
    number: int,
    authorities: list[Row],
    filings: list[Row],
    notices: list[Row],
    previous: list[Row] | None,
    fetched_at: datetime,
) -> FederalRecord:
    # The closed register gives a name to a carrier that the current one does not list.
    names = next(iter(authorities or previous or ()), {})
    return FederalRecord(
        usdot_number=number,
        legal_name=_optional(names, "legal_name"),
        dba_name=_optional(names, "dba_name"),
        authorities=tuple(parse_authority(row) for row in authorities),
        filings=tuple(filing for row in filings if (filing := parse_filing(row)) is not None),
        notices=tuple(notice for row in notices if (notice := parse_notice(row)) is not None),
        fetched_at=fetched_at,
        previous_status=_previous_status(previous),
    )


def _previous_status(rows: list[Row] | None) -> PreviousStatus:
    if rows is None:
        return PreviousStatus.UNKNOWN
    if any(_was_authorized(row) for row in rows):
        return PreviousStatus.AUTHORIZED
    return PreviousStatus.NOT_AUTHORIZED


def _was_authorized(row: Row) -> bool:
    """The closed register had two authorities to haul for others, common and contract, each
    active, inactive or never granted, and said beside them what may be hauled."""
    statuses = {_required(row, "common_stat"), _required(row, "contract_stat")}
    if not statuses <= {"A", "I", "N"}:
        raise FederalFormatError(f"an authority is {sorted(statuses)}, not A, I or N")
    return "A" in statuses and _flag(row, "property_chk")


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
        underlying_usd=_amount(row, "underl_lim_amount"),
    )


def parse_notice(row: Row) -> SuspensionNotice | None:
    """None for a voluntary suspension: the carrier asked for it, and the authority's own
    status shows it."""
    if _required(row, "order1_type_desc") != _INVOLUNTARY:
        return None
    authority = _optional(row, "op_auth_type")
    served_on = _day(row, "order1_serve_date")
    dated = _optional(row, "order1_effective_date") is not None
    return SuspensionNotice(
        docket=_docket(row),
        kind=_authority_kind(authority) if authority else None,
        served_on=served_on,
        effective_on=_day(row, "order1_effective_date") if dated else served_on + _USUAL_NOTICE,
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
