from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from carrier_compliance.core.errors import ConfigError
from carrier_compliance.db.engine import open_engine

_STATEMENT_TIMEOUT = "10s"


@dataclass(frozen=True, slots=True)
class Tenant:
    """An open transaction that can see and change one broker's rows only."""

    session: AsyncSession
    broker_id: UUID


class Database:
    def __init__(self, url: str, *, pool_size: int = 5) -> None:
        # A Lambda environment can sleep for minutes between two calls and wake up holding a
        # connection the server has closed, so each one is tested before use.
        self._engine = open_engine(
            url, pool_size=pool_size, max_overflow=0, pool_pre_ping=True, pool_recycle=240
        )
        self._sessions = async_sessionmaker(self._engine, expire_on_commit=False)
        self._role_checked = False

    @asynccontextmanager
    async def tenant(self, broker_id: UUID) -> AsyncIterator[Tenant]:
        async with self._transaction(str(broker_id)) as session:
            yield Tenant(session, broker_id)

    @asynccontextmanager
    async def across_brokers(self) -> AsyncIterator[AsyncSession]:
        """No broker is set, so tables read as empty. Only the functions that the schema
        defines for looking across brokers return anything here."""
        async with self._transaction("") as session:
            yield session

    @asynccontextmanager
    async def _transaction(self, broker_id: str) -> AsyncIterator[AsyncSession]:
        async with self._sessions.begin() as session:
            # Local to the transaction, so nothing leaks to the connection's next user.
            await session.execute(
                text(
                    "SELECT set_config('app.broker_id', :broker_id, true), "
                    "set_config('statement_timeout', :timeout, true)"
                ),
                {"broker_id": broker_id, "timeout": _STATEMENT_TIMEOUT},
            )
            if not self._role_checked:
                await self._check_role(session)
            yield session

    async def _check_role(self, session: AsyncSession) -> None:
        """Row-level security does not apply to the tables' owner or to a role that bypasses
        it. Connecting as one of them would remove the wall between brokers silently."""
        exempt = await session.scalar(
            text(
                "SELECT rolsuper OR rolbypassrls OR pg_has_role(current_user, relowner, 'MEMBER') "
                "FROM pg_roles, pg_class "
                "WHERE rolname = current_user AND pg_class.oid = 'carriers'::regclass"
            )
        )
        if exempt:
            raise ConfigError(
                "the database URL's role is exempt from row-level security; "
                "use the application role, carrier_compliance_app"
            )
        self._role_checked = True

    async def ping(self) -> None:
        async with self.across_brokers() as session:
            await session.execute(text("SELECT 1"))

    async def close(self) -> None:
        await self._engine.dispose()
