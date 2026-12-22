"""Checks what a reader returned against the document it read.

A value counts only when it is written in the document. That catches invented values; it does
not catch a real value taken from the wrong row, which is why a certificate is accepted
without a person only when the insurer's own federal filing agrees with it (services.certificates).
"""

import re
from collections.abc import Iterator
from datetime import date, datetime

from carrier_compliance.core.model import Certificate, Coverage, CoverageKind, ReadingIssue

NOT_IN_DOCUMENT = "not_in_document"

_AMOUNT = re.compile(r"(?<![\d.,])(\d{1,3}(?:,\d{3})+|\d{4,12})(?:\.00)?(?!\d|[.,]\d)")
_NUMERIC_DATE = re.compile(r"(?<!\d)(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})(?!\d)")
_ISO_DATE = re.compile(r"(?<!\d)(\d{4})-(\d{2})-(\d{2})(?!\d)")
_LONG_DATE = re.compile(r"\b([A-Z][a-z]{2,8})\.? (\d{1,2}), (\d{4})\b")


def check_reading(certificate: Certificate, text: str) -> tuple[ReadingIssue, ...]:
    return tuple(_issues(certificate, text))


def _issues(certificate: Certificate, text: str) -> Iterator[ReadingIssue]:
    flat = _flatten(text)
    amounts = amounts_in(text)
    dates = dates_in(text)
    if _flatten(certificate.insured_name) not in flat:
        yield ReadingIssue("insured_name", NOT_IN_DOCUMENT)
    if certificate.issued_on is not None and certificate.issued_on not in dates:
        yield ReadingIssue("issued_on", NOT_IN_DOCUMENT)
    if not any(item.kind is CoverageKind.AUTO_LIABILITY for item in certificate.coverages):
        yield ReadingIssue(CoverageKind.AUTO_LIABILITY, "missing")
    for coverage in certificate.coverages:
        yield from _coverage_issues(coverage, flat, amounts, dates)


def _coverage_issues(
    coverage: Coverage, flat: str, amounts: set[int], dates: set[date]
) -> Iterator[ReadingIssue]:
    if _flatten(coverage.insurer) not in flat:
        yield ReadingIssue(f"{coverage.kind}.insurer", NOT_IN_DOCUMENT)
    if _flatten(coverage.policy_number) not in flat:
        yield ReadingIssue(f"{coverage.kind}.policy_number", NOT_IN_DOCUMENT)
    if coverage.limit_usd not in amounts:
        yield ReadingIssue(f"{coverage.kind}.limit_usd", NOT_IN_DOCUMENT)
    if coverage.effective_on not in dates:
        yield ReadingIssue(f"{coverage.kind}.effective_on", NOT_IN_DOCUMENT)
    if coverage.expires_on not in dates:
        yield ReadingIssue(f"{coverage.kind}.expires_on", NOT_IN_DOCUMENT)


def _flatten(text: str) -> str:
    return " ".join(text.casefold().split())


def amounts_in(text: str) -> set[int]:
    return {int(match.replace(",", "")) for match in _AMOUNT.findall(text)}


def dates_in(text: str) -> set[date]:
    found: set[date] = set()
    for month, day, year in _NUMERIC_DATE.findall(text):
        century = 2000 if len(year) == 2 else 0
        _add_date(found, century + int(year), int(month), int(day))
    for year, month, day in _ISO_DATE.findall(text):
        _add_date(found, int(year), int(month), int(day))
    for month_name, day, year in _LONG_DATE.findall(text):
        month_number = _month_number(month_name)
        if month_number is not None:
            _add_date(found, int(year), month_number, int(day))
    return found


def _add_date(found: set[date], year: int, month: int, day: int) -> None:
    try:
        found.add(date(year, month, day))
    except ValueError:
        return


def _month_number(name: str) -> int | None:
    for pattern in ("%B", "%b"):
        try:
            return datetime.strptime(name, pattern).month  # noqa: DTZ007 - only the month is read
        except ValueError:
            continue
    return None
