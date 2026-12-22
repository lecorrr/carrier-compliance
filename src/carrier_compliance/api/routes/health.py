import logging
from http import HTTPStatus
from typing import Literal

from fastapi import APIRouter, Response

from carrier_compliance import __version__
from carrier_compliance.api.deps import ContainerDep
from carrier_compliance.api.schemas import HealthOut

router = APIRouter(prefix="/health", tags=["health"])

logger = logging.getLogger(__name__)


@router.get("/live")
async def live() -> HealthOut:
    return HealthOut(status="ok", version=__version__)


@router.get("/ready")
async def ready(container: ContainerDep, response: Response) -> HealthOut:
    checks: dict[str, Literal["ok", "failing"]] = {}
    for name, probe in (
        ("database", container.database.ping),
        ("table", container.records.ping),
    ):
        try:
            await probe()
            checks[name] = "ok"
        except Exception:
            logger.exception("readiness check failed", extra={"check": name})
            checks[name] = "failing"
    healthy = "failing" not in checks.values()
    if not healthy:
        response.status_code = HTTPStatus.SERVICE_UNAVAILABLE
    return HealthOut(status="ok" if healthy else "failing", version=__version__, checks=checks)
