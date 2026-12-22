"""What the Lambda handlers share: one event loop and one container per environment, kept
between invocations so that database connections and HTTP connections are used again."""

import asyncio
import os
from collections.abc import Coroutine
from functools import cache
from typing import Any

from carrier_compliance import __version__
from carrier_compliance.aws.telemetry import configure_logging
from carrier_compliance.container import Container, load_settings


@cache
def event_loop() -> asyncio.AbstractEventLoop:
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    return loop


@cache
def container() -> Container:
    settings = load_settings()
    configure_logging(component=settings.component, version=__version__, stage=settings.stage)
    # An environment handles one event at a time, so it needs one connection.
    return Container(settings, pool_size=1)


def run[T](work: Coroutine[Any, Any, T]) -> T:
    return event_loop().run_until_complete(work)


def on_lambda() -> bool:
    return "AWS_LAMBDA_FUNCTION_NAME" in os.environ
