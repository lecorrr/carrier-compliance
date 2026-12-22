from dataclasses import dataclass
from pathlib import Path

from aws_cdk import Environment, RemovalPolicy
from aws_cdk import aws_lambda as lambda_

ROOT = Path(__file__).parents[1]
PROJECT = "carrier-compliance"


@dataclass(frozen=True)
class Stage:
    """What differs between AWS and the emulator on a laptop. Nothing else may."""

    name: str
    environment: Environment
    architecture: lambda_.Architecture
    removal_policy: RemovalPolicy
    code_path: Path
    alarm_email: str | None = None
    # Extra settings for the functions. Only the local stage has any.
    overrides: tuple[tuple[str, str], ...] = ()

    @property
    def is_production(self) -> bool:
        return self.name == "prod"

    @property
    def secrets_prefix(self) -> str:
        return f"/{PROJECT}/{self.name}"

    def resource_name(self, name: str) -> str:
        return f"{PROJECT}-{self.name}-{name}"


def production(account: str, region: str, *, alarm_email: str | None, code_path: Path) -> Stage:
    return Stage(
        name="prod",
        environment=Environment(account=account, region=region),
        architecture=lambda_.Architecture.ARM_64,
        # Kept when its stack goes, but not when the very first deployment fails: what is left
        # over would be in the way of the next one.
        removal_policy=RemovalPolicy.RETAIN_ON_UPDATE_OR_DELETE,
        code_path=code_path,
        alarm_email=alarm_email,
    )


def local(*, federal_base_url: str, code_path: Path) -> Stage:
    """The emulator runs the functions on the machine it is on, so they are built for x86-64,
    read invented certificates without a model and may call receivers on localhost."""
    return Stage(
        name="local",
        environment=Environment(account="000000000000", region="us-east-1"),
        architecture=lambda_.Architecture.X86_64,
        removal_policy=RemovalPolicy.DESTROY,
        code_path=code_path,
        overrides=(
            ("CC_FEDERAL_BASE_URL", federal_base_url),
            ("CC_READER", "template"),
            ("CC_ALLOW_PRIVATE_WEBHOOKS", "true"),
        ),
    )
