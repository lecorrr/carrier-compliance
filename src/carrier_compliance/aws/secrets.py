from collections.abc import Sequence
from typing import TYPE_CHECKING

from carrier_compliance.core.errors import ConfigError

if TYPE_CHECKING:
    from types_boto3_ssm import SSMClient


def read_secrets(client: "SSMClient", prefix: str, names: Sequence[str]) -> dict[str, str]:
    """Reads SecureString parameters named `<prefix>/<name>`. Blocking: called once, when a
    function starts."""
    paths = {f"{prefix}/{name}": name for name in names}
    answer = client.get_parameters(Names=list(paths), WithDecryption=True)
    if missing := answer["InvalidParameters"]:
        raise ConfigError(f"missing parameters: {', '.join(sorted(missing))}")
    return {paths[item["Name"]]: item["Value"] for item in answer["Parameters"]}
