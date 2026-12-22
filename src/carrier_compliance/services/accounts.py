import asyncio
import hashlib
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from carrier_compliance.aws.table import RateLimiter
from carrier_compliance.core.access import (
    API_KEY_PERMISSIONS,
    ActorKind,
    Permission,
    Principal,
    Role,
)
from carrier_compliance.core.errors import AuthenticationError, ConflictError, NotFoundError
from carrier_compliance.core.ids import new_id
from carrier_compliance.core.tokens import TokenPrefix, issue_token, parse_token
from carrier_compliance.db import accounts as queries
from carrier_compliance.db.events import add_audit_event
from carrier_compliance.db.models import ApiKey, User
from carrier_compliance.db.session import Database, Tenant
from carrier_compliance.security.access_tokens import LIFETIME, AccessTokens
from carrier_compliance.security.passwords import hash_password, verify_password

SESSION_LIFETIME = timedelta(days=30)
INVITATION_LIFETIME = timedelta(days=3)

_SIGN_IN_WINDOW = timedelta(minutes=15)
_ATTEMPTS_PER_EMAIL = 10
_ATTEMPTS_PER_ADDRESS = 50

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class TokenPair:
    access_token: str
    refresh_token: str
    expires_in_s: int


class SessionService:
    """Signing in and staying signed in."""

    def __init__(
        self,
        *,
        database: Database,
        tokens: AccessTokens,
        limiter: RateLimiter,
        clock: Callable[[], datetime],
    ) -> None:
        self._database = database
        self._tokens = tokens
        self._limiter = limiter
        self._clock = clock

    async def sign_in(self, email: str, password: str, *, source_ip: str) -> TokenPair:
        email = email.strip().lower()
        await self._limiter.hit(
            "sign-in-address", source_ip, limit=_ATTEMPTS_PER_ADDRESS, window=_SIGN_IN_WINDOW
        )
        await self._limiter.hit(
            "sign-in-email", _digest(email), limit=_ATTEMPTS_PER_EMAIL, window=_SIGN_IN_WINDOW
        )
        async with self._database.across_brokers() as session:
            record = await queries.find_sign_in(session, email)
        # Argon2 is slow on purpose and would hold up the event loop.
        correct = await asyncio.to_thread(
            verify_password, password, record.password_hash if record else None
        )
        if record is None or not correct:
            logger.warning("sign-in refused", extra={"email_digest": _digest(email)[:12]})
            raise AuthenticationError("the email address or the password is wrong")
        async with self._database.tenant(record.broker_id) as tenant:
            pair = await self._issue(tenant, record.user_id, record.role, family_id=new_id())
            await add_audit_event(
                tenant,
                _as_principal(record.user_id, record.broker_id),
                "session.started",
                now=self._clock(),
                subject_id=record.user_id,
            )
        return pair

    async def refresh(self, refresh_token: str) -> TokenPair:
        """Each refresh token works once. One that comes back a second time was copied, so
        everything that grew from the same sign-in stops working."""
        token = parse_token(TokenPrefix.REFRESH, refresh_token)
        if token is None:
            raise AuthenticationError("the refresh token is not valid")
        reused = False
        async with self._database.tenant(token.broker_id) as tenant:
            row = await queries.get_refresh_token(tenant, token.record_id)
            if row is None or not token.matches(row.secret_hash):
                raise AuthenticationError("the refresh token is not valid")
            if row.used_at is not None:
                await queries.end_family(tenant, row.family_id)
                reused = True
            elif row.expires_at > self._clock():
                user = await queries.get_user(tenant, row.user_id)
                if user is not None and user.active:
                    row.used_at = self._clock()
                    return await self._issue(
                        tenant, user.id, Role(user.role), family_id=row.family_id
                    )
        if reused:
            logger.warning(
                "refresh token used twice, session ended",
                extra={"family_id": str(row.family_id)},
            )
        raise AuthenticationError("the refresh token is not valid")

    async def sign_out(self, refresh_token: str) -> None:
        token = parse_token(TokenPrefix.REFRESH, refresh_token)
        if token is None:
            return
        async with self._database.tenant(token.broker_id) as tenant:
            row = await queries.get_refresh_token(tenant, token.record_id)
            if row is not None and token.matches(row.secret_hash):
                await queries.end_family(tenant, row.family_id)

    async def accept_invitation(self, invitation: str, password: str) -> None:
        token = parse_token(TokenPrefix.INVITATION, invitation)
        if token is None:
            raise AuthenticationError("the invitation is not valid")
        async with self._database.tenant(token.broker_id) as tenant:
            user = await queries.get_user(tenant, token.record_id, for_update=True)
            if (
                user is None
                or not user.active
                or user.invitation_hash is None
                or user.invitation_expires_at is None
                or user.invitation_expires_at <= self._clock()
                or not token.matches(user.invitation_hash)
            ):
                raise AuthenticationError("the invitation is not valid")
            user.password_hash = await asyncio.to_thread(hash_password, password, email=user.email)
            user.invitation_hash = None
            user.invitation_expires_at = None
            await queries.end_sessions(tenant, user.id)
            await add_audit_event(
                tenant,
                _as_principal(user.id, user.broker_id),
                "invitation.accepted",
                now=self._clock(),
                subject_id=user.id,
            )

    async def _issue(
        self, tenant: Tenant, user_id: UUID, role: Role, *, family_id: UUID
    ) -> TokenPair:
        refresh = issue_token(TokenPrefix.REFRESH, tenant.broker_id, new_id())
        await queries.add_refresh_token(
            tenant,
            token_id=refresh.record_id,
            user_id=user_id,
            family_id=family_id,
            secret_hash=refresh.secret_hash,
            expires_at=self._clock() + SESSION_LIFETIME,
        )
        access = self._tokens.issue(user_id=user_id, broker_id=tenant.broker_id, role=role)
        return TokenPair(access, refresh.reveal(), int(LIFETIME.total_seconds()))


