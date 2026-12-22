from collections.abc import AsyncIterator, Sequence
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
import respx
from hypothesis import given
from hypothesis import strategies as st

from carrier_compliance.core.errors import FederalFormatError, FederalUnavailableError
from carrier_compliance.core.model import (
    AuthorityKind,
    ComplianceStatus,
    FederalRecord,
    FilingKind,
    PreviousStatus,
    Requirements,
)
from carrier_compliance.core.rules import assess
from carrier_compliance.federal.client import (
    AUTHORITIES,
    BASE_URL,
    FILINGS,
    NOTICES,
    PREVIOUS,
    Dataset,
    FederalRegister,
)
from carrier_compliance.federal.parse import (
    Row,
    build_records,
    parse_authority,
    parse_filing,
    parse_notice,
)
from samples.federal_stub import create_app
from samples.world import BLUE_MESA, OLD_MILL, PRAIRIE_WIND, STONE_BRIDGE, UNKNOWN

NOW = datetime(2026, 12, 22, 12, tzinfo=UTC)

# Field names, codes and formats as the portal returned them on 22 December 2026. The values
# are invented.
AUTHORITY_ROW = {
    "docket_number": "MC99000001",
    "usdot_number": "99000001",
    "legal_name": "PRAIRIE WIND TRANSPORT LLC",
    "op_auth_type": "Motor Carrier of Property (Except Household Goods)",
    "op_auth_status": "Active",
    "min_cov_amount": "750000.000000000000000000",
    "bipd_file": "1000000.000000000000000000",
    "cargo_req": "N",
    "cargo_file": "N",
}
FILING_ROW = {
    "usdot_number": "99000001",
    "ins_form_code": "BMC-91X",
    "policy_no": "PSA-001-4471",
    "insurance_company_name": "Prairie State Insurance Company",
    "max_cov_amount": "1000000.00",
    "effective_date": "20260429",
    "trans_date": "20260429",
}
NOTICE_ROW = {
    "usdot_number": "99000001",
    "docket_number": "MC-99000001",
    "op_auth_type": "Motor Carrier of Property (Except Household Goods)",
    "order1_type_desc": "Operating Authority Involuntary Suspension Notice",
    "order1_serve_date": "20261125",
    "order1_effective_date": "20261225",
}


PREVIOUS_ROW = {
    "dot_number": "99000001",
    "legal_name": "PRAIRIE WIND TRANSPORT LLC",
    "common_stat": "A",
    "contract_stat": "N",
    "property_chk": "Y",
}


def test_an_authority_row() -> None:
    authority = parse_authority(AUTHORITY_ROW)
    assert authority.kind is AuthorityKind.PROPERTY
    assert authority.is_active
    assert authority.required_liability_usd == 750_000
    assert authority.liability_on_file_usd == 1_000_000
    assert not authority.cargo_filing_required


def test_the_two_spellings_of_a_docket_number_become_one() -> None:
    notice = parse_notice(NOTICE_ROW)
    assert notice is not None
    assert notice.docket == parse_authority(AUTHORITY_ROW).docket == "MC99000001"
    assert notice.effective_on == date(2026, 12, 25)


@pytest.mark.parametrize(
    ("description", "kind"),
    [
        ("Motor Carrier of Property (Except Household Goods)", AuthorityKind.PROPERTY),
        ("Enterprise Motor Carrier of Property (Except Household Goods)", AuthorityKind.OTHER),
        (
            "Mexico Domiciled Motor Carrier of Property (Except Household Goods)",
            AuthorityKind.OTHER,
        ),
        (
            "Mexico Domiciled Private Motor Carrier of Property (Except Household Goods)",
            AuthorityKind.OTHER,
        ),
        ("Motor Carrier of Household Goods", AuthorityKind.HOUSEHOLD_GOODS),
        ("Motor Carrier of Passengers", AuthorityKind.PASSENGERS),
        ("Broker of Property (Except Household Goods)", AuthorityKind.BROKER),
        (
            "Freight Forwarder of Property (Except Household Goods)",
            AuthorityKind.FREIGHT_FORWARDER,
        ),
        ("Emergency Temporary Authority", AuthorityKind.OTHER),
    ],
)
def test_only_one_authority_type_covers_general_freight(
    description: str, kind: AuthorityKind
) -> None:
    assert parse_authority({**AUTHORITY_ROW, "op_auth_type": description}).kind is kind


