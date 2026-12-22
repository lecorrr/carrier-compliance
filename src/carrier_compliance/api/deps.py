from collections.abc import Awaitable, Callable
from typing import Annotated, cast

from fastapi import Depends, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from carrier_compliance.container import Container
from carrier_compliance.core.access import Permission, Principal
from carrier_compliance.core.errors import AuthenticationError, PermissionDeniedError

_bearer = HTTPBearer(
    auto_error=False, description="An access token from /v1/auth/sign-in or an API key"
)


def get_container(request: Request) -> Container:
    return cast(Container, request.app.state.container)


ContainerDep = Annotated[Container, Depends(get_container)]


async def get_principal(
    container: ContainerDep,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_bearer)],
) -> Principal:
    if credentials is None:
        raise AuthenticationError("send an access token or an API key as a bearer token")
    return await container.accounts.authenticate(credentials.credentials)


PrincipalDep = Annotated[Principal, Depends(get_principal)]


def require(permission: Permission) -> Callable[[Principal], Awaitable[Principal]]:
    async def check(principal: PrincipalDep) -> Principal:
        if not principal.may(permission):
            raise PermissionDeniedError(f"this needs the permission {permission}")
        return principal

    # Read by the test that every route has a rule.
    check.permission = permission  # type: ignore[attr-defined]
    return check


CarriersRead = Annotated[Principal, Depends(require(Permission.CARRIERS_READ))]
CarriersWrite = Annotated[Principal, Depends(require(Permission.CARRIERS_WRITE))]
CertificatesUpload = Annotated[Principal, Depends(require(Permission.CERTIFICATES_UPLOAD))]
CertificatesReview = Annotated[Principal, Depends(require(Permission.CERTIFICATES_REVIEW))]
RequirementsWrite = Annotated[Principal, Depends(require(Permission.REQUIREMENTS_WRITE))]
WebhooksManage = Annotated[Principal, Depends(require(Permission.WEBHOOKS_MANAGE))]
UsersManage = Annotated[Principal, Depends(require(Permission.USERS_MANAGE))]
ApiKeysManage = Annotated[Principal, Depends(require(Permission.API_KEYS_MANAGE))]
