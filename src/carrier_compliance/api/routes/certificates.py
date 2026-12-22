from http import HTTPStatus
from uuid import UUID

from fastapi import APIRouter

from carrier_compliance.api.deps import (
    CarriersRead,
    CertificatesReview,
    CertificatesUpload,
    ContainerDep,
)
from carrier_compliance.api.schemas import (
    AcceptCertificateIn,
    CertificateOut,
    RejectCertificateIn,
    UploadOut,
)

router = APIRouter(prefix="/v1", tags=["certificates"])


@router.post("/carriers/{carrier_id}/certificates", status_code=HTTPStatus.CREATED)
async def request_upload(
    carrier_id: UUID, principal: CertificatesUpload, container: ContainerDep
) -> UploadOut:
    """Returns a form for posting one PDF of up to 10 MB straight to storage. Reading starts by
    itself when the file arrives."""
    row, form = await container.certificate_desk.request_upload(principal, carrier_id)
    return UploadOut.of(row.id, form)


@router.get("/carriers/{carrier_id}/certificates")
async def list_certificates(
    carrier_id: UUID, principal: CarriersRead, container: ContainerDep
) -> list[CertificateOut]:
    rows = await container.certificate_desk.of_carrier(principal, carrier_id, limit=20)
    return [CertificateOut.model_validate(item) for item in rows]


@router.get("/certificates/{certificate_id}")
async def get_certificate(
    certificate_id: UUID, principal: CarriersRead, container: ContainerDep
) -> CertificateOut:
    row = await container.certificate_desk.get(principal, certificate_id)
    return CertificateOut.model_validate(row)


@router.post("/certificates/{certificate_id}/accept")
async def accept_certificate(
    certificate_id: UUID,
    body: AcceptCertificateIn,
    principal: CertificatesReview,
    container: ContainerDep,
) -> CertificateOut:
    row = await container.certificate_desk.accept(
        principal,
        certificate_id,
        corrected=body.corrected.to_domain() if body.corrected else None,
        note=body.note,
    )
    return CertificateOut.model_validate(row)


@router.post("/certificates/{certificate_id}/reject")
async def reject_certificate(
    certificate_id: UUID,
    body: RejectCertificateIn,
    principal: CertificatesReview,
    container: ContainerDep,
) -> CertificateOut:
    row = await container.certificate_desk.reject(principal, certificate_id, note=body.note)
    return CertificateOut.model_validate(row)
