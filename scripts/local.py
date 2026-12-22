"""Runs the whole system on this machine: the AWS emulator, a stand-in for the federal data
portal, and the real CDK stacks deployed to the emulator.

    python -m scripts.local up         start everything and deploy (safe to repeat)
    python -m scripts.local services   start only the emulator, for the tests
    python -m scripts.local down       stop the emulator and the stand-in
    python -m scripts.local status     what runs, and where
"""

import argparse
import asyncio
import base64
import json
import os
import secrets
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from importlib.metadata import version
from pathlib import Path
from typing import Any

import asyncpg
import boto3
import httpx
from sqlalchemy.engine import URL, make_url

from scripts.database import APP_ROLE, set_login
from scripts.deploy import ROOT, cdk, deploy, run
from scripts.stack import Stack

STATE = ROOT / ".local"
EMULATOR_PORT = 4566
FEDERAL_PORT = 8099
DATABASE = "carrier_compliance"
OWNER_ROLE = "carrier_compliance_owner"
# By name, with a part of the command line that tells them from other programs.
PROCESSES = {"emulator": "ministack", "federal-stub": "federal_stub"}


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    commands = {"up": up, "services": start_emulator, "down": down, "status": status}
    parser.add_argument("command", choices=commands)
    command = parser.parse_args().command
    use_emulator()
    commands[command]()


def use_emulator() -> None:
    """Points this process and what it starts at the emulator, whatever account the shell was
    set up for."""
    for name in [name for name in os.environ if name.startswith("AWS_")]:
        del os.environ[name]
    os.environ |= {
        "AWS_ENDPOINT_URL": f"http://localhost:{EMULATOR_PORT}",
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "AWS_REGION": "us-east-1",
        "AWS_DEFAULT_REGION": "us-east-1",
        "CDK_DISABLE_VERSION_CHECK": "1",
    }


def start_emulator() -> None:
    STATE.mkdir(mode=0o700, exist_ok=True)
    start(
        "emulator",
        # It runs the functions with its own Python. In the project's environment they would find
        # packages there that are missing in the bundle, and only AWS would show it.
        ["uv", "run", "--isolated", "--locked", "--only-group", "emulator", "ministack"],
        ready=lambda: _answers(f"http://localhost:{EMULATOR_PORT}/_ministack/health"),
        environment={
            "GATEWAY_PORT": str(EMULATOR_PORT),
            # It runs any code it is sent, and by default it listens on every network.
            "BIND_HOST": "127.0.0.1",
            "LAMBDA_EXECUTOR": "local",
        },
    )


def start_federal_stub() -> None:
    # It is code of this repository, and one that still runs may be of an earlier version.
    stop("federal-stub")
    start(
        "federal-stub",
        [
            *(sys.executable, "-m", "uvicorn", "--factory", "samples.federal_stub:create_app"),
            *("--host", "127.0.0.1", "--port", str(FEDERAL_PORT), "--log-level", "warning"),
        ],
        ready=lambda: _answers(f"http://127.0.0.1:{FEDERAL_PORT}/_requests"),
    )


def up() -> None:
    start_emulator()
    start_federal_stub()
    store_secrets()
    run(sys.executable, "-m", "scripts.build_lambda", "--arch", "x86_64", label="bundle")
    context = {"federal_base_url": f"http://127.0.0.1:{FEDERAL_PORT}"}
    cdk("bootstrap", "aws://000000000000/us-east-1", stage="local", context=context)
    deploy("local", context)
    status()


def store_secrets() -> None:
    """The secrets are made once and kept, because a new sealing key would make the webhook
    secrets in the database unreadable. The emulator forgets them, so they are stored again."""
    kept = STATE / "secrets.json"
    is_first_start = not kept.exists()
    if is_first_start:
        _write_safely(kept, json.dumps(_new_secrets()))
    values: dict[str, str] = json.loads(kept.read_text())
    asyncio.run(_prepare_database(values, start_empty=is_first_start))
    ssm = boto3.client("ssm")
    for name, value in values.items():
        ssm.put_parameter(
            Name=f"/carrier-compliance/local/{name}",
            Value=value,
            Type="SecureString",
            Overwrite=True,
        )