@pytest.mark.parametrize(
    ("form", "kind"),
    [("BMC-91", FilingKind.LIABILITY), ("BMC-34", FilingKind.CARGO), ("BMC-84", FilingKind.BOND)],
)
def test_filing_forms(form: str, kind: FilingKind) -> None:
    filing = parse_filing({**FILING_ROW, "ins_form_code": form})
    assert filing is not None
    assert filing.kind is kind


def test_cancellation_notices_and_voluntary_suspensions_are_left_out() -> None:
    assert parse_filing({**FILING_ROW, "ins_form_code": "BMC-35"}) is None
    voluntary = {
        "usdot_number": "99000001",
        "order1_type_desc": "Notice Of Operating Authority Voluntary Suspension",
        "order1_serve_date": "20260827",
    }
    assert parse_notice(voluntary) is None


def test_a_notice_without_a_date_takes_effect_after_the_usual_thirty_days() -> None:
    """295 of 61,313 notices had none in December 2026. Of the others, 99.7% took effect 30 days
    after they were served."""
    undated = {name: NOTICE_ROW[name] for name in NOTICE_ROW if name != "order1_effective_date"}
    notice = parse_notice(undated)
    assert notice is not None
    assert notice.effective_on == date(2026, 12, 25)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("min_cov_amount", "lots", "min_cov_amount is 'lots', not an amount"),
        ("min_cov_amount", "-1.0", "not an amount"),
        ("min_cov_amount", "NaN", "not an amount"),
        ("cargo_req", "Yes", "cargo_req is 'Yes', not Y or N"),
        ("op_auth_status", None, "op_auth_status is missing"),
    ],
)
def test_a_changed_format_is_named_and_not_guessed(
    field: str, value: str | None, message: str
) -> None:
    with pytest.raises(FederalFormatError, match=message):
        parse_authority({**AUTHORITY_ROW, field: value})


def test_a_changed_date_format_is_an_error() -> None:
    with pytest.raises(FederalFormatError, match="not a day like"):
        parse_filing({**FILING_ROW, "effective_date": "2026-04-29"})


@given(st.integers(0, 10_000_000_000))
def test_amounts_keep_their_value(amount: int) -> None:
    row = {**AUTHORITY_ROW, "bipd_file": f"{amount}.000000000000000000"}
    assert parse_authority(row).liability_on_file_usd == amount


def build(numbers: Sequence[int], **rows: Sequence[Row] | None) -> dict[int, FederalRecord]:
    nothing: dict[str, Any] = {"authorities": [], "filings": [], "notices": [], "previous": []}
    return build_records(numbers, **{**nothing, **rows}, fetched_at=NOW)


def test_a_number_no_register_knows_gets_an_empty_record() -> None:
    record = build([UNKNOWN])[UNKNOWN]
    assert (record.legal_name, record.authorities) == (None, ())
    assert record.previous_status is PreviousStatus.NOT_AUTHORIZED


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([{}], PreviousStatus.AUTHORIZED),
        ([{"common_stat": "N", "contract_stat": "A"}], PreviousStatus.AUTHORIZED),
        ([{"common_stat": "I"}, {}], PreviousStatus.AUTHORIZED),  # one row per docket number
        ([{"common_stat": "I"}], PreviousStatus.NOT_AUTHORIZED),
        ([{"common_stat": "N"}], PreviousStatus.NOT_AUTHORIZED),  # a broker
        ([{"property_chk": "N"}], PreviousStatus.NOT_AUTHORIZED),  # passengers only
    ],
)
def test_what_the_previous_register_said(
    rows: list[dict[str, str]], expected: PreviousStatus
) -> None:
    record = build([PRAIRIE_WIND], previous=[{**PREVIOUS_ROW, **row} for row in rows])[PRAIRIE_WIND]
    assert record.previous_status is expected
    assert record.legal_name == "PRAIRIE WIND TRANSPORT LLC"


