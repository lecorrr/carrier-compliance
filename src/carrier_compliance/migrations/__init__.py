"""Runs Alembic from code, because migrations run inside the operations function on AWS."""

import asyncio
import logging
from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection
from sqlalchemy.pool import NullPool

from carrier_compliance.db.engine import open_engine

logger = logging.getLogger(__name__)


def alembic_config(owner_url: str) -> Config:
    config = Config()
    config.set_main_option("script_location", str(Path(__file__).parent))
    config.attributes["owner_url"] = owner_url
    return config


def upgrade(owner_url: str) -> str | None:
    """Applies the migrations and returns the revision the database is at.

    A database that a newer version has migrated is left as it is. That is what going back to
    the previous version looks like, and each version has to work with the next one's schema.
    """
    config = alembic_config(owner_url)
    current = asyncio.run(_current_revision(owner_url))
    known = {script.revision for script in ScriptDirectory.from_config(config).walk_revisions()}
    if current is not None and current not in known:
        logger.warning("the database is ahead of this version", extra={"revision": current})
        return current
    command.upgrade(config, "head")
    return asyncio.run(_current_revision(owner_url))


def limit_waiting(connection: Connection) -> None:
    """A statement waiting for a lock holds up every request that comes after it. Better to fail
    and try again at a quieter moment."""
    connection.exec_driver_sql("SET lock_timeout = '10s'")


async def _current_revision(owner_url: str) -> str | None:
    def read(connection: Connection) -> str | None:
        limit_waiting(connection)
        return MigrationContext.configure(connection).get_current_revision()

    engine = open_engine(owner_url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            return await connection.run_sync(read)
    finally:
        await engine.dispose()
