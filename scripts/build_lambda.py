"""Builds the one bundle that every function runs: the locked dependencies as wheels for
Lambda's platform, and this package. The same input gives the same files, so a deployment
without a change publishes nothing."""

import argparse
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).parents[1]
PLATFORMS = {"arm64": "aarch64-manylinux_2_28", "x86_64": "x86_64-manylinux_2_28"}
MAX_UNZIPPED_MB = 250  # Lambda's limit


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--arch", choices=sorted(PLATFORMS), required=True)
    arch = parser.parse_args().arch
    target = ROOT / f"build/lambda-{arch}"
    shutil.rmtree(target, ignore_errors=True)
    with tempfile.TemporaryDirectory() as directory:
        requirements = Path(directory) / "requirements.txt"
        _run(
            *("uv", "export", "--quiet", "--locked", "--no-default-groups", "--no-emit-project"),
            *("--format", "requirements-txt", "--output-file", str(requirements)),
        )
        _run("uv", "build", "--quiet", "--wheel", "--out-dir", directory)
        (wheel,) = Path(directory).glob("*.whl")
        platform = ("--target", str(target), "--python-platform", PLATFORMS[arch])
        options = ("--quiet", "--python-version", "3.13", "--only-binary", ":all:")
        _run(
            *("uv", "pip", "install", *platform, *options),
            *("--require-hashes", "--requirement", str(requirements)),
        )
        _run("uv", "pip", "install", *platform, *options, "--no-deps", str(wheel))
    _trim(target)
    size_mb = sum(path.stat().st_size for path in target.rglob("*") if path.is_file()) / 1e6
    print(f"{target.relative_to(ROOT)}: {size_mb:.0f} MB")
    if size_mb > MAX_UNZIPPED_MB:
        raise SystemExit(f"over Lambda's limit of {MAX_UNZIPPED_MB} MB")


def _trim(target: Path) -> None:
    shutil.rmtree(target / "bin", ignore_errors=True)
    for path in [*target.rglob("__pycache__"), *target.glob("*/tests")]:
        shutil.rmtree(path)
    # Notes of the installer. They carry times and temporary paths, which would make every
    # build look like a change.
    for name in ("direct_url.json", "uv_cache.json", "RECORD"):
        for path in target.glob(f"*.dist-info/{name}"):
            path.unlink()
    (target / ".lock").unlink(missing_ok=True)


def _run(*command: str) -> None:
    subprocess.run(command, cwd=ROOT, check=True)


if __name__ == "__main__":
    main()
