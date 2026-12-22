"""Measures how well the real model reads certificates: 48 documents, a few cents.

    python -m scripts.evaluate

Asks for an OpenAI API key unless OPENAI_API_KEY is set. Every document is invented and drawn
here, by the same hand as the reader, so a good result shows that reading works in principle.
How it does on real certificates only real ones can show, used with their owners' permission.
"""

import argparse
import asyncio
import math
import os
from collections import defaultdict
from dataclasses import dataclass
from getpass import getpass

from openai import AsyncOpenAI

from carrier_compliance.core.errors import ReadingFailedError
from carrier_compliance.core.model import Certificate
from carrier_compliance.core.reading import check_reading
from carrier_compliance.reader.contract import CertificateReader
from carrier_compliance.reader.openai_reader import OpenAIReader
from carrier_compliance.reader.pdf import extract_text
from carrier_compliance.reader.prompt import VERSION
from samples.cases import Case, build_cases


@dataclass(frozen=True)
class Result:
    case: Case
    differences: tuple[str, ...]
    # Wrong, and the check against the document did not notice.
    unnoticed: bool
    cost_micro_usd: int = 0


async def grade(reader: CertificateReader, case: Case) -> Result:
    text = extract_text(case.pdf)
    try:
        reading = await reader.read(text)
    except ReadingFailedError as error:
        refused = () if case.truth is None else (f"refused: {error}",)
        return Result(case, refused, unnoticed=False)
    differences = tuple(differences_between(case.truth, reading.certificate))
    unnoticed = bool(differences) and not check_reading(reading.certificate, text)
    return Result(case, differences, unnoticed, reading.cost_micro_usd)


def differences_between(truth: Certificate | None, read: Certificate) -> list[str]:
    if truth is None:
        return ["read as a certificate"]
    found = []
    if read.insured_name != truth.insured_name:
        found.append(f"insured name {read.insured_name!r}")
    if read.issued_on != truth.issued_on:
        found.append(f"issued on {read.issued_on}")
    found += [f"left out: {item}" for item in truth.coverages if item not in read.coverages]
    found += [f"not on the page: {item}" for item in read.coverages if item not in truth.coverages]
    return found


def wilson_interval(passed: int, total: int, z: float = 1.96) -> tuple[float, float]:
    """The range the true rate plausibly lies in, which is wide for a small set."""
    p = passed / total
    denominator = 1 + z * z / total
    centre = (p + z * z / (2 * total)) / denominator
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denominator
    return max(0.0, centre - half), min(1.0, centre + half)


def report(results: list[Result]) -> None:
    by_kind: dict[str, list[Result]] = defaultdict(list)
    for result in results:
        by_kind[result.case.kind].append(result)
    print(f"{'kind':<16}{'exact':>9}{'wrong and unnoticed':>22}")
    for kind, group in by_kind.items():
        exact = sum(not item.differences for item in group)
        print(f"{kind:<16}{exact:>6}/{len(group)}{sum(item.unnoticed for item in group):>22}")
    exact, total = sum(not item.differences for item in results), len(results)
    low, high = wilson_interval(exact, total)
    print(f"\nread exactly: {exact} of {total}, plausible range {low:.0%} to {high:.0%}")
    print(f"wrong and unnoticed: {sum(item.unnoticed for item in results)}")
    print(f"cost: ${sum(item.cost_micro_usd for item in results) / 1e6:.4f}")
    for item in results:
        for difference in item.differences:
            print(f"  {item.case.name}: {difference}")


async def evaluate(reader: CertificateReader, cases: list[Case], *, at_once: int) -> list[Result]:
    gate = asyncio.Semaphore(at_once)

    async def one(case: Case) -> Result:
        async with gate:
            return await grade(reader, case)

    async with asyncio.TaskGroup() as group:
        tasks = [group.create_task(one(case)) for case in cases]
    return [task.result() for task in tasks]


async def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--model", default="gpt-6-luna")
    parser.add_argument("--per-kind", type=int, default=8, help="documents of each kind")
    arguments = parser.parse_args()
    key = os.environ.get("OPENAI_API_KEY") or getpass("OpenAI API key (hidden): ").strip()
    cases = build_cases(arguments.per_kind)
    print(f"{len(cases)} invented documents, {arguments.model}, prompt {VERSION}\n")
    async with AsyncOpenAI(api_key=key, timeout=60, max_retries=3) as client:
        report(await evaluate(OpenAIReader(client, arguments.model), cases, at_once=4))


if __name__ == "__main__":
    asyncio.run(main())
