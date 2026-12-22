"""The tables as the application sees them. The migrations own the schema, with every check
constraint, policy and grant; tests/integration/test_migrations.py compares the two."""

from datetime import date, datetime
from typing import Any, ClassVar
from uuid import UUID

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    LargeBinary,
    MetaData,
    SmallInteger,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    metadata = MetaData()
    type_annotation_map: ClassVar[dict[Any, Any]] = {
        str: Text,
        bytes: LargeBinary,
        datetime: DateTime(timezone=True),
        date: Date,
    }


class Broker(Base):
    __tablename__ = "brokers"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("email", name="users_one_per_email"),
        UniqueConstraint("id", "broker_id", name="users_id_broker"),
        Index("users_of_broker", "broker_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    broker_id: Mapped[UUID] = mapped_column(ForeignKey("brokers.id", ondelete="CASCADE"))
    email: Mapped[str]
    role: Mapped[str]
    active: Mapped[bool] = mapped_column(server_default=text("true"))
    password_hash: Mapped[str | None]
    invitation_hash: Mapped[bytes | None]
    invitation_expires_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "broker_id"], ["users.id", "users.broker_id"], ondelete="CASCADE"
        ),
        Index("refresh_tokens_of_user", "user_id", "broker_id"),
        Index("refresh_tokens_of_family", "family_id"),
        Index("refresh_tokens_by_expiry", "expires_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    broker_id: Mapped[UUID]
    user_id: Mapped[UUID]
    family_id: Mapped[UUID]
    secret_hash: Mapped[bytes]
    expires_at: Mapped[datetime]
    used_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ApiKey(Base):
    __tablename__ = "api_keys"
    __table_args__ = (Index("api_keys_of_broker", "broker_id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    broker_id: Mapped[UUID] = mapped_column(ForeignKey("brokers.id", ondelete="CASCADE"))
    name: Mapped[str]
    permissions: Mapped[list[str]] = mapped_column(ARRAY(Text))
    secret_hash: Mapped[bytes]
    revoked_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class BrokerRequirements(Base):
    __tablename__ = "requirements"

    broker_id: Mapped[UUID] = mapped_column(
        ForeignKey("brokers.id", ondelete="CASCADE"), primary_key=True
    )
    auto_liability_usd: Mapped[int] = mapped_column(BigInteger)
    cargo_usd: Mapped[int] = mapped_column(BigInteger)
    expiry_notice_days: Mapped[int]
    certificate_required: Mapped[bool]
    updated_at: Mapped[datetime]


class Carrier(Base):
    __tablename__ = "carriers"
    __table_args__ = (
        UniqueConstraint("broker_id", "usdot_number", name="carriers_one_per_broker"),
        UniqueConstraint("id", "broker_id", name="carriers_id_broker"),
        Index("carriers_newest_first", "broker_id", text("id DESC")),
        Index("carriers_by_status", "broker_id", "status", text("id DESC")),
        Index("carriers_by_usdot_number", "usdot_number"),
        Index("carriers_by_check_time", "checked_at"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    broker_id: Mapped[UUID] = mapped_column(ForeignKey("brokers.id", ondelete="CASCADE"))
    usdot_number: Mapped[int]
    legal_name: Mapped[str | None]
    status: Mapped[str] = mapped_column(server_default="unchecked")
    revision: Mapped[int] = mapped_column(server_default="0")
    checked_at: Mapped[datetime | None]
    federal_as_of: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    findings: Mapped[list["CarrierFinding"]] = relationship(
        lazy="raise", viewonly=True, order_by="(CarrierFinding.code, CarrierFinding.subject)"
    )


class CarrierFinding(Base):
    __tablename__ = "carrier_findings"
    __table_args__ = (
        ForeignKeyConstraint(
            ["carrier_id", "broker_id"], ["carriers.id", "carriers.broker_id"], ondelete="CASCADE"
        ),
        Index("carrier_findings_by_code", "broker_id", "code"),
    )

    carrier_id: Mapped[UUID] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(primary_key=True)
    subject: Mapped[str] = mapped_column(primary_key=True, server_default="")
    broker_id: Mapped[UUID]
    severity: Mapped[str]
    message: Mapped[str]
    effective_on: Mapped[date | None]


class CertificateRow(Base):
    __tablename__ = "certificates"
    __table_args__ = (
        ForeignKeyConstraint(
            ["carrier_id", "broker_id"], ["carriers.id", "carriers.broker_id"], ondelete="CASCADE"
        ),
        ForeignKeyConstraint(["decided_by", "broker_id"], ["users.id", "users.broker_id"]),
        UniqueConstraint("id", "broker_id", name="certificates_id_broker"),
        Index("certificates_of_carrier", "carrier_id", "broker_id", text("id DESC")),
        Index(
            "certificates_in_use",
            "carrier_id",
            text("decided_at DESC"),
            postgresql_where=text("status = 'accepted'"),
        ),
        Index("certificates_decided_by_user", "decided_by", "broker_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    broker_id: Mapped[UUID]
    carrier_id: Mapped[UUID]
    status: Mapped[str] = mapped_column(server_default="awaiting_upload")
    file_version: Mapped[str | None]
    file_sha256: Mapped[bytes | None]
    insured_name: Mapped[str | None]
    certificate_holder: Mapped[str | None]
    issued_on: Mapped[date | None]
    issues: Mapped[list[dict[str, str]]] = mapped_column(JSONB, server_default=text("'[]'"))
    read_by: Mapped[str | None]
    decided_by: Mapped[UUID | None]
    decided_at: Mapped[datetime | None]
    decision_note: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    coverages: Mapped[list["CoverageRow"]] = relationship(
        lazy="raise", viewonly=True, order_by="CoverageRow.position"
    )


class CoverageRow(Base):
    __tablename__ = "certificate_coverages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["certificate_id", "broker_id"],
            ["certificates.id", "certificates.broker_id"],
            ondelete="CASCADE",
        ),
    )

    certificate_id: Mapped[UUID] = mapped_column(primary_key=True)
    position: Mapped[int] = mapped_column(SmallInteger, primary_key=True, autoincrement=False)
    broker_id: Mapped[UUID]
    kind: Mapped[str]
    insurer: Mapped[str]
    policy_number: Mapped[str]
    effective_on: Mapped[date]
    expires_on: Mapped[date]
    limit_usd: Mapped[int] = mapped_column(BigInteger)


class WebhookEndpoint(Base):
    __tablename__ = "webhook_endpoints"
    __table_args__ = (Index("webhook_endpoints_of_broker", "broker_id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    broker_id: Mapped[UUID] = mapped_column(ForeignKey("brokers.id", ondelete="CASCADE"))
    url: Mapped[str]
    sealed_secret: Mapped[bytes]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class OutboxEvent(Base):
    __tablename__ = "outbox_events"
    __table_args__ = (
        Index("outbox_events_of_broker", "broker_id"),
        Index("outbox_events_to_publish", "id", postgresql_where=text("published_at IS NULL")),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    broker_id: Mapped[UUID] = mapped_column(ForeignKey("brokers.id", ondelete="CASCADE"))
    type: Mapped[str]
    data: Mapped[dict[str, object]] = mapped_column(JSONB)
    correlation_id: Mapped[str]
    occurred_at: Mapped[datetime]
    claimed_until: Mapped[datetime | None]
    published_at: Mapped[datetime | None]


class AuditEvent(Base):
    __tablename__ = "audit_events"
    __table_args__ = (Index("audit_events_of_broker", "broker_id", "id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    broker_id: Mapped[UUID] = mapped_column(ForeignKey("brokers.id", ondelete="CASCADE"))
    actor_kind: Mapped[str]
    actor_id: Mapped[UUID]
    action: Mapped[str]
    subject_id: Mapped[UUID | None]
    happened_at: Mapped[datetime]
