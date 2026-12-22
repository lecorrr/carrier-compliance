"""Reads the invented certificates of samples/certificates.py without a model, so the local
stack and the end-to-end tests run offline and free. It cannot read a real certificate."""

import re
from datetime import date, datetime

from carrier_compliance.core.errors import ReadingFailedError
from carrier_compliance.reader.contract import ReadCoverage, ReadDocument, Reading, to_certificate

_TITLE = "CERTIFICATE OF INSURANCE"
_LINE = re.compile(
    r"^\s*(?P<kind>AUTO LIABILITY|MOTOR TRUCK CARGO|GENERAL LIABILITY|UMBRELLA)\s{2,}"
    r"(?P<insurer>\S.*?)\s{2,}(?P<number>\S+)\s+"
    r"(?P<start>\d{2}/\d{2}/\d{4})\s+(?P<end>\d{2}/\d{2}/\d{4})\s+\$(?P<limit>[\d,]+)\s*$",
    re.MULTILINE,
)
_KINDS = {
    "AUTO LIABILITY": "auto_liability",
    "MOTOR TRUCK CARGO": "cargo",
    "GENERAL LIABILITY": "general_liability",
    "UMBRELLA": "umbrella",
}


class TemplateReader:
    async def read(self, text: str) -> Reading:
        document = ReadDocument(
            is_certificate_of_insurance=_TITLE in text,
            insured_name=_field(text, "INSURED") or "",
            certificate_holder=_field(text, "CERTIFICATE HOLDER"),
            issued_on=_day(issued) if (issued := _field(text, "DATE ISSUED")) else None,
            coverages=[
                ReadCoverage.model_validate(
                    {
                        "kind": _KINDS[match["kind"]],
                        "insurer": match["insurer"],
                        "policy_number": match["number"],
                        "effective_on": _day(match["start"]),
                        "expires_on": _day(match["end"]),
                        "limit_usd": int(match["limit"].replace(",", "")),
                    }
                )
                for match in _LINE.finditer(text)
            ],
        )
        return Reading(certificate=to_certificate(document), read_by="template")


def _field(text: str, label: str) -> str | None:
    match = re.search(rf"^\s*{label}:\s*(\S.*?)\s*$", text, re.MULTILINE)
    return match[1] if match else None


def _day(value: str) -> date:
    try:
        return datetime.strptime(value, "%m/%d/%Y").date()  # noqa: DTZ007 - a day has no zone
    except ValueError as error:
        raise ReadingFailedError(f"{value!r} is not a date") from error