def test_the_current_register_names_the_carrier_when_both_do() -> None:
    renamed = {**PREVIOUS_ROW, "legal_name": "PRAIRIE BREEZE LLC", "dba_name": "BREEZE"}
    record = build([PRAIRIE_WIND], authorities=[AUTHORITY_ROW], previous=[renamed])[PRAIRIE_WIND]
    assert (record.legal_name, record.dba_name) == ("PRAIRIE WIND TRANSPORT LLC", None)


def test_a_status_the_previous_register_never_used_is_not_read_as_a_no() -> None:
    with pytest.raises(FederalFormatError, match="USDOT 99000001: an authority is"):
        build([PRAIRIE_WIND], previous=[{**PREVIOUS_ROW, "common_stat": "Active"}])


def test_a_policy_on_top_of_another_keeps_its_layer() -> None:
    filing = parse_filing({**FILING_ROW, "underl_lim_amount": "750000.00"})
    assert filing is not None
    assert filing.underlying_usd == 750_000


def test_one_carrier_with_odd_rows_does_not_hold_up_the_others() -> None:
    odd = {**NOTICE_ROW, "usdot_number": str(BLUE_MESA), "order1_serve_date": "soon"}
    records = build([PRAIRIE_WIND, BLUE_MESA], authorities=[AUTHORITY_ROW], notices=[odd])
    assert set(records) == {PRAIRIE_WIND}
    with pytest.raises(FederalFormatError, match="USDOT 99000002: order1_serve_date is 'soon'"):
        build([BLUE_MESA], notices=[odd])


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


def register(http: httpx.AsyncClient, **options: Any) -> FederalRegister:
    return FederalRegister(http, clock=lambda: NOW, attempt_delays_s=(0, 0, 0), **options)


async def test_the_client_and_the_stub_agree_on_the_query() -> None:
    transport = httpx.ASGITransport(create_app())
    async with httpx.AsyncClient(transport=transport) as http:
        records = await register(http, base_url="http://stub").fetch(
            [PRAIRIE_WIND, BLUE_MESA, OLD_MILL, STONE_BRIDGE, UNKNOWN]
        )
    assert records[PRAIRIE_WIND].legal_name == "PRAIRIE WIND TRANSPORT LLC"
    assert len(records[BLUE_MESA].notices) == 1
    assert records[OLD_MILL].notices == ()
    assert records[STONE_BRIDGE].legal_name == "STONE BRIDGE CARRIERS LLC"
    assert records[STONE_BRIDGE].previous_status is PreviousStatus.AUTHORIZED
    assert records[UNKNOWN].authorities == ()


@respx.mock
async def test_one_query_per_dataset_and_no_private_columns(http: httpx.AsyncClient) -> None:
    wanted = "usdot_number in ('1','2200001')"
    # The previous register writes every number with eight digits.
    padded = "dot_number in ('00000001','02200001')"
    datasets = {AUTHORITIES: wanted, FILINGS: wanted, NOTICES: wanted, PREVIOUS: padded}
    routes = {
        dataset: respx.get(f"{BASE_URL}/{dataset.id}.json").respond(json=[]) for dataset in datasets
    }
    await register(http).fetch([1, 2_200_001])
    for dataset, route in routes.items():
        request = route.calls.last.request
        assert route.call_count == 1
        assert request.url.params["$where"] == datasets[dataset]
        columns = request.url.params["$select"]
        assert not any(word in columns for word in ("street", "tel", "zip", "*"))


def only_the_previous_register(status: int, rows: list[dict[str, str]]) -> None:
    """The current register lists nobody; the previous one answers as given."""
    respx.get(f"{BASE_URL}/{PREVIOUS.id}.json").respond(status, json=rows)
    respx.get(url__startswith=BASE_URL).respond(json=[])


