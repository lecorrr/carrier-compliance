from http import HTTPStatus
from uuid import UUID

from fastapi import APIRouter

from carrier_compliance.api.deps import ContainerDep, WebhooksManage
from carrier_compliance.api.schemas import DeliveryOut, NewWebhookOut, WebhookIn, WebhookOut

router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])


@router.post("", status_code=HTTPStatus.CREATED)
async def add_webhook(
    body: WebhookIn, principal: WebhooksManage, container: ContainerDep
) -> NewWebhookOut:
    """Deliveries are signed as described at https://www.standardwebhooks.com. The same event
    can arrive twice; `webhook-id` stays the same."""
    endpoint, secret = await container.webhook_endpoints.add(principal, str(body.url))
    return NewWebhookOut(**WebhookOut.model_validate(endpoint).model_dump(), signing_secret=secret)


@router.get("")
async def list_webhooks(principal: WebhooksManage, container: ContainerDep) -> list[WebhookOut]:
    endpoints = await container.webhook_endpoints.list(principal)
    return [WebhookOut.model_validate(item) for item in endpoints]


@router.delete("/{webhook_id}", status_code=HTTPStatus.NO_CONTENT)
async def remove_webhook(
    webhook_id: UUID, principal: WebhooksManage, container: ContainerDep
) -> None:
    await container.webhook_endpoints.remove(principal, webhook_id)


@router.get("/{webhook_id}/deliveries")
async def list_deliveries(
    webhook_id: UUID, principal: WebhooksManage, container: ContainerDep
) -> list[DeliveryOut]:
    """The last fifty events sent to this endpoint and how each one went."""
    deliveries = await container.webhook_endpoints.deliveries(principal, webhook_id, limit=50)
    return [DeliveryOut.model_validate(item) for item in deliveries]
