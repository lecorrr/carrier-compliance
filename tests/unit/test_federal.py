from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from typing import Any

import httpx
import pytest
import respx
from hypothesis import given
from hypothesis import strategies as st

from carrier_compliance.core.errors import FederalFormatError, FederalUnavailableError
from carrier_compliance.core.model import AuthorityKind, FilingKind
from carrier_compliance.federal.client import (
    AUTHORITIES,
    BASE_URL,
    FILINGS,
    NOTICES,
    FederalRegister,
)
from carrier_compliance.federal.parse import (
    build_records,
    parse_authority,
    parse_filing,
    parse_notice,
)
from samples.federal_stub import create_app
from samples.world import BLUE_MESA, OLD_MILL, PRAIRIE_WIND, UNKNOWN

NOW = datetime(2026, 12, 22, 12, tzinfo=UTC)

# Field names, codes and formats as the portal returned them on 22 December 2026. The values
# are invented.
AUTHORITY_ROW = {
    "docket_number": "MC1115046",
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
    "policy_no": "6000-2014",
    "insurance_company_name": "Prairie State Insurance Company",
    "max_cov_amount": "1000000.00",
    "effective_date": "20260429",
    "trans_date": "20260429",
}
NOTICE_ROW = {
    "usdot_number": "99000001",
    "docket_number": "MC-1115046",
    "op_auth_type": "Motor Carrier of Property (Except Household Goods)",
    "order1_type_desc": "Operating Authority Involuntary Suspension Notice",
    "order1_serve_date": "20261125",
    "order1_effective_date": "20261225",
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
    assert notice.docket == parse_authority(AUTHORITY_ROW).docket == "MC1115046"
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


def test_a_number_the_register_does_not_know_gets_an_empty_record() -> None:
    records = build_records([UNKNOWN], authorities=[], filings=[], notices=[], fetched_at=NOW)
    assert records[UNKNOWN].authorities == ()
    assert records[UNKNOWN].legal_name is None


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
            [PRAIRIE_WIND, BLUE_MESA, OLD_MILL, UNKNOWN]
        )
    assert records[PRAIRIE_WIND].legal_name == "PRAIRIE WIND TRANSPORT LLC"
    assert len(records[BLUE_MESA].notices) == 1
    assert records[OLD_MILL].notices == ()
    assert records[UNKNOWN].authorities == ()


@respx.mock
async def test_one_query_per_dataset_and_no_private_columns(http: httpx.AsyncClient) -> None:
    routes = [
        respx.get(f"{BASE_URL}/{dataset.id}.json").respond(json=[])
        for dataset in (AUTHORITIES, FILINGS, NOTICES)
    ]
    await register(http).fetch([1, 2])
    for route in routes:
        request = route.calls.last.request
        assert route.call_count == 1
        assert request.url.params["$where"] == "usdot_number in ('1','2')"
        columns = request.url.params["$select"]
        assert not any(word in columns for word in ("street", "tel", "zip", "*"))


@respx.mock
async def test_a_short_outage_is_retried(http: httpx.AsyncClient) -> None:
    respx.get(url__startswith=BASE_URL).mock(
        side_effect=[
            httpx.Response(503),
            httpx.ConnectTimeout("slow"),
            httpx.Response(429),
            *[httpx.Response(200, json=[])] * 3,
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
    assert route.call_count <= 3  # once per dataset


@pytest.mark.parametrize("count", [0, 51])
async def test_a_query_is_never_unbounded(http: httpx.AsyncClient, count: int) -> None:
    with pytest.raises(ValueError, match="1 to 50"):
        await register(http).fetch(list(range(count)))


@pytest.mark.live
async def test_the_real_portal_still_has_every_column(http: httpx.AsyncClient) -> None:
    """Asks for fifty numbers in a row and prints nothing about them. When the portal renames a
    column or retires a dataset, this fails with the reason."""
    records = await FederalRegister(http, clock=lambda: NOW).fetch(range(2_200_000, 2_200_050))
    assert len(records) == 50
    assert any(record.authorities for record in records.values())
