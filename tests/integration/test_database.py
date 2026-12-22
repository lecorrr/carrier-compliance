"""What the database guarantees by itself, whatever the application does."""

import asyncio
import os
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import asyncpg
import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import Connection, text
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from carrier_compliance.core.errors import ConfigError
from carrier_compliance.core.events import DomainEvent, EventType
from carrier_compliance.core.ids import new_id
from carrier_compliance.db.carriers import add_carrier, list_carriers
from carrier_compliance.db.events import add_to_outbox, claim_outbox, mark_published
from carrier_compliance.db.models import Base
from carrier_compliance.db.session import Database, Tenant
from carrier_compliance.entrypoints.ops import create_broker
from carrier_compliance.migrations import alembic_config, upgrade
from tests.integration.conftest import DatabaseUrls
from tests.support.api import Client

pytestmark = pytest.mark.integration


@pytest.fixture
async def owner(database_urls: DatabaseUrls) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(database_urls.owner, poolclass=NullPool)
    yield engine
    await engine.dispose()


@pytest.fixture
async def database(database_urls: DatabaseUrls) -> AsyncIterator[Database]:
    database = Database(database_urls.app)
    yield database
    await database.close()


async def broker(urls: DatabaseUrls) -> UUID:
    created = await create_broker(urls.owner, "Test", f"{new_id().hex}@example.com")
    return UUID(created["broker_id"])


async def test_the_models_and_the_migrations_describe_the_same_schema(owner: AsyncEngine) -> None:
    def differences(connection: Connection) -> Any:
        return compare_metadata(MigrationContext.configure(connection), Base.metadata)

    async with owner.connect() as connection:
        assert await connection.run_sync(differences) == []


async def test_the_schema_can_be_taken_down_and_built_again(database_urls: DatabaseUrls) -> None:
    config = alembic_config(database_urls.owner)
    await asyncio.to_thread(command.downgrade, config, "base")
    assert await asyncio.to_thread(upgrade, database_urls.owner) == "0001"


async def test_going_back_a_version_leaves_a_newer_schema_alone(
    owner: AsyncEngine, database_urls: DatabaseUrls
) -> None:
    async def set_revision(revision: str) -> None:
        async with owner.begin() as connection:
            await connection.execute(
                text("UPDATE alembic_version SET version_num = :revision"), {"revision": revision}
            )

    await set_revision("0099")
    try:
        assert await asyncio.to_thread(upgrade, database_urls.owner) == "0099"
    finally:
        await set_revision("0001")
    assert await asyncio.to_thread(upgrade, database_urls.owner) == "0001"


async def test_every_table_of_a_broker_is_behind_row_level_security(owner: AsyncEngine) -> None:
    async with owner.connect() as connection:
        rows = await connection.execute(
            text(
                "SELECT relname, relrowsecurity FROM pg_class "
                "WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'"
            )
        )
        protected = {row.relname: row.relrowsecurity for row in rows}
    assert protected.pop("alembic_version") is False
    assert set(protected) == set(Base.metadata.tables)
    assert all(protected.values())


async def test_a_query_without_a_where_clause_still_sees_one_broker(
    database: Database, database_urls: DatabaseUrls
) -> None:
    mine, theirs = await broker(database_urls), await broker(database_urls)
    for broker_id in (mine, theirs):
        async with database.tenant(broker_id) as tenant:
            await add_carrier(tenant, 99_000_001)
    everything = text("SELECT broker_id FROM carriers")
    async with database.tenant(mine) as tenant:
        assert set(await tenant.session.scalars(everything)) == {mine}
        changed = await tenant.session.execute(
            text("UPDATE carriers SET legal_name = 'x' RETURNING broker_id")
        )
        assert {row.broker_id for row in changed} == {mine}
    async with database.across_brokers() as session:
        assert list(await session.scalars(everything)) == []


async def test_a_row_cannot_be_written_for_another_broker(
    database: Database, database_urls: DatabaseUrls
) -> None:
    mine, theirs = await broker(database_urls), await broker(database_urls)
    with pytest.raises(ProgrammingError, match="row-level security policy"):
        async with database.tenant(mine) as tenant:
            await add_carrier(Tenant(tenant.session, theirs), 99_000_001)


async def test_a_certificate_cannot_point_at_another_brokers_carrier(
    database: Database, database_urls: DatabaseUrls
) -> None:
    mine, theirs = await broker(database_urls), await broker(database_urls)
    async with database.tenant(theirs) as tenant:
        carrier, _ = await add_carrier(tenant, 99_000_001)
    with pytest.raises(IntegrityError, match="certificates_carrier_id_broker_id_fkey"):
        async with database.tenant(mine) as tenant:
            await tenant.session.execute(
                text("INSERT INTO certificates (id, broker_id, carrier_id) VALUES (:i, :b, :c)"),
                {"i": new_id(), "b": mine, "c": carrier.id},
            )


