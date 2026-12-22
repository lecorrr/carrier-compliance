import os
from typing import Literal, Self
from urllib.parse import urlsplit

from pydantic import SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from carrier_compliance.core.errors import ConfigError
from carrier_compliance.federal.client import BASE_URL

SECRET_NAMES = (
    "database_url",
    "jwt_key",
    "sealing_key",
    "openai_api_key",
)


class Settings(BaseSettings):
    """Read from CC_* environment variables. On AWS the secrets come from Parameter Store
    instead (container.load_settings), and each function names only the ones it needs."""

    model_config = SettingsConfigDict(env_prefix="CC_", extra="ignore")

    stage: Literal["local", "prod"] = "local"
    component: str = "api"

    table_name: str
    bucket_name: str
    bus_name: str
    checks_queue_url: str
    orders_queue_url: str
    # The queue this function is fed from, when it is fed from one.
    own_queue_url: str = ""

    database_url: SecretStr | None = None
    jwt_key: SecretStr | None = None
    sealing_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None

    reader: Literal["openai", "template"] = "openai"
    openai_model: str = "gpt-6-luna"
    federal_base_url: str = BASE_URL
    allow_private_webhooks: bool = False

    @field_validator("federal_base_url")
    @classmethod
    def _is_an_address(cls, value: str) -> str:
        address = urlsplit(value)
        if address.scheme not in ("http", "https") or not address.hostname:
            raise ValueError("expected http://host or https://host")
        return value

    @model_validator(mode="after")
    def _nothing_unsafe_in_production(self) -> Self:
        if self.stage == "prod":
            if self.allow_private_webhooks:
                raise ValueError("CC_ALLOW_PRIVATE_WEBHOOKS is for local use only")
            if self.reader == "template":
                raise ValueError("CC_READER=template reads invented certificates only")
        return self

    def secret(self, name: str) -> str:
        value: SecretStr | None = getattr(self, name)
        if value is None or not value.get_secret_value():
            raise ConfigError(f"CC_{name.upper()} is not set")
        return value.get_secret_value()


def build_settings(secrets: dict[str, str]) -> Settings:
    if unknown := set(secrets) - set(SECRET_NAMES):
        raise ConfigError(f"unknown secrets: {', '.join(sorted(unknown))}")
    try:
        return Settings(**{name: SecretStr(value) for name, value in secrets.items()})  # type: ignore[arg-type]  # the names are fields of type SecretStr
    except ValidationError as error:
        problems = "; ".join(
            f"{'_'.join(['CC', *map(str, item['loc'])]).upper()}: {item['msg']}"
            for item in error.errors(include_input=False)
        )
        raise ConfigError(problems) from None


def secrets_to_read() -> tuple[str, list[str]] | None:
    """Where this function's secrets are and which ones it may read, or None when they are
    plain environment variables."""
    prefix = os.environ.get("CC_SECRETS_PREFIX")
    if not prefix:
        return None
    return prefix, [name for name in os.environ.get("CC_SECRETS", "").split(",") if name]
