from http import HTTPStatus

from fastapi import APIRouter, Request

from carrier_compliance.api.deps import ContainerDep, PrincipalDep
from carrier_compliance.api.schemas import (
    AcceptInvitationIn,
    PrincipalOut,
    RefreshIn,
    SignInIn,
    TokensOut,
)

router = APIRouter(prefix="/v1/auth", tags=["signing in"])


@router.post("/sign-in")
async def sign_in(body: SignInIn, request: Request, container: ContainerDep) -> TokensOut:
    source_ip = request.client.host if request.client else "unknown"
    pair = await container.sessions.sign_in(
        body.email, body.password.get_secret_value(), source_ip=source_ip
    )
    return TokensOut.model_validate(pair)


@router.post("/refresh")
async def refresh(body: RefreshIn, container: ContainerDep) -> TokensOut:
    """Each refresh token works once and comes back as a new one."""
    return TokensOut.model_validate(await container.sessions.refresh(body.refresh_token))


@router.post("/sign-out", status_code=HTTPStatus.NO_CONTENT)
async def sign_out(body: RefreshIn, container: ContainerDep) -> None:
    await container.sessions.sign_out(body.refresh_token)


@router.post("/accept-invitation", status_code=HTTPStatus.NO_CONTENT)
async def accept_invitation(body: AcceptInvitationIn, container: ContainerDep) -> None:
    await container.sessions.accept_invitation(body.invitation, body.password.get_secret_value())


@router.get("/me")
async def me(principal: PrincipalDep) -> PrincipalOut:
    return PrincipalOut(
        kind=principal.kind,
        id=principal.id,
        broker_id=principal.broker_id,
        permissions=sorted(principal.permissions),
    )
