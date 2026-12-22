from fastapi import APIRouter

from carrier_compliance.api.deps import CarriersRead, ContainerDep, RequirementsWrite
from carrier_compliance.api.schemas import RequirementsModel
from carrier_compliance.core.model import Requirements

router = APIRouter(prefix="/v1/requirements", tags=["requirements"])


@router.get("")
async def get_requirements(principal: CarriersRead, container: ContainerDep) -> RequirementsModel:
    return RequirementsModel.model_validate(await container.carriers.requirements(principal))


@router.put("")
async def set_requirements(
    body: RequirementsModel, principal: RequirementsWrite, container: ContainerDep
) -> RequirementsModel:
    """Every carrier is assessed again against the new requirements within a minute or two."""
    await container.carriers.set_requirements(principal, Requirements(**body.model_dump()))
    return body