async def test_the_owner_is_refused_as_the_applications_role(database_urls: DatabaseUrls) -> None:
    database = Database(database_urls.owner)
    with pytest.raises(ConfigError, match="exempt from row-level security"):
        await database.ping()
    await database.close()


async def test_the_application_cannot_change_the_schema_or_rewrite_history(
    database: Database, database_urls: DatabaseUrls
) -> None:
    broker_id = await broker(database_urls)
    for statement in (
        "CREATE TABLE extra (id int)",
        "ALTER TABLE carriers DISABLE ROW LEVEL SECURITY",
        "DELETE FROM audit_events",
        "UPDATE outbox_events SET data = '{}'",
        "SELECT * FROM outbox_events",
    ):
        with pytest.raises(ProgrammingError, match=r"permission denied|must be owner"):
            async with database.tenant(broker_id) as tenant:
                await tenant.session.execute(text(statement))


INSERT_CARRIER = (
    "INSERT INTO carriers (id, broker_id, usdot_number, status, checked_at) "
    "VALUES (gen_random_uuid(), :broker, :number, :status, :checked)"
)


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"number": 0}, "carriers_usdot_number_range"),
        ({"status": "fine", "checked": datetime.now(tz=UTC)}, "carriers_status_known"),
        ({"status": "clear"}, "carriers_unchecked_until_first_check"),
        ({"checked": datetime.now(tz=UTC)}, "carriers_unchecked_until_first_check"),
    ],
)
async def test_carrier_rules(
    database: Database, database_urls: DatabaseUrls, changes: dict[str, Any], constraint: str
) -> None:
    broker_id = await broker(database_urls)
    values = {"broker": broker_id, "number": 1, "status": "unchecked", "checked": None, **changes}
    with pytest.raises(IntegrityError, match=constraint):
        async with database.tenant(broker_id) as tenant:
            await tenant.session.execute(text(INSERT_CARRIER), values)


INSERT_COVERAGE = (
    "INSERT INTO certificate_coverages (certificate_id, position, broker_id, kind, insurer, "
    "policy_number, effective_on, expires_on, limit_usd) "
    "VALUES (:certificate, 0, :broker, :kind, 'I', 'P', '2026-01-01', :expires, :limit)"
)


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ({"kind": "life"}, "certificate_coverages_kind_known"),
        ({"limit": 0}, "certificate_coverages_limit_positive"),
        ({"expires": date(2026, 1, 1)}, "certificate_coverages_period"),
    ],
)
async def test_coverage_rules(
    database: Database, database_urls: DatabaseUrls, changes: dict[str, Any], constraint: str
) -> None:
    broker_id = await broker(database_urls)
    certificate_id = new_id()
    values = {
        "certificate": certificate_id,
        "broker": broker_id,
        "kind": "cargo",
        "expires": date(2027, 1, 1),
        "limit": 1,
        **changes,
    }
    with pytest.raises(IntegrityError, match=constraint):
        async with database.tenant(broker_id) as tenant:
            carrier, _ = await add_carrier(tenant, 99_000_001)
            await tenant.session.execute(
                text("INSERT INTO certificates (id, broker_id, carrier_id) VALUES (:i, :b, :c)"),
                {"i": certificate_id, "b": broker_id, "c": carrier.id},
            )
            await tenant.session.execute(text(INSERT_COVERAGE), values)


def event(broker_id: UUID) -> DomainEvent:
    return DomainEvent(
        id=new_id(),
        broker_id=broker_id,
        type=EventType.CERTIFICATE_PROCESSED,
        occurred_at=datetime.now(tz=UTC),
        correlation_id="c",
        data={
            "certificate_id": "1",
            "carrier_id": "2",
            "usdot_number": 3,
            "status": "accepted",
            "issues": [],
        },
    )


async def drain_outbox(database: Database) -> None:
    async with database.across_brokers() as session:
        while events := await claim_outbox(session, limit=100, lease_s=60):
            await mark_published(session, [item.id for item in events])


async def test_two_publishers_never_take_the_same_event(
    database: Database, database_urls: DatabaseUrls
) -> None:
    await drain_outbox(database)
    broker_id = await broker(database_urls)
    async with database.tenant(broker_id) as tenant:
        for _ in range(20):
            await add_to_outbox(tenant, event(broker_id))

    async def claim() -> list[UUID]:
        async with database.across_brokers() as session:
            taken = await claim_outbox(session, limit=5, lease_s=60)
            await asyncio.sleep(0.05)  # both transactions are open at the same time
            return [item.id for item in taken]

    batches = await asyncio.gather(*(claim() for _ in range(4)))
    taken = [item for batch in batches for item in batch]
    assert len(taken) == len(set(taken)) == 20


