from datetime import datetime
from http import HTTPStatus
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Query, Response

from carrier_compliance.api.deps import CarriersRead, CarriersWrite, ContainerDep
from carrier_compliance.api.schemas import AddCarrierIn, CarrierOut, CarrierPage, CheckOut
from carrier_compliance.core.model import ComplianceStatus

router = APIRouter(prefix="/v1/carriers", tags=["carriers"])

type PageSize = Annotated[int, Query(ge=1, le=100)]


@router.post("", status_code=HTTPStatus.CREATED)
async def add_carrier(
    body: AddCarrierIn, principal: CarriersWrite, container: ContainerDep, response: Response
) -> CarrierOut:
    """Answers at once with the status `unchecked`; the first check follows within seconds.
    Adding a carrier again returns the one that is there, with 200."""
    carrier, created = await container.carriers.add(principal, body.usdot_number)
    if not created:
        response.status_code = HTTPStatus.OK
    return CarrierOut.model_validate(carrier)


@router.get("")
async def list_carriers(
    principal: CarriersRead,
    container: ContainerDep,
    *,
    status: ComplianceStatus | None = None,
    finding: Annotated[str | None, Query(max_length=50, examples=["suspension_scheduled"])] = None,
    before: UUID | None = None,
    limit: PageSize = 50,
) -> CarrierPage:
    """Newest first."""
    found = await container.carriers.list(
        principal, status=status, finding=finding, before=before, limit=limit + 1
    )
    items = [CarrierOut.model_validate(item) for item in found[:limit]]
    return CarrierPage(items=items, next_before=items[-1].id if len(found) > limit else None)


@router.get("/{carrier_id}")
async def get_carrier(
    carrier_id: UUID, principal: CarriersRead, container: ContainerDep
) -> CarrierOut:
    return CarrierOut.model_validate(await container.carriers.get(principal, carrier_id))


@router.delete("/{carrier_id}", status_code=HTTPStatus.NO_CONTENT)
async def remove_carrier(
    carrier_id: UUID, principal: CarriersWrite, container: ContainerDep
) -> None:
    await container.carriers.remove(principal, carrier_id)


@router.post("/{carrier_id}/checks", status_code=HTTPStatus.ACCEPTED)
async def check_now(carrier_id: UUID, principal: CarriersWrite, container: ContainerDep) -> None:
    await container.carriers.check_now(principal, carrier_id)


@router.get("/{carrier_id}/checks")
async def list_checks(
    carrier_id: UUID,
    principal: CarriersRead,
    container: ContainerDep,
    *,
    before: datetime | None = None,
    limit: PageSize = 30,
) -> list[CheckOut]:
    """Every check of the last three years, newest first: what was known about the carrier
    on the day it was given a load."""
    entries = await container.carriers.history(principal, carrier_id, before=before, limit=limit)
    return [CheckOut.model_validate(item) for item in entries]
