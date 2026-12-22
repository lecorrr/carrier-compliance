"""What other systems are told. The payload is a public contract: fields are added, never
renamed or removed."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TypedDict
from uuid import UUID

from carrier_compliance.core.model import Finding

SOURCE = "carrier-compliance"


class EventType(StrEnum):
    CARRIER_COMPLIANCE_CHANGED = "carrier.compliance_changed"
    CERTIFICATE_PROCESSED = "certificate.processed"


class FindingPayload(TypedDict):
    code: str
    severity: str
    subject: str
    message: str
    effective_on: str | None


class CarrierPayload(TypedDict):
    carrier_id: str
    usdot_number: int
    legal_name: str | None
    status: str
    previous_status: str
    revision: int
    checked_at: str
    findings: list[FindingPayload]


class CertificatePayload(TypedDict):
    certificate_id: str
    carrier_id: str
    usdot_number: int
    status: str
    issues: list[dict[str, str]]


type EventData = CarrierPayload | CertificatePayload


@dataclass(frozen=True, slots=True)
class DomainEvent:
    id: UUID
    broker_id: UUID
    # Text, because what is passed on may be of a kind that only a newer version knows.
    type: str
    occurred_at: datetime
    correlation_id: str
    data: EventData

    def body(self) -> dict[str, object]:
        """What the receiver gets. The broker id is left out: it is the receiver's own."""
        return {
            "id": str(self.id),
            "type": str(self.type),
            "occurred_at": self.occurred_at.isoformat(),
            "data": self.data,
        }


def finding_payload(finding: Finding) -> FindingPayload:
    return {
        "code": finding.code,
        "severity": finding.severity.value,
        "subject": finding.subject,
        "message": finding.message,
        "effective_on": finding.effective_on.isoformat() if finding.effective_on else None,
    }
