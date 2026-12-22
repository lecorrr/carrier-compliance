import asyncio

from alembic import context
from sqlalchemy import Connection
from sqlalchemy.pool import NullPool

from carrier_compliance.db.engine import open_engine
from carrier_compliance.db.models import Base
from carrier_compliance.migrations import limit_waiting


def _migrate(connection: Connection) -> None:
    limit_waiting(connection)
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def _run() -> None:
    engine = open_engine(context.config.attributes["owner_url"], poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_migrate)
            await connection.commit()
    finally:
        await engine.dispose()


asyncio.run(_run())
