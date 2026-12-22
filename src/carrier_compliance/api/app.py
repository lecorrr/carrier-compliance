import logging
import re
import time
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from uuid import uuid4

from fastapi import FastAPI, Request, Response

from carrier_compliance import __version__
from carrier_compliance.api import problems
from carrier_compliance.api.routes import (
    access,
    carriers,
    certificates,
    health,
    requirements,
    sessions,
    webhooks,
)
from carrier_compliance.aws.telemetry import correlated
from carrier_compliance.container import Container

_DESCRIPTION = """\
Checks US trucking companies for freight brokers.

Add a carrier by its USDOT number. The service reads its operating authority and insurance from
the federal register, compares them with the certificate of insurance the carrier sends and with
your own requirements, and answers with a status: `clear`, `review` or `blocked`, and the reasons.
It checks every carrier again each day and tells your system through signed webhooks when an
answer changes.

Send `Authorization: Bearer <access token or API key>`. Errors are RFC 9457 problem details."""

ROUTERS = (
    health.router,
    sessions.router,
    access.router,
    requirements.router,
    carriers.router,
    certificates.router,
    webhooks.router,
)

_CORRELATION_ID = re.compile(r"[A-Za-z0-9._-]{8,64}")

logger = logging.getLogger(__name__)


def create_app(container: Container) -> FastAPI:
    app = FastAPI(title="carrier-compliance", version=__version__, description=_DESCRIPTION)
    app.state.container = container
    app.middleware("http")(_trace)
    problems.install(app)
    for router in ROUTERS:
        app.include_router(router)
    return app


async def _trace(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Gives the request an id that follows its work through queues, events and webhooks."""
    offered = request.headers.get("x-correlation-id", "")
    identifier = offered if _CORRELATION_ID.fullmatch(offered) else uuid4().hex
    started = time.perf_counter()
    with correlated(identifier):
        try:
            response = await call_next(request)
        except Exception:
            logger.exception("request failed", extra=_describe(request, 500, started))
            response = problems.problem(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "internal_error",
                "something went wrong here; quote the correlation id when you report it",
            )
        else:
            logger.info("request", extra=_describe(request, response.status_code, started))
    response.headers["x-correlation-id"] = identifier
    response.headers["x-content-type-options"] = "nosniff"
    response.headers["strict-transport-security"] = "max-age=31536000"
    if request.url.path.startswith("/v1/"):
        response.headers["cache-control"] = "no-store"
    return response


def _describe(request: Request, status: int, started: float) -> dict[str, object]:
    route = request.scope.get("route")
    return {
        "method": request.method,
        # The pattern and not the path, so one route is one line in a report.
        "route": getattr(route, "path", "unknown"),
        "http_status": status,
        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
    }