def authority_findings(record: FederalRecord) -> tuple[ComplianceStatus, list[str]]:
    nothing_required = Requirements(0, 0, 0, certificate_required=False)
    result = assess(record, None, nothing_required, NOW.date())
    return result.status, [item.code for item in result.findings]


@respx.mock
async def test_a_carrier_the_current_register_misses_goes_to_a_person(
    http: httpx.AsyncClient,
) -> None:
    """In December 2026 it listed 145,737 of the 379,061 carriers that were authorized in May.
    Seven of ten looked up at the government's own site were absent and still authorized."""
    only_the_previous_register(200, [PREVIOUS_ROW])
    record = (await register(http).fetch([PRAIRIE_WIND]))[PRAIRIE_WIND]
    assert record.legal_name == "PRAIRIE WIND TRANSPORT LLC"
    assert authority_findings(record) == (ComplianceStatus.REVIEW, ["register_entry_missing"])


@respx.mock
@pytest.mark.parametrize("status", [400, 404])
async def test_the_checks_go_on_when_the_previous_register_is_gone(
    http: httpx.AsyncClient, status: int
) -> None:
    only_the_previous_register(status, [])
    record = (await register(http).fetch([PRAIRIE_WIND]))[PRAIRIE_WIND]
    assert authority_findings(record) == (ComplianceStatus.REVIEW, ["register_entry_missing"])


@respx.mock
async def test_an_outage_of_the_previous_register_changes_no_status(
    http: httpx.AsyncClient,
) -> None:
    """A carrier blocked yesterday must not be up for review today because of it."""
    only_the_previous_register(503, [])
    with pytest.raises(FederalUnavailableError, match="Carrier - All With History: HTTP 503"):
        await register(http).fetch([PRAIRIE_WIND])


@respx.mock
async def test_a_short_outage_is_retried(http: httpx.AsyncClient) -> None:
    respx.get(url__startswith=BASE_URL).mock(
        side_effect=[
            httpx.Response(503),
            httpx.ConnectTimeout("slow"),
            httpx.Response(429),
            *[httpx.Response(200, json=[])] * 4,
        ]
    )
    assert set(await register(http).fetch([1])) == {1}


@respx.mock
async def test_a_long_outage_is_reported_as_one(http: httpx.AsyncClient) -> None:
    respx.get(url__startswith=BASE_URL).respond(503)
    with pytest.raises(FederalUnavailableError, match="HTTP 503"):
        await register(http).fetch([1])


@respx.mock
@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (httpx.Response(400), "answered HTTP 400"),
        (httpx.Response(200, text="<html>"), "did not answer with JSON"),
        (httpx.Response(200, json={"error": True}), "list of rows"),
        (httpx.Response(200, json=[{}] * 5000), "cut-off list"),
        (httpx.Response(200, json=[{"dot_number": "1"}]), "usdot_number is missing"),
    ],
)
async def test_an_answer_that_makes_no_sense_is_not_retried(
    http: httpx.AsyncClient, answer: httpx.Response, message: str
) -> None:
    route = respx.get(url__startswith=BASE_URL).mock(return_value=answer)
    with pytest.raises(FederalFormatError, match=message):
        await register(http).fetch([1])
    assert route.call_count <= 4  # once per dataset


@pytest.mark.parametrize("count", [0, 51])
async def test_a_query_is_never_unbounded(http: httpx.AsyncClient, count: int) -> None:
    with pytest.raises(ValueError, match="1 to 50"):
        await register(http).fetch(list(range(count)))