def _write_safely(path: Path, text: str) -> None:
    """Readable by its owner only, and either complete or absent, even if the power goes."""
    draft = path.with_suffix(".draft")
    draft.unlink(missing_ok=True)
    draft.touch(mode=0o600)
    with draft.open("w") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    draft.replace(path)


def _new_secrets() -> dict[str, str]:
    return {
        "database_url": _database_url(APP_ROLE, secrets.token_hex(24)),
        "owner_database_url": _database_url(OWNER_ROLE, secrets.token_hex(24)),
        "jwt_key": secrets.token_hex(32),
        "sealing_key": base64.b64encode(secrets.token_bytes(32)).decode(),
    }


def database_server() -> dict[str, Any]:
    password = os.environ.get("POSTGRES_PASSWORD")
    if not password:
        raise SystemExit("POSTGRES_PASSWORD is not set; run make env, then use make up")
    return {"host": "127.0.0.1", "port": int(os.environ.get("POSTGRES_PORT", "55440"))}


async def connect_as_admin(database: str = "postgres") -> asyncpg.Connection:
    return await asyncpg.connect(
        **database_server(),
        user="postgres",
        password=os.environ["POSTGRES_PASSWORD"],
        database=database,
    )


def _database_url(role: str, password: str) -> str:
    return URL.create(
        "postgresql+asyncpg", role, password, **database_server(), database=DATABASE
    ).render_as_string(hide_password=False)


async def _prepare_database(values: dict[str, str], *, start_empty: bool) -> None:
    admin = await connect_as_admin()
    if start_empty:
        await admin.execute(f"DROP DATABASE IF EXISTS {DATABASE} WITH (FORCE)")
    for name in ("database_url", "owner_database_url"):
        url = make_url(values[name])
        await set_login(admin, str(url.username), str(url.password))
    if not await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", DATABASE):
        await admin.execute(f"CREATE DATABASE {DATABASE} OWNER {OWNER_ROLE}")
    await admin.close()


def start(
    name: str,
    command: list[str],
    *,
    ready: Callable[[], bool],
    environment: dict[str, str] | None = None,
) -> None:
    if ready():
        print(f"{name}: already running")
        return
    log = STATE / f"{name}.log"
    with log.open("ab") as output:
        process = subprocess.Popen(
            command,
            cwd=ROOT,
            env={**os.environ, **(environment or {})},
            stdout=output,
            stderr=output,
            start_new_session=True,
        )
    (STATE / f"{name}.pid").write_text(str(process.pid))
    for _ in range(360):  # the first start downloads the emulator
        if ready():
            print(f"{name}: started, log in {log.relative_to(ROOT, walk_up=True)}")
            return
        if process.poll() is not None:
            raise SystemExit(f"{name} stopped at once; see {log.relative_to(ROOT)}")
        time.sleep(0.5)
    raise SystemExit(f"{name} did not answer within three minutes; see {log.relative_to(ROOT)}")


def down() -> None:
    """The emulator keeps nothing, so the next start deploys again. The database stays."""
    for name in PROCESSES:
        stop(name)


def stop(name: str) -> None:
    pid_file = STATE / f"{name}.pid"
    if not pid_file.exists():
        return
    # After a power cut the number may belong to somebody else's program, or be missing.
    number = pid_file.read_text().strip()
    if number and PROCESSES[name] in _command_line(number):
        os.killpg(int(number), signal.SIGTERM)
        for _ in range(100):
            if PROCESSES[name] not in _command_line(number):
                break
            time.sleep(0.1)
        else:
            raise SystemExit(f"{name}, process {number}, does not stop")
        print(f"{name}: stopped")
    else:
        print(f"{name}: was not running")
    pid_file.unlink()


def _command_line(process: str) -> str:
    try:
        return Path(f"/proc/{process}/cmdline").read_text()
    except OSError:
        return ""


def status() -> None:
    if not _answers(f"http://localhost:{EMULATOR_PORT}/_ministack/health"):
        print("the emulator is not running; start it with make up")
        return
    print(f"version {version('carrier-compliance')}, API reference: {Stack('local').api_url}/docs")


def _answers(url: str) -> bool:
    try:
        return httpx.get(url, timeout=2).is_success
    except httpx.TransportError:
        return False


if __name__ == "__main__":
    main()
