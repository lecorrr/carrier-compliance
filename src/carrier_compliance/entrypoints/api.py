from functools import cache
from typing import Any

from mangum import Mangum

from carrier_compliance.api.app import create_app
from carrier_compliance.entrypoints.runtime import container, event_loop, on_lambda


@cache
def _adapter() -> Mangum:
    event_loop()  # Mangum runs requests on the current loop, so it has to be ours
    return Mangum(create_app(container()), lifespan="off")


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    return _adapter()(event, context)


if on_lambda():
    _adapter()  # during the init phase, which has more CPU than the function itself
