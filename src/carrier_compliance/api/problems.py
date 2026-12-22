"""Errors as RFC 9457 problem details, each with a code a program can act on."""

import logging
from http import HTTPStatus

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import DBAPIError, OperationalError
from starlette.exceptions import HTTPException

from carrier_compliance.aws.queues import QueueError
from carrier_compliance.aws.telemetry import correlation_id
from carrier_compliance.core.errors import (
    AuthenticationError,
    CarrierComplianceError,
    ConflictError,
    FederalUnavailableError,
    NotFoundError,
    PermissionDeniedError,
    TooManyRequestsError,
)

MEDIA_TYPE = "application/problem+json"

_ANSWERS: dict[type[CarrierComplianceError], tuple[HTTPStatus, str]] = {
    AuthenticationError: (HTTPStatus.UNAUTHORIZED, "unauthenticated"),
    PermissionDeniedError: (HTTPStatus.FORBIDDEN, "forbidden"),
    NotFoundError: (HTTPStatus.NOT_FOUND, "not_found"),
    ConflictError: (HTTPStatus.CONFLICT, "conflict"),
    TooManyRequestsError: (HTTPStatus.TOO_MANY_REQUESTS, "too_many_requests"),
    FederalUnavailableError: (HTTPStatus.SERVICE_UNAVAILABLE, "federal_data_unavailable"),
}

logger = logging.getLogger(__name__)


def problem(
    status: HTTPStatus,
    code: str,
    detail: str,
    *,
    headers: dict[str, str] | None = None,
    **extra: object,
) -> JSONResponse:
    return JSONResponse(
        {
            "type": "about:blank",
            "title": status.phrase,
            "status": status.value,
            "code": code,
            "detail": detail,
            "correlation_id": correlation_id.get(),
            **extra,
        },
        status_code=status,
        headers=headers,
        media_type=MEDIA_TYPE,
    )


def install(app: FastAPI) -> None:
    app.add_exception_handler(CarrierComplianceError, _expected)
    app.add_exception_handler(RequestValidationError, _invalid)
    app.add_exception_handler(HTTPException, _http)
    for error in (DBAPIError, QueueError, OSError):
        app.add_exception_handler(error, _dependency_down)


async def _expected(_request: Request, error: Exception) -> JSONResponse:
    answer = _ANSWERS.get(type(error))  # type: ignore[arg-type]  # registered for this base
    if answer is None:
        raise error
    status, code = answer
    headers: dict[str, str] = {}
    if isinstance(error, AuthenticationError):
        headers["WWW-Authenticate"] = "Bearer"
    if isinstance(error, TooManyRequestsError):
        headers["Retry-After"] = str(error.retry_after_s)
    return problem(status, code, str(error), headers=headers)


async def _invalid(_request: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, RequestValidationError)  # noqa: S101 - registered for this type
    return problem(
        HTTPStatus.UNPROCESSABLE_ENTITY,
        "invalid_request",
        "the request does not have the expected form",
        errors=[
            {"field": ".".join(map(str, item["loc"][1:])), "problem": item["msg"]}
            for item in error.errors()
        ],
    )


async def _http(_request: Request, error: Exception) -> JSONResponse:
    assert isinstance(error, HTTPException)  # noqa: S101 - registered for this type
    status = HTTPStatus(error.status_code)
    code = status.name.lower()
    return problem(status, code, str(error.detail), headers=dict(error.headers or {}))


async def _dependency_down(_request: Request, error: Exception) -> JSONResponse:
    """What is outside the program's control is a 503 the client may retry: a server that is
    gone, starting, full or closed for maintenance. Anything else a driver reports is a bug, and
    stays a 500."""
    if isinstance(error, DBAPIError) and not (
        error.connection_invalidated or isinstance(error, OperationalError)
    ):
        raise error
    logger.error("a dependency is down", exc_info=error)
    return problem(
        HTTPStatus.SERVICE_UNAVAILABLE,
        "try_again",
        "a part of the service is not reachable right now",
        headers={"Retry-After": "5"},
    )
