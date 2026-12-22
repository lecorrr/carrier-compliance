"""Operations that need the schema owner: migrations and adding a broker. A function of its
own, so the pipeline can run them without ever holding a database password."""

import asyncio
import os
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter
from sqlalchemy import insert
from sqlalchemy.pool import NullPool

from carrier_compliance import __version__
from carrier_compliance.aws.clients import AwsClients
from carrier_compliance.aws.secrets import read_secrets
from carrier_compliance.aws.telemetry import configure_logging
from carrier_compliance.core.access import Role
from carrier_compliance.core.ids import new_id
from carrier_compliance.core.tokens import TokenPrefix, issue_token
from carrier_compliance.db.engine import open_engine
from carrier_compliance.db.models import Broker, User
from carrier_compliance.migrations import upgrade
from carrier_compliance.services.accounts import INVITATION_LIFETIME


class Migrate(BaseModel):
    action: Literal["migrate"]


class CreateBroker(BaseModel):
    action: Literal["create_broker"]
    name: Annotated[str, Field(min_length=1, max_length=200)]
    admin_email: Annotated[str, Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=254)]


_REQUEST: TypeAdapter[Migrate | CreateBroker] = TypeAdapter(
    Annotated[Migrate | CreateBroker, Field(discriminator="action")]
)


def handler(event: dict[str, Any], _context: Any) -> dict[str, Any]:
    request = _REQUEST.validate_python(event)
    configure_logging(component="ops", version=__version__, stage=os.environ["CC_STAGE"])
    name = "owner_database_url"
    owner_url = read_secrets(AwsClients().ssm, os.environ["CC_SECRETS_PREFIX"], [name])[name]
    if isinstance(request, Migrate):
        return {"revision": upgrade(owner_url)}
    return asyncio.run(create_broker(owner_url, request.name, request.admin_email))


async def create_broker(owner_url: str, name: str, admin_email: str) -> dict[str, Any]:
    """Returns the first admin's invitation. It is not stored anywhere in readable form."""
    broker_id = new_id()
    invitation = issue_token(TokenPrefix.INVITATION, broker_id, new_id())
    engine = open_engine(owner_url, poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await connection.execute(insert(Broker).values(id=broker_id, name=name))
            await connection.execute(
                insert(User).values(
                    id=invitation.record_id,
                    broker_id=broker_id,
                    email=admin_email.lower(),
                    role=Role.ADMIN,
                    invitation_hash=invitation.secret_hash,
                    invitation_expires_at=datetime.now(tz=UTC) + INVITATION_LIFETIME,
                )
            )
    finally:
        await engine.dispose()
    return {"broker_id": str(broker_id), "invitation": invitation.reveal()}