async def test_a_claim_that_was_not_finished_is_taken_over(
    database: Database, database_urls: DatabaseUrls
) -> None:
    await drain_outbox(database)
    broker_id = await broker(database_urls)
    waiting = event(broker_id)
    async with database.tenant(broker_id) as tenant:
        await add_to_outbox(tenant, waiting)
    async with database.across_brokers() as session:
        assert [item.id for item in await claim_outbox(session, limit=5, lease_s=0)] == [waiting.id]
    async with database.across_brokers() as session:
        assert await claim_outbox(session, limit=5, lease_s=60) == [waiting]
    async with database.across_brokers() as session:
        assert await claim_outbox(session, limit=5, lease_s=60) == []


async def test_an_event_is_saved_only_with_the_change_it_announces(
    database: Database, database_urls: DatabaseUrls
) -> None:
    await drain_outbox(database)
    broker_id = await broker(database_urls)
    with pytest.raises(RuntimeError, match="after the event"):
        async with database.tenant(broker_id) as tenant:
            await add_to_outbox(tenant, event(broker_id))
            raise RuntimeError("something failed after the event was written")
    async with database.across_brokers() as session:
        assert await claim_outbox(session, limit=5, lease_s=60) == []


@pytest.fixture
async def newer_schema(owner: AsyncEngine) -> AsyncIterator[None]:
    """The migration of a next version, which knows one more type of event."""
    drop = "ALTER TABLE outbox_events DROP CONSTRAINT outbox_events_type_known"
    add = "ALTER TABLE outbox_events ADD CONSTRAINT outbox_events_type_known CHECK (type IN ({}))"
    known = [f"'{item}'" for item in EventType]
    async with owner.begin() as connection:
        await connection.execute(text(drop))
        await connection.execute(text(add.format(", ".join([*known, "'carrier.renamed'"]))))
    yield
    async with owner.begin() as connection:
        await connection.execute(text("DELETE FROM outbox_events WHERE type = 'carrier.renamed'"))
        await connection.execute(text(drop))
        await connection.execute(text(add.format(", ".join(known))))


async def test_the_publisher_passes_on_a_type_it_does_not_know(
    newer_schema: None, database: Database, database_urls: DatabaseUrls
) -> None:
    """While a release is under way, the old version may pick up an event of the new one. If it
    stumbled there, no broker would hear anything any more."""
    await drain_outbox(database)
    broker_id = await broker(database_urls)
    async with database.tenant(broker_id) as tenant:
        await add_to_outbox(tenant, replace(event(broker_id), type="carrier.renamed"))
    async with database.across_brokers() as session:
        (claimed,) = await claim_outbox(session, limit=5, lease_s=60)
    assert claimed.body()["type"] == "carrier.renamed"


async def test_an_event_of_no_known_type_is_not_saved(
    database: Database, database_urls: DatabaseUrls
) -> None:
    broker_id = await broker(database_urls)
    for known in EventType:
        async with database.tenant(broker_id) as tenant:
            await add_to_outbox(tenant, replace(event(broker_id), type=known))
    with pytest.raises(IntegrityError, match="outbox_events_type_known"):
        async with database.tenant(broker_id) as tenant:
            await add_to_outbox(tenant, replace(event(broker_id), type="carrier.typo"))


async def test_a_database_that_takes_no_connections_is_not_an_error_of_ours(
    admin: Client, database_urls: DatabaseUrls
) -> None:
    app = make_url(database_urls.app).username
    server = await asyncpg.connect(os.environ["TEST_DATABASE_ADMIN_URL"])
    try:
        await server.execute(f"ALTER ROLE {app} CONNECTION LIMIT 0")
        await server.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE usename = $1", app
        )
        refused = await admin.send("GET", "/v1/carriers")
        assert (refused.status_code, refused.json()["code"]) == (503, "try_again")
        assert refused.headers["retry-after"] == "5"
    finally:
        await server.execute(f"ALTER ROLE {app} CONNECTION LIMIT -1")
        await server.close()
    assert (await admin.send("GET", "/v1/carriers")).status_code == 200


async def test_a_statement_cannot_run_for_long(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("carrier_compliance.db.session._STATEMENT_TIMEOUT", "50ms")
    with pytest.raises(Exception, match="statement timeout"):
        async with database.across_brokers() as session:
            await session.execute(text("SELECT pg_sleep(5)"))


async def test_listing_carriers_takes_a_fixed_number_of_queries(
    database: Database, database_urls: DatabaseUrls
) -> None:

    broker_id = await broker(database_urls)
    async with database.tenant(broker_id) as tenant:
        for number in range(1, 31):
            await add_carrier(tenant, number)
    statements: list[str] = []
    engine = database._engine.sync_engine
    sqlalchemy_event.listen(
        engine, "before_cursor_execute", lambda *arguments: statements.append(arguments[2])
    )
    async with database.tenant(broker_id) as tenant:
        found = await list_carriers(tenant, status=None, finding=None, before=None, limit=30)
    assert len(found) == 30
    assert len(statements) == 3  # the settings, the carriers, all their findings
