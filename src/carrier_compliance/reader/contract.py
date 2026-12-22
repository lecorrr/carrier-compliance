from dataclasses import dataclass
from datetime import date
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from carrier_compliance.core.errors import ReadingFailedError
from carrier_compliance.core.model import Certificate, Coverage, CoverageKind


class ReadCoverage(BaseModel):
    kind: Literal["auto_liability", "cargo", "general_liability", "umbrella"]
    insurer: str = Field(description="The insurance company, not the agency that issued the page")
    policy_number: str
    effective_on: date
    expires_on: date
    limit_usd: int = Field(description="The limit for one accident or occurrence, whole dollars")


class ReadDocument(BaseModel):
    """What a reader fills in. Also the JSON schema the model has to follow."""

    is_certificate_of_insurance: bool
    insured_name: str = Field(description="The trucking company the policies cover")
    certificate_holder: str | None = Field(description="Who the certificate was issued to")
    issued_on: date | None
    coverages: list[ReadCoverage]


@dataclass(frozen=True, slots=True)
class Reading:
    certificate: Certificate
    read_by: str
    cost_micro_usd: int = 0


class CertificateReader(Protocol):
    async def read(self, text: str) -> Reading:
        """Raises ReadingFailedError when the text is not a usable certificate and
        ReaderUnavailableError when trying later may help."""
        ...


def to_certificate(document: ReadDocument) -> Certificate:
    if not document.is_certificate_of_insurance:
        raise ReadingFailedError("the document is not a certificate of insurance")
    if not document.insured_name.strip():
        raise ReadingFailedError("the document names no insured company")
    for item in document.coverages:
        if item.expires_on <= item.effective_on or item.limit_usd <= 0:
            raise ReadingFailedError(f"the {item.kind} policy has an impossible period or limit")
    return Certificate(
        insured_name=document.insured_name.strip(),
        certificate_holder=(document.certificate_holder or "").strip() or None,
        issued_on=document.issued_on,
        coverages=tuple(
            Coverage(
                kind=CoverageKind(item.kind),
                insurer=item.insurer.strip(),
                policy_number=item.policy_number.strip(),
                effective_on=item.effective_on,
                expires_on=item.expires_on,
                limit_usd=item.limit_usd,
            )
            for item in document.coverages
        ),
    )
