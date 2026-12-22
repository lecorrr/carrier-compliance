"""Deploys one stage in the only safe order: what holds the data, the migrations with the new
code, the service. While the migrations run, the old service still works on the new schema.

python -m scripts.deploy --stage prod
"""

import argparse
import os
import subprocess
from collections.abc import Mapping
from pathlib import Path

from scripts.stack import Stack

ROOT = Path(__file__).parents[1]


def deploy(stage: str, context: Mapping[str, str]) -> None:
    name = f"carrier-compliance-{stage}"
    cdk("deploy", f"{name}-data", f"{name}-ops", stage=stage, context=context)
    print("migrated to", Stack(stage).operate({"action": "migrate"})["revision"])
    cdk("deploy", f"{name}-service", stage=stage, context=context)


def cdk(command: str, *targets: str, stage: str, context: Mapping[str, str]) -> None:
    arguments = [str(ROOT / "node_modules/.bin/cdk"), command, *targets, "--no-color"]
    for key, value in {"stage": stage, **context}.items():
        arguments += ["--context", f"{key}={value}"]
    if command == "deploy":
        arguments += ["--require-approval", "never", "--exclusively"]
    run(*arguments, label=f"cdk {command} {' '.join(targets)}")


def run(*command: str, label: str) -> None:
    """Keeps a successful step to one line and shows everything about a failed one."""
    result = subprocess.run(
        command,
        cwd=ROOT,
        env={**os.environ, "CDK_DISABLE_CLI_TELEMETRY": "true"},
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if result.returncode:
        print(result.stdout)
        raise SystemExit(f"failed: {label}")
    print("done:", label)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=("prod",), required=True)
    stage = parser.parse_args().stage
    email = os.environ.get("ALARM_EMAIL")
    deploy(stage, {"alarm_email": email} if email else {})
    print("API reference:", Stack(stage).api_url + "/docs")


if __name__ == "__main__":
    main()
