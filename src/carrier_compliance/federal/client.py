"""The US Department of Transportation's open data portal (Socrata, SoQL queries). The
datasets are public and need no key."""

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

import httpx

from carrier_compliance.core.errors import FederalFormatError, FederalUnavailableError
from carrier_compliance.core.model import FederalRecord
from carrier_compliance.federal.parse import Row, build_records

BASE_URL = "https://data.transportation.gov/resource"
MAX_NUMBERS_PER_FETCH = 50

_ROW_LIMIT = 5000
_ATTEMPT_DELAYS_S = (0.0, 0.5, 2.0)
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Dataset:
    """The columns are the only ones requested. Addresses and phone numbers are left out:
    many carriers are one person working from home. The key is the column with the USDOT number,
    padded with zeros to so many digits."""

    name: str
    id: str
    columns: tuple[str, ...]
    key: str = "usdot_number"
    key_digits: int = 1


AUTHORITIES = Dataset(
    "Motus Carrier - All With History",
    "inys-ebih",
    (
        "usdot_number", "docket_number", "legal_name", "dba_name", "op_auth_type",
        "op_auth_status", "min_cov_amount", "bipd_file", "cargo_req", "cargo_file",
    ),
)  # fmt: skip
FILINGS = Dataset(
    "Motus Insur - All With History",
    "c5y8-a4uz",
    (
        "usdot_number", "ins_form_code", "policy_no", "insurance_company_name",
        "max_cov_amount", "underl_lim_amount", "effective_date", "trans_date",
    ),
)  # fmt: skip
NOTICES = Dataset(
    "Motus RevokeSuspend - All With History",
    "wb4f-neki",
    (
        "usdot_number", "docket_number", "op_auth_type", "order1_type_desc",
        "order1_serve_date", "order1_effective_date",
    ),
)  # fmt: skip
# The register before the current one, closed on 14 May 2026. It is asked because the current one
# does not list everybody: in December 2026 it had 145,737 of the 379,061 companies that this one
# showed as authorized to haul for others.
PREVIOUS = Dataset(
    "Carrier - All With History",
    "6eyk-hxee",
    ("dot_number", "legal_name", "dba_name", "common_stat", "contract_stat", "property_chk"),
    key="dot_number",
    key_digits=8,
)


class FederalRegister:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        clock: Callable[[], datetime],
        base_url: str = BASE_URL,
        attempt_delays_s: Sequence[float] = _ATTEMPT_DELAYS_S,
    ) -> None:
        self._http = http
        self._clock = clock
        self._base_url = base_url.rstrip("/")
        self._attempt_delays_s = attempt_delays_s

    async def fetch(self, usdot_numbers: Sequence[int]) -> dict[int, FederalRecord]:
        """Leaves out a carrier whose rows make no sense, unless that is every one of them."""
        if not 0 < len(usdot_numbers) <= MAX_NUMBERS_PER_FETCH:
            raise ValueError(f"fetch takes 1 to {MAX_NUMBERS_PER_FETCH} numbers")
        fetched_at = self._clock()
        failure: Exception | None = None
        try:
            async with asyncio.TaskGroup() as group:
                authorities = group.create_task(self._rows(AUTHORITIES, usdot_numbers))
                filings = group.create_task(self._rows(FILINGS, usdot_numbers))
                notices = group.create_task(self._rows(NOTICES, usdot_numbers))
                previous = group.create_task(self._previous_rows(usdot_numbers))
        except* (FederalUnavailableError, FederalFormatError) as failures:
            # One dataset failing cancels the others; the caller needs only the reason.
            failure = failures.exceptions[0]
        if failure is not None:
            raise failure
        return build_records(
            usdot_numbers,
            authorities=authorities.result(),
            filings=filings.result(),
            notices=notices.result(),
            previous=previous.result(),
            fetched_at=fetched_at,
        )

    async def _previous_rows(self, usdot_numbers: Sequence[int]) -> list[Row] | None:
        """None once the portal no longer has it. Nobody maintains that dataset any more, and
        losing it must not stop the checks."""
        try:
            return await self._rows(PREVIOUS, usdot_numbers)
        except FederalFormatError as error:
            logger.warning("the previous register is gone", extra={"reason": str(error)})
            return None

    async def _rows(self, dataset: Dataset, usdot_numbers: Sequence[int]) -> list[Row]:
        # The numbers are integers, so they cannot carry anything else into the query.
        wanted = ",".join(f"'{int(number):0{dataset.key_digits}}'" for number in usdot_numbers)
        response = await self._get(
            dataset,
            {
                "$select": ",".join(dataset.columns),
                "$where": f"{dataset.key} in ({wanted})",
                "$limit": str(_ROW_LIMIT),
            },
        )
        try:
            rows = response.json()
        except ValueError:
            raise FederalFormatError(f"{dataset.name} did not answer with JSON") from None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise FederalFormatError(f"{dataset.name} did not answer with a list of rows")
        if len(rows) >= _ROW_LIMIT:
            raise FederalFormatError(f"{dataset.name} answered with a cut-off list")
        return rows

    async def _get(self, dataset: Dataset, params: dict[str, str]) -> httpx.Response:
        url = f"{self._base_url}/{dataset.id}.json"
        reason = ""
        for attempt, delay_s in enumerate(self._attempt_delays_s, start=1):
            await asyncio.sleep(delay_s)
            try:
                response = await self._http.get(url, params=params)
            except httpx.TransportError as error:
                reason = type(error).__name__
            else:
                if response.is_success:
                    return response
                reason = f"HTTP {response.status_code}"
                if response.status_code not in _RETRY_STATUSES:
                    # A column or dataset that no longer exists answers 400 or 404.
                    raise FederalFormatError(f"{dataset.name} answered {reason}")
            logger.warning(
                "federal data portal did not answer",
                extra={"dataset": dataset.name, "attempt": attempt, "reason": reason},
            )
        raise FederalUnavailableError(f"{dataset.name}: {reason}")
