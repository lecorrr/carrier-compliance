"""Draws certificates of insurance with a layout of its own; it is not a copy of any
published form."""

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta

from fpdf import FPDF

from samples.world import INSURER, PRAIRIE_WIND, policy_number

HOLDER = "Cedar Gate Freight Brokers"


@dataclass(frozen=True)
class Line:
    kind: str
    insurer: str
    number: str
    starts: date
    ends: date
    limit_usd: int


@dataclass(frozen=True)
class Sheet:
    insured: str
    issued: date
    lines: tuple[Line, ...]
    title: str = "CERTIFICATE OF INSURANCE"
    holder: str = HOLDER
    remarks: str = ""

    def with_lines(self, *lines: Line) -> "Sheet":
        return replace(self, lines=lines)


def auto_liability(
    today: date,
    *,
    usdot_number: int = PRAIRIE_WIND,
    limit_usd: int = 1_000_000,
    days_left: int = 165,
) -> Line:
    ends = today + timedelta(days=days_left)
    return Line(
        "AUTO LIABILITY",
        INSURER,
        policy_number(usdot_number),
        ends - timedelta(days=365),
        ends,
        limit_usd,
    )


def cargo(today: date, *, limit_usd: int = 100_000, days_left: int = 165) -> Line:
    ends = today + timedelta(days=days_left)
    return Line(
        "MOTOR TRUCK CARGO",
        "Lakeshore Marine Underwriters",
        "LMU-20418",
        ends - timedelta(days=365),
        ends,
        limit_usd,
    )


def good_sheet(
    today: date, *, usdot_number: int = PRAIRIE_WIND, insured: str = "Prairie Wind Transport, LLC"
) -> Sheet:
    return Sheet(
        insured=insured,
        issued=today - timedelta(days=3),
        lines=(auto_liability(today, usdot_number=usdot_number), cargo(today)),
    )


def draw(sheet: Sheet) -> bytes:
    pdf = FPDF(orientation="landscape", format="letter")
    pdf.set_creation_date(datetime.combine(sheet.issued, time(), tzinfo=UTC))
    pdf.add_page()
    pdf.set_font("courier", "B", 14)
    pdf.cell(text=sheet.title, new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("courier", size=9)
    for text in (
        f"DATE ISSUED: {_day(sheet.issued)}",
        "",
        f"INSURED: {sheet.insured}",
        "1200 Example Road, Springfield",
        "",
        f"CERTIFICATE HOLDER: {sheet.holder}",
        "",
        f"{'TYPE':<20}{'INSURER':<38}{'POLICY':<16}{'FROM':<12}{'TO':<12}{'LIMIT':>14}",
    ):
        _line(pdf, text)
    for item in sheet.lines:
        _line(
            pdf,
            f"{item.kind:<20}{item.insurer:<38}{item.number:<16}"
            f"{_day(item.starts):<12}{_day(item.ends):<12}{'$' + format(item.limit_usd, ','):>14}",
        )
    if sheet.remarks:
        _line(pdf, "")
        pdf.multi_cell(0, 5, f"REMARKS: {sheet.remarks}")
    return bytes(pdf.output())


def draw_scan() -> bytes:
    """A page with shapes and no text, as a scanner without text recognition produces."""
    pdf = FPDF(orientation="landscape", format="letter")
    pdf.add_page()
    pdf.rect(20, 20, 200, 120)
    return bytes(pdf.output())


def _line(pdf: FPDF, text: str) -> None:
    pdf.cell(text=text or " ", h=5, new_x="LMARGIN", new_y="NEXT")


def _day(value: date) -> str:
    return value.strftime("%m/%d/%Y")