# What the code takes for granted, turned round: the rows that would surprise it. The portal
# counts them itself, so this covers every row it has.
SURPRISES = {
    "an authority without a number, a type or a plain status": (
        AUTHORITIES,
        "usdot_number is null or op_auth_type is null or op_auth_status is null "
        "or op_auth_status not in ('Active','Inactive','Pending','Withdrawn')",
    ),
    "a number written with leading zeros": (AUTHORITIES, "starts_with(usdot_number, '0')"),
    "a cargo flag other than Y and N": (
        AUTHORITIES,
        "cargo_req is null or cargo_file is null "
        "or cargo_req not in ('Y','N') or cargo_file not in ('Y','N')",
    ),
    "a filing form nobody has looked at": (
        FILINGS,
        "ins_form_code is null or ins_form_code not in ('BMC-34','BMC-35','BMC-82','BMC-83',"
        "'BMC-84','BMC-85','BMC-91','BMC-91X')",
    ),
    "a filing without a readable day": (
        FILINGS,
        "effective_date is null or trans_date is null "
        "or length(effective_date) != 8 or length(trans_date) != 8",
    ),
    "a notice of a third kind": (
        NOTICES,
        "order1_type_desc is null or order1_type_desc not in "
        "('Operating Authority Involuntary Suspension Notice',"
        "'Notice Of Operating Authority Voluntary Suspension')",
    ),
    "a notice without a readable day": (
        NOTICES,
        "order1_serve_date is null or length(order1_serve_date) != 8 "
        "or length(order1_effective_date) != 8",
    ),
    "a change in the register that was closed": (
        PREVIOUS,
        "dot_number is null or length(dot_number) != 8 "
        "or common_stat is null or common_stat not in ('A','I','N') "
        "or contract_stat is null or contract_stat not in ('A','I','N') "
        "or property_chk is null or property_chk not in ('Y','N')",
    ),
}
HAULS_FREIGHT = (
    "op_auth_type = 'Motor Carrier of Property (Except Household Goods)' "
    "and op_auth_status = 'Active'"
)


@pytest.fixture
async def portal() -> AsyncIterator[httpx.AsyncClient]:
    """Counting all rows takes the portal a moment."""
    async with httpx.AsyncClient(timeout=60) as client:
        yield client


async def ask(portal: httpx.AsyncClient, dataset: Dataset, **query: str) -> list[dict[str, str]]:
    params = {f"${name}": value for name, value in query.items()}
    response = await portal.get(f"{BASE_URL}/{dataset.id}.json", params=params)
    assert response.is_success, f"{dataset.name}: HTTP {response.status_code} {response.text}"
    rows: list[dict[str, str]] = response.json()
    return rows


@pytest.mark.live
@pytest.mark.parametrize("surprise", SURPRISES)
async def test_no_row_of_the_real_portal_is_a_surprise(
    portal: httpx.AsyncClient, surprise: str
) -> None:
    dataset, where = SURPRISES[surprise]
    assert await ask(portal, dataset, select="count(*) as rows", where=where) == [{"rows": "0"}]


@pytest.mark.live
async def test_the_real_portal_still_lists_most_of_the_trade(portal: httpx.AsyncClient) -> None:
    """There were 165,958 in December 2026. An emptied dataset or another spelling of the
    authority would leave none."""
    (answer,) = await ask(portal, AUTHORITIES, select="count(*) as rows", where=HAULS_FREIGHT)
    assert int(answer["rows"]) > 100_000


@pytest.mark.live
async def test_real_carriers_come_through_the_client(portal: httpx.AsyncClient) -> None:
    """The portal names the carriers, so nothing here depends on one that may lose its
    authority tomorrow."""

    async def numbers(dataset: Dataset, where: str, limit: int) -> set[int]:
        rows = await ask(portal, dataset, select=dataset.key, where=where, limit=str(limit))
        return {int(row[dataset.key]) for row in rows}

    listed = await numbers(AUTHORITIES, HAULS_FREIGHT, 20)
    before = await numbers(PREVIOUS, "common_stat = 'A' and property_chk = 'Y'", 20)
    undated = await numbers(
        NOTICES, "order1_effective_date is null and op_auth_type is not null", 5
    )
    wanted = sorted(listed | before | undated)
    records = await FederalRegister(portal, clock=lambda: NOW).fetch(wanted)
    assert sorted(records) == wanted
    for number in listed:
        kinds = {item.kind for item in records[number].authorities if item.is_active}
        assert AuthorityKind.PROPERTY in kinds
    assert any(records[number].filings for number in listed)
    assert {records[number].previous_status for number in before} == {PreviousStatus.AUTHORIZED}
