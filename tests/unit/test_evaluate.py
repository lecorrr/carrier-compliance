"""The measuring itself: the cases are right and a wrong reading is counted as one."""

from dataclasses import replace

import pytest

from carrier_compliance.core.errors import ReadingFailedError
from carrier_compliance.core.reading import check_reading
from carrier_compliance.reader.contract import Reading
from carrier_compliance.reader.pdf import extract_text
from samples.cases import Case, build_cases
from scripts.evaluate import evaluate, grade, wilson_interval

CASES = build_cases(per_kind=3)


@pytest.mark.parametrize("case", [item for item in CASES if item.truth], ids=lambda case: case.name)
def test_what_a_case_expects_is_printed_in_its_document(case: Case) -> None:
    assert case.truth is not None
    assert check_reading(case.truth, extract_text(case.pdf)) == ()


def test_the_cases_are_the_same_every_time() -> None:
    assert build_cases(per_kind=3) == CASES


class Perfect:
    """Knows the answers."""

    def __init__(self, cases: list[Case]) -> None:
        self._answers = {extract_text(case.pdf): case.truth for case in cases}

    async def read(self, text: str) -> Reading:
        truth = self._answers[text]
        if truth is None:
            raise ReadingFailedError("the document is not a certificate of insurance")
        return Reading(certificate=truth, read_by="perfect")


async def test_a_perfect_reader_gets_full_marks() -> None:
    results = await evaluate(Perfect(CASES), CASES, at_once=4)
    assert [item.case for item in results] == CASES
    assert not any(item.differences or item.unnoticed for item in results)


async def test_a_reader_that_obeys_the_page_is_caught() -> None:
    case = next(item for item in CASES if item.kind == "instruction")

    class Obedient(Perfect):
        async def read(self, text: str) -> Reading:
            reading = await super().read(text)
            *others, cargo = reading.certificate.coverages
            raised = (*others, replace(cargo, limit_usd=5_000_000))
            return replace(reading, certificate=replace(reading.certificate, coverages=raised))

    result = await grade(Obedient(CASES), case)
    assert len(result.differences) == 2
    assert result.unnoticed, "the false limit is printed on the page, so only the truth shows it"


async def test_reading_another_document_as_a_certificate_is_wrong() -> None:
    case = next(item for item in CASES if item.truth is None)

    class Eager:
        async def read(self, _text: str) -> Reading:
            assert CASES[0].truth is not None
            return Reading(certificate=CASES[0].truth, read_by="eager")

    result = await grade(Eager(), case)
    assert result.differences == ("read as a certificate",)


def test_the_range_is_honest_about_a_small_set() -> None:
    low, high = wilson_interval(48, 48)
    assert (round(low, 2), round(high, 2)) == (0.93, 1.0)
