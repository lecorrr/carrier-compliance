"""Carriers as the federal datasets would list them: every value a string, amounts with
eighteen decimals, days without separators, empty fields left out."""

from dataclasses import dataclass, field
from datetime import date, timedelta

type Row = dict[str, str]

PRAIRIE_WIND = 99_000_001
BLUE_MESA = 99_000_002
HARBOR_POINT = 99_000_003
OLD_MILL = 99_000_004
SILVER_CREEK = 99_000_005
NORTH_FORK = 99_000_006
TWIN_PINES = 99_000_007
STONE_BRIDGE = 99_000_008
UNKNOWN = 99_000_099

INSURER = "Prairie State Insurance Company"

_CARRIER = "Motor Carrier of Property (Except Household Goods)"
_BROKER = "Broker of Property (Except Household Goods)"
_INVOLUNTARY = "Operating Authority Involuntary Suspension Notice"
_VOLUNTARY = "Notice Of Operating Authority Voluntary Suspension"


@dataclass
class FederalData:
    authorities: list[Row] = field(default_factory=list)
    filings: list[Row] = field(default_factory=list)
    notices: list[Row] = field(default_factory=list)
    previous: list[Row] = field(default_factory=list)


def policy_number(usdot_number: int) -> str:
    return f"PSA-{usdot_number % 1000:03}-4471"


def build_world(today: date) -> FederalData:
    data = FederalData()
    soon, last_month = today + timedelta(days=20), today - timedelta(days=30)

    _authority(data, PRAIRIE_WIND, "PRAIRIE WIND TRANSPORT LLC")
    _filing(data, PRAIRIE_WIND, today)

    _authority(data, BLUE_MESA, "BLUE MESA FREIGHT INC", dba="MESA EXPRESS")
    _filing(data, BLUE_MESA, today)
    _notice(data, BLUE_MESA, served=today - timedelta(days=10), effective=soon)

    _authority(data, HARBOR_POINT, "HARBOR POINT LOGISTICS LLC", kind=_BROKER, on_file=0)

    _authority(data, OLD_MILL, "OLD MILL HAULING CO", status="Inactive", on_file=0)
    # The carrier asked for this one, so the row has no effective date.
    data.notices.append(
        {
            "usdot_number": str(OLD_MILL),
            "order1_type_desc": _VOLUNTARY,
            "order1_serve_date": _day(last_month),
        }
    )

    _authority(data, SILVER_CREEK, "SILVER CREEK CARRIERS LLC", on_file=750_000)
    _filing(data, SILVER_CREEK, today, limit=750_000)

    _authority(data, NORTH_FORK, "NORTH FORK EXPRESS LLC")
    _notice(data, NORTH_FORK, served=last_month, effective=today + timedelta(days=5))
    _filing(data, NORTH_FORK, today, filed=today - timedelta(days=2))

    _authority(data, TWIN_PINES, "TWIN PINES TRUCKING LLC", status="Pending", on_file=0)

    # Only the register that was closed in May 2026 lists this one. So it is with most of the real
    # carriers that were authorized at the time.
    data.previous.append(
        {
            "dot_number": f"{STONE_BRIDGE:08}",
            "legal_name": "STONE BRIDGE CARRIERS LLC",
            "common_stat": "A",
            "contract_stat": "N",
            "property_chk": "Y",
        }
    )
    return data


def _authority(
    data: FederalData,
    usdot_number: int,
    name: str,
    *,
    dba: str | None = None,
    kind: str = _CARRIER,
    status: str = "Active",
    on_file: int = 1_000_000,
) -> None:
    row = {
        "usdot_number": str(usdot_number),
        "docket_number": f"MC{usdot_number}",
        "legal_name": name,
        "op_auth_type": kind,
        "op_auth_status": status,
        "min_cov_amount": "0.000000000000000000" if kind == _BROKER else _amount(750_000),
        "bipd_file": _amount(on_file),
        "cargo_req": "N",
        "cargo_file": "N",
    }
    if dba:
        row["dba_name"] = dba
    data.authorities.append(row)


def _filing(
    data: FederalData,
    usdot_number: int,
    today: date,
    *,
    limit: int = 1_000_000,
    filed: date | None = None,
) -> None:
    started = filed or today - timedelta(days=200)
    data.filings.append(
        {
            "usdot_number": str(usdot_number),
            "ins_form_code": "BMC-91X",
            "policy_no": policy_number(usdot_number),
            "insurance_company_name": INSURER,
            "max_cov_amount": f"{limit}.00",
            "underl_lim_amount": "0.00",
            "effective_date": _day(started),
            "trans_date": _day(started),
        }
    )


def _notice(data: FederalData, usdot_number: int, *, served: date, effective: date) -> None:
    data.notices.append(
        {
            "usdot_number": str(usdot_number),
            # This dataset writes the same number with a dash.
            "docket_number": f"MC-{usdot_number}",
            "op_auth_type": _CARRIER,
            "order1_type_desc": _INVOLUNTARY,
            "order1_serve_date": _day(served),
            "order1_effective_date": _day(effective),
        }
    )


def _amount(dollars: int) -> str:
    return f"{dollars}.000000000000000000"


def _day(value: date) -> str:
    return value.strftime("%Y%m%d")
