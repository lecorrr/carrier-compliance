"""What has to exist in PostgreSQL before the first migration can run."""

import asyncpg

APP_ROLE = "carrier_compliance_app"


async def set_login(connection: asyncpg.Connection, role: str, password: str) -> None:
    """Creates the role, or gives it a new password. A role made this way has no rights of its
    own: the migrations grant what it needs, and row-level security applies to it."""
    if not password.isalnum() or not role.replace("_", "").isalnum():
        raise ValueError("a role or password with quotes cannot be put into this statement")
    known = await connection.fetchval("SELECT 1 FROM pg_roles WHERE rolname = $1", role)
    verb = "ALTER" if known else "CREATE"
    await connection.execute(f"{verb} ROLE {role} LOGIN PASSWORD '{password}'")
