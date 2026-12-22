from datetime import date, datetime
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    HttpUrl,
    SecretStr,
    model_validator,
)

from carrier_compliance.aws.documents import UploadForm
from carrier_compliance.aws.table import DeliveryState
from carrier_compliance.core.access import Permission, Role
from carrier_compliance.core.model import (
    Certificate,
    CertificateStatus,
    ComplianceStatus,
    Coverage,
    CoverageKind,
    Severity,
)
from carrier_compliance.security.passwords import MAX_LENGTH, MIN_LENGTH

type Dollars = Annotated[int, Field(ge=0, le=1_000_000_000, description="Whole US dollars")]
type Password = Annotated[SecretStr, Field(min_length=MIN_LENGTH, max_length=MAX_LENGTH)]
type Name = Annotated[str, Field(min_length=1, max_length=200)]
type Email = Annotated[str, Field(max_length=254, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")]


class _In(BaseModel):
    """Unknown fields are refused, so a misspelt one is an error and not a silent default."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class SignInIn(_In):
    email: Annotated[str, Field(min_length=3, max_length=254)]
    password: Annotated[SecretStr, Field(min_length=1, max_length=MAX_LENGTH)]


class RefreshIn(_In):
    refresh_token: Annotated[str, Field(max_length=200)]


class AcceptInvitationIn(_In):
    invitation: Annotated[str, Field(max_length=200)]
    password: Password


class TokensOut(_Out):
    access_token: str
    refresh_token: str
    expires_in_s: int
    token_type: Literal["bearer"] = "bearer"  # noqa: S105 - the scheme's name


class PrincipalOut(_Out):
    kind: str
    id: UUID
    broker_id: UUID
    permissions: list[Permission]


class InviteIn(_In):
    email: Email
    role: Role


class ChangeUserIn(_In):
    role: Role | None = None
    active: bool | None = None

    @model_validator(mode="after")
    def _something_changes(self) -> Self:
        if self.role is None and self.active is None:
            raise ValueError("give a role, active or both")
        return self


class UserOut(_Out):
    id: UUID
    email: str
    role: Role
    active: bool
    created_at: datetime


class InvitedUserOut(UserOut):
    invitation: str = Field(description="Shown once. Valid for three days")


class ApiKeyIn(_In):
    name: Annotated[str, Field(min_length=1, max_length=100)]
    permissions: Annotated[set[Permission], Field(min_length=1)]


class ApiKeyOut(_Out):
    id: UUID
    name: str
    permissions: list[Permission]
    created_at: datetime


class NewApiKeyOut(ApiKeyOut):
    key: str = Field(description="Shown once")


class RequirementsModel(_In):
    model_config = ConfigDict(from_attributes=True)

    auto_liability_usd: Dollars
    cargo_usd: Dollars
    expiry_notice_days: Annotated[int, Field(ge=0, le=180)]
    certificate_required: bool


class AddCarrierIn(_In):
    usdot_number: Annotated[int, Field(ge=1, le=99_999_999)]


class FindingOut(_Out):
    code: str
    severity: Severity
    subject: str
    message: str
    effective_on: date | None


class CarrierOut(_Out):
    id: UUID
    usdot_number: int
    legal_name: str | None
    status: ComplianceStatus
    revision: int
    findings: list[FindingOut]
    checked_at: datetime | None
    federal_as_of: datetime | None = Field(description="When the federal record was read")
    created_at: datetime


class CarrierPage(BaseModel):
    items: list[CarrierOut]
    next_before: UUID | None = Field(description="Pass as `before` to get the next page")


class CheckOut(_Out):
    checked_at: datetime
    status: ComplianceStatus
    findings: list[FindingOut]
    federal_as_of: datetime


class CoverageModel(_In):
    model_config = ConfigDict(from_attributes=True)

    kind: CoverageKind
    insurer: Name
    policy_number: Annotated[str, Field(min_length=1, max_length=100)]
    effective_on: date
    expires_on: date
    limit_usd: Annotated[int, Field(gt=0, le=1_000_000_000)]

    @model_validator(mode="after")
    def _ends_after_it_starts(self) -> Self:
        if self.expires_on <= self.effective_on:
            raise ValueError("expires_on must be after effective_on")
        return self


class CertificateIn(_In):
    insured_name: Name
    certificate_holder: Name | None = None
    issued_on: date | None = None
    coverages: Annotated[list[CoverageModel], Field(min_length=1, max_length=20)]

    def to_domain(self) -> Certificate:
        return Certificate(
            insured_name=self.insured_name,
            certificate_holder=self.certificate_holder,
            issued_on=self.issued_on,
            coverages=tuple(Coverage(**item.model_dump()) for item in self.coverages),
        )


class AcceptCertificateIn(_In):
    corrected: CertificateIn | None = Field(
        default=None, description="Replaces every value that was read"
    )
    note: Annotated[str, Field(max_length=1000)] | None = None


class RejectCertificateIn(_In):
    note: Annotated[str, Field(min_length=1, max_length=1000)]


class IssueOut(_Out):
    field: str
    problem: str


class CertificateOut(_Out):
    id: UUID
    carrier_id: UUID
    status: CertificateStatus
    insured_name: str | None
    certificate_holder: str | None
    issued_on: date | None
    coverages: list[CoverageModel]
    issues: list[IssueOut]
    read_by: str | None
    decided_by: UUID | None = Field(description="Empty when the rules accepted it by themselves")
    decided_at: datetime | None
    decision_note: str | None
    created_at: datetime


class UploadOut(BaseModel):
    certificate_id: UUID
    url: str = Field(description="POST multipart/form-data here, not to this API")
    fields: dict[str, str] = Field(description="Form fields to send before the field `file`")
    max_bytes: int
    expires_in_s: int

    @classmethod
    def of(cls, certificate_id: UUID, form: UploadForm) -> "UploadOut":
        return cls(
            certificate_id=certificate_id,
            url=form.url,
            fields=form.fields,
            max_bytes=form.max_bytes,
            expires_in_s=form.expires_in_s,
        )


class WebhookIn(_In):
    url: HttpUrl


class WebhookOut(_Out):
    id: UUID
    url: str
    created_at: datetime


class NewWebhookOut(WebhookOut):
    signing_secret: str = Field(description="Shown once")


class DeliveryOut(_Out):
    event_id: UUID
    event_type: str
    state: DeliveryState
    attempts: int
    last_result: str
    updated_at: datetime


class HealthOut(BaseModel):
    status: Literal["ok", "failing"]
    version: str
    checks: dict[str, Literal["ok", "failing"]] = {}
