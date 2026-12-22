from http import HTTPStatus
from uuid import UUID

from fastapi import APIRouter

from carrier_compliance.api.deps import ApiKeysManage, ContainerDep, UsersManage
from carrier_compliance.api.schemas import (
    ApiKeyIn,
    ApiKeyOut,
    ChangeUserIn,
    InvitedUserOut,
    InviteIn,
    NewApiKeyOut,
    UserOut,
)

router = APIRouter(prefix="/v1", tags=["people and machines"])


@router.get("/users")
async def list_users(principal: UsersManage, container: ContainerDep) -> list[UserOut]:
    return [UserOut.model_validate(item) for item in await container.accounts.list_users(principal)]


@router.post("/users", status_code=HTTPStatus.CREATED)
async def invite_user(
    body: InviteIn, principal: UsersManage, container: ContainerDep
) -> InvitedUserOut:
    user, invitation = await container.accounts.invite(principal, body.email, body.role)
    return InvitedUserOut(**UserOut.model_validate(user).model_dump(), invitation=invitation)


@router.patch("/users/{user_id}")
async def change_user(
    user_id: UUID, body: ChangeUserIn, principal: UsersManage, container: ContainerDep
) -> UserOut:
    user = await container.accounts.change_user(
        principal, user_id, role=body.role, active=body.active
    )
    return UserOut.model_validate(user)


@router.get("/api-keys")
async def list_api_keys(principal: ApiKeysManage, container: ContainerDep) -> list[ApiKeyOut]:
    keys = await container.accounts.list_api_keys(principal)
    return [ApiKeyOut.model_validate(item) for item in keys]


@router.post("/api-keys", status_code=HTTPStatus.CREATED)
async def create_api_key(
    body: ApiKeyIn, principal: ApiKeysManage, container: ContainerDep
) -> NewApiKeyOut:
    key, secret = await container.accounts.create_api_key(
        principal, body.name, frozenset(body.permissions)
    )
    return NewApiKeyOut(**ApiKeyOut.model_validate(key).model_dump(), key=secret)


@router.delete("/api-keys/{key_id}", status_code=HTTPStatus.NO_CONTENT)
async def revoke_api_key(key_id: UUID, principal: ApiKeysManage, container: ContainerDep) -> None:
    await container.accounts.revoke_api_key(principal, key_id)