class AccountService:
    """Who may use the API: people and machines."""

    def __init__(
        self, *, database: Database, tokens: AccessTokens, clock: Callable[[], datetime]
    ) -> None:
        self._database = database
        self._tokens = tokens
        self._clock = clock

    async def authenticate(self, credential: str) -> Principal:
        if not credential.startswith(f"{TokenPrefix.API_KEY}_"):
            return self._tokens.verify(credential)
        token = parse_token(TokenPrefix.API_KEY, credential)
        if token is None:
            raise AuthenticationError("the API key is not valid")
        async with self._database.tenant(token.broker_id) as tenant:
            key = await queries.get_api_key(tenant, token.record_id)
        if key is None or not token.matches(key.secret_hash):
            raise AuthenticationError("the API key is not valid")
        return Principal(
            kind=ActorKind.API_KEY,
            id=key.id,
            broker_id=key.broker_id,
            permissions=frozenset(map(Permission, key.permissions)),
        )

    async def list_users(self, principal: Principal) -> Sequence[User]:
        async with self._database.tenant(principal.broker_id) as tenant:
            return await queries.list_users(tenant)

    async def invite(self, principal: Principal, email: str, role: Role) -> tuple[User, str]:
        """Returns the user and the invitation. The person picks their own password with it."""
        invitation = issue_token(TokenPrefix.INVITATION, principal.broker_id, new_id())
        async with self._database.tenant(principal.broker_id) as tenant:
            user = await queries.add_invited_user(
                tenant,
                user_id=invitation.record_id,
                email=email.strip().lower(),
                role=role,
                invitation_hash=invitation.secret_hash,
                invitation_expires_at=self._clock() + INVITATION_LIFETIME,
            )
            await add_audit_event(
                tenant, principal, "user.invited", now=self._clock(), subject_id=user.id
            )
        return user, invitation.reveal()

    async def change_user(
        self, principal: Principal, user_id: UUID, *, role: Role | None, active: bool | None
    ) -> User:
        async with self._database.tenant(principal.broker_id) as tenant:
            user = await queries.get_user(tenant, user_id, for_update=True)
            if user is None:
                raise NotFoundError("no such user")
            user.role = role or user.role
            user.active = user.active if active is None else active
            await tenant.session.flush()
            if await queries.count_active_admins(tenant) == 0:
                raise ConflictError("a broker needs at least one active admin")
            # The next access token has to be asked for with the new rights.
            await queries.end_sessions(tenant, user.id)
            await add_audit_event(
                tenant, principal, "user.changed", now=self._clock(), subject_id=user.id
            )
        return user

    async def create_api_key(
        self, principal: Principal, name: str, permissions: frozenset[Permission]
    ) -> tuple[ApiKey, str]:
        if not permissions <= API_KEY_PERMISSIONS:
            raise ConflictError("an API key cannot have all of these permissions")
        token = issue_token(TokenPrefix.API_KEY, principal.broker_id, new_id())
        async with self._database.tenant(principal.broker_id) as tenant:
            key = await queries.add_api_key(
                tenant,
                key_id=token.record_id,
                name=name,
                permissions=permissions,
                secret_hash=token.secret_hash,
            )
            await add_audit_event(
                tenant, principal, "api_key.created", now=self._clock(), subject_id=key.id
            )
        return key, token.reveal()

    async def list_api_keys(self, principal: Principal) -> Sequence[ApiKey]:
        async with self._database.tenant(principal.broker_id) as tenant:
            return await queries.list_api_keys(tenant)

    async def revoke_api_key(self, principal: Principal, key_id: UUID) -> None:
        async with self._database.tenant(principal.broker_id) as tenant:
            if not await queries.revoke_api_key(tenant, key_id, self._clock()):
                raise NotFoundError("no such API key")
            await add_audit_event(
                tenant, principal, "api_key.revoked", now=self._clock(), subject_id=key_id
            )


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _as_principal(user_id: UUID, broker_id: UUID) -> Principal:
    return Principal(ActorKind.USER, user_id, broker_id, frozenset())
