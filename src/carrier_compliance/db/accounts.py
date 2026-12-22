from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, func, insert, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from carrier_compliance.core.access import Permission, Role
from carrier_compliance.core.errors import ConflictError
from carrier_compliance.db.models import ApiKey, RefreshToken, User
from carrier_compliance.db.session import Tenant


@dataclass(frozen=True, slots=True)
class SignInRecord:
    user_id: UUID
    broker_id: UUID
    role: Role
    password_hash: str


async def find_sign_in(session: AsyncSession, email: str) -> SignInRecord | None:
    row = (
        await session.execute(text("SELECT * FROM find_sign_in(:email)"), {"email": email})
    ).one_or_none()
    if row is None:
        return None
    return SignInRecord(row.user_id, row.broker_id, Role(row.role), row.password_hash)


async def get_user(tenant: Tenant, user_id: UUID, *, for_update: bool = False) -> User | None:
    query = select(User).where(User.id == user_id, User.broker_id == tenant.broker_id)
    return await tenant.session.scalar(query.with_for_update() if for_update else query)


async def list_users(tenant: Tenant) -> Sequence[User]:
    query = select(User).where(User.broker_id == tenant.broker_id).order_by(User.id)
    return (await tenant.session.scalars(query)).all()


async def add_invited_user(
    tenant: Tenant,
    *,
    user_id: UUID,
    email: str,
    role: Role,
    invitation_hash: bytes,
    invitation_expires_at: datetime,
) -> User:
    user = User(
        id=user_id,
        broker_id=tenant.broker_id,
        email=email,
        role=role,
        invitation_hash=invitation_hash,
        invitation_expires_at=invitation_expires_at,
    )
    tenant.session.add(user)
    try:
        await tenant.session.flush()
    except IntegrityError as error:
        if "users_one_per_email" in str(error.orig):
            raise ConflictError("this email address cannot be invited") from error
        raise
    await tenant.session.refresh(user)
    return user


async def count_active_admins(tenant: Tenant) -> int:
    query = select(func.count()).where(
        User.broker_id == tenant.broker_id, User.role == Role.ADMIN, User.active
    )
    return await tenant.session.scalar(query) or 0


async def add_refresh_token(
    tenant: Tenant,
    *,
    token_id: UUID,
    user_id: UUID,
    family_id: UUID,
    secret_hash: bytes,
    expires_at: datetime,
) -> None:
    await tenant.session.execute(
        insert(RefreshToken).values(
            id=token_id,
            broker_id=tenant.broker_id,
            user_id=user_id,
            family_id=family_id,
            secret_hash=secret_hash,
            expires_at=expires_at,
        )
    )


async def get_refresh_token(tenant: Tenant, token_id: UUID) -> RefreshToken | None:
    query = (
        select(RefreshToken)
        .where(RefreshToken.id == token_id, RefreshToken.broker_id == tenant.broker_id)
        .with_for_update()
    )
    return await tenant.session.scalar(query)


async def end_family(tenant: Tenant, family_id: UUID) -> None:
    await tenant.session.execute(
        delete(RefreshToken).where(
            RefreshToken.family_id == family_id, RefreshToken.broker_id == tenant.broker_id
        )
    )


async def end_sessions(tenant: Tenant, user_id: UUID) -> None:
    await tenant.session.execute(
        delete(RefreshToken).where(
            RefreshToken.user_id == user_id, RefreshToken.broker_id == tenant.broker_id
        )
    )


async def add_api_key(
    tenant: Tenant,
    *,
    key_id: UUID,
    name: str,
    permissions: frozenset[Permission],
    secret_hash: bytes,
) -> ApiKey:
    key = ApiKey(
        id=key_id,
        broker_id=tenant.broker_id,
        name=name,
        permissions=sorted(permissions),
        secret_hash=secret_hash,
    )
    tenant.session.add(key)
    await tenant.session.flush()
    await tenant.session.refresh(key)
    return key


async def get_api_key(tenant: Tenant, key_id: UUID) -> ApiKey | None:
    query = select(ApiKey).where(
        ApiKey.id == key_id, ApiKey.broker_id == tenant.broker_id, ApiKey.revoked_at.is_(None)
    )
    return await tenant.session.scalar(query)


async def list_api_keys(tenant: Tenant) -> Sequence[ApiKey]:
    query = (
        select(ApiKey)
        .where(ApiKey.broker_id == tenant.broker_id, ApiKey.revoked_at.is_(None))
        .order_by(ApiKey.id)
    )
    return (await tenant.session.scalars(query)).all()


async def revoke_api_key(tenant: Tenant, key_id: UUID, now: datetime) -> bool:
    result = await tenant.session.execute(
        update(ApiKey)
        .where(
            ApiKey.id == key_id, ApiKey.broker_id == tenant.broker_id, ApiKey.revoked_at.is_(None)
        )
        .values(revoked_at=now)
        .returning(ApiKey.id)
    )
    return result.first() is not None
