"""
Employee education, certificates, and additional documents routes.

Employee routes (`/workers/me/...`) are registered ahead of HR routes (`/workers/{worker_id}/...`).
Each kind uses its own static path segment via a single generic registration helper so FastAPI
never shadows sibling `/workers/{worker_id}/*` routes and all three kinds share one implementation.
"""

from typing import Annotated, Any, Type
import uuid

from fastapi import APIRouter, Depends, Response, status

from dependencies import (
    CurrentActor,
    DatabaseSession,
    get_documents_client,
    get_identity_client,
    require_any_permission,
    require_permission,
)
import permissions
from schemas.credentials import (
    CertificateCreate,
    CertificateUpdate,
    CredentialFileUpload,
    CredentialRejectRequest,
    CredentialVerifyRequest,
    EducationCreate,
    EducationUpdate,
    ExtraDocumentCreate,
    ExtraDocumentUpdate,
    HrCredentialsResponse,
    MyCredentialsResponse,
)
from schemas.worker_documents import PhotoLinkResponse
from services import credentials as service, people_notices
from services.documents_client import DocumentsClient
from services.identity_client import IdentityClient

router = APIRouter(tags=["credentials"])

CAN_READ = Depends(require_permission(permissions.EMPLOYEE_FILE_READ))
CAN_MANAGE = Depends(require_permission(permissions.EMPLOYEE_FILE_MANAGE))
CAN_VERIFY = Depends(require_permission(permissions.EMPLOYEE_FILE_VERIFY))
CAN_SUBMIT_OWN = Depends(require_permission(permissions.EMPLOYEE_FILE_SUBMIT_OWN))
CAN_MANAGE_OR_VERIFY = Depends(
    require_any_permission(permissions.EMPLOYEE_FILE_MANAGE, permissions.EMPLOYEE_FILE_VERIFY)
)

Identity = Annotated[IdentityClient, Depends(get_identity_client)]
Documents = Annotated[DocumentsClient, Depends(get_documents_client)]


def _register_me_kind_routes(kind_key: str, create_model: Type[Any], update_model: Type[Any]) -> None:
    spec = service.KINDS[kind_key]
    prefix = f"/workers/me/{spec.path_segment}"

    @router.post(
        prefix,
        response_model=spec.my_schema,
        status_code=status.HTTP_201_CREATED,
        dependencies=[CAN_SUBMIT_OWN],
        name=f"create_my_{kind_key}",
    )
    async def create_my_entry(
        payload: create_model,  # type: ignore[valid-type]
        session: DatabaseSession,
        actor: CurrentActor,
        identity: Identity,
    ):
        entry = await service.create_entry(
            session, actor, identity, spec, payload, worker_id=None, self_service=True
        )
        await session.commit()
        return entry

    @router.patch(
        f"{prefix}/{{entry_id}}",
        response_model=spec.my_schema,
        dependencies=[CAN_SUBMIT_OWN],
        name=f"update_my_{kind_key}",
    )
    async def update_my_entry(
        entry_id: uuid.UUID,
        payload: update_model,  # type: ignore[valid-type]
        session: DatabaseSession,
        actor: CurrentActor,
        identity: Identity,
    ):
        entry = await service.update_entry(
            session, actor, identity, spec, entry_id, payload, worker_id=None, self_service=True
        )
        await session.commit()
        return entry

    @router.delete(
        f"{prefix}/{{entry_id}}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[CAN_SUBMIT_OWN],
        name=f"delete_my_{kind_key}",
    )
    async def delete_my_entry(
        entry_id: uuid.UUID,
        session: DatabaseSession,
        actor: CurrentActor,
    ) -> Response:
        await service.delete_entry(session, actor, spec, entry_id, worker_id=None, self_service=True)
        await session.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post(
        f"{prefix}/{{entry_id}}/files",
        response_model=spec.my_schema,
        status_code=status.HTTP_201_CREATED,
        dependencies=[CAN_SUBMIT_OWN],
        name=f"upload_my_{kind_key}_file",
    )
    async def upload_my_file(
        entry_id: uuid.UUID,
        payload: CredentialFileUpload,
        session: DatabaseSession,
        actor: CurrentActor,
        identity: Identity,
        documents: Documents,
    ):
        entry = await service.upload_file(
            session, actor, identity, documents, spec, entry_id, payload, worker_id=None, self_service=True
        )
        await session.commit()
        return entry

    @router.delete(
        f"{prefix}/{{entry_id}}/files/{{file_id}}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[CAN_SUBMIT_OWN],
        name=f"delete_my_{kind_key}_file",
    )
    async def delete_my_file(
        entry_id: uuid.UUID,
        file_id: uuid.UUID,
        session: DatabaseSession,
        actor: CurrentActor,
    ) -> Response:
        await service.delete_file(
            session, actor, spec, entry_id, file_id, worker_id=None, self_service=True
        )
        await session.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get(
        f"{prefix}/{{entry_id}}/files/{{file_id}}",
        response_model=PhotoLinkResponse,
        name=f"get_my_{kind_key}_file",
    )
    async def get_my_file(
        entry_id: uuid.UUID,
        file_id: uuid.UUID,
        session: DatabaseSession,
        actor: CurrentActor,
        documents: Documents,
    ) -> PhotoLinkResponse:
        link = await service.get_file_link(
            session, actor, documents, spec, entry_id, file_id, worker_id=None, self_service=True
        )
        return PhotoLinkResponse(url=link.url, expires_at=link.expires_at, file_name=link.file_name)


def _register_hr_kind_routes(kind_key: str, create_model: Type[Any], update_model: Type[Any]) -> None:
    spec = service.KINDS[kind_key]
    prefix = f"/workers/{{worker_id}}/{spec.path_segment}"

    @router.post(
        prefix,
        response_model=spec.hr_schema,
        status_code=status.HTTP_201_CREATED,
        dependencies=[CAN_MANAGE],
        name=f"create_worker_{kind_key}",
    )
    async def create_worker_entry(
        worker_id: uuid.UUID,
        payload: create_model,  # type: ignore[valid-type]
        session: DatabaseSession,
        actor: CurrentActor,
        identity: Identity,
    ):
        entry = await service.create_entry(
            session, actor, identity, spec, payload, worker_id=worker_id, self_service=False
        )
        await session.commit()
        return entry

    @router.patch(
        f"{prefix}/{{entry_id}}",
        response_model=spec.hr_schema,
        dependencies=[CAN_MANAGE],
        name=f"update_worker_{kind_key}",
    )
    async def update_worker_entry(
        worker_id: uuid.UUID,
        entry_id: uuid.UUID,
        payload: update_model,  # type: ignore[valid-type]
        session: DatabaseSession,
        actor: CurrentActor,
        identity: Identity,
    ):
        entry = await service.update_entry(
            session, actor, identity, spec, entry_id, payload, worker_id=worker_id, self_service=False
        )
        await session.commit()
        return entry

    @router.delete(
        f"{prefix}/{{entry_id}}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[CAN_MANAGE],
        name=f"delete_worker_{kind_key}",
    )
    async def delete_worker_entry(
        worker_id: uuid.UUID,
        entry_id: uuid.UUID,
        session: DatabaseSession,
        actor: CurrentActor,
    ) -> Response:
        await service.delete_entry(
            session, actor, spec, entry_id, worker_id=worker_id, self_service=False
        )
        await session.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.post(
        f"{prefix}/{{entry_id}}/files",
        response_model=spec.hr_schema,
        status_code=status.HTTP_201_CREATED,
        dependencies=[CAN_MANAGE],
        name=f"upload_worker_{kind_key}_file",
    )
    async def upload_worker_file(
        worker_id: uuid.UUID,
        entry_id: uuid.UUID,
        payload: CredentialFileUpload,
        session: DatabaseSession,
        actor: CurrentActor,
        identity: Identity,
        documents: Documents,
    ):
        entry = await service.upload_file(
            session, actor, identity, documents, spec, entry_id, payload, worker_id=worker_id, self_service=False
        )
        await session.commit()
        return entry

    @router.delete(
        f"{prefix}/{{entry_id}}/files/{{file_id}}",
        status_code=status.HTTP_204_NO_CONTENT,
        dependencies=[CAN_MANAGE],
        name=f"delete_worker_{kind_key}_file",
    )
    async def delete_worker_file(
        worker_id: uuid.UUID,
        entry_id: uuid.UUID,
        file_id: uuid.UUID,
        session: DatabaseSession,
        actor: CurrentActor,
    ) -> Response:
        await service.delete_file(
            session, actor, spec, entry_id, file_id, worker_id=worker_id, self_service=False
        )
        await session.commit()
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    @router.get(
        f"{prefix}/{{entry_id}}/files/{{file_id}}",
        response_model=PhotoLinkResponse,
        dependencies=[CAN_READ],
        name=f"get_worker_{kind_key}_file",
    )
    async def get_worker_file(
        worker_id: uuid.UUID,
        entry_id: uuid.UUID,
        file_id: uuid.UUID,
        session: DatabaseSession,
        actor: CurrentActor,
        documents: Documents,
    ) -> PhotoLinkResponse:
        link = await service.get_file_link(
            session, actor, documents, spec, entry_id, file_id, worker_id=worker_id, self_service=False
        )
        return PhotoLinkResponse(url=link.url, expires_at=link.expires_at, file_name=link.file_name)

    @router.post(
        f"{prefix}/{{entry_id}}/verify",
        response_model=spec.hr_schema,
        dependencies=[CAN_VERIFY],
        name=f"verify_worker_{kind_key}",
    )
    async def verify_worker_entry(
        worker_id: uuid.UUID,
        entry_id: uuid.UUID,
        payload: CredentialVerifyRequest,
        session: DatabaseSession,
        actor: CurrentActor,
        identity: Identity,
    ):
        entry = await service.verify_entry(
            session, actor, identity, spec, worker_id, entry_id, payload.version
        )
        await session.commit()
        return entry

    @router.post(
        f"{prefix}/{{entry_id}}/reject",
        response_model=spec.hr_schema,
        dependencies=[CAN_VERIFY],
        name=f"reject_worker_{kind_key}",
    )
    async def reject_worker_entry(
        worker_id: uuid.UUID,
        entry_id: uuid.UUID,
        payload: CredentialRejectRequest,
        session: DatabaseSession,
        actor: CurrentActor,
        identity: Identity,
    ):
        entry, notice = await service.reject_entry(
            session, actor, identity, spec, worker_id, entry_id, payload.version, payload.reason
        )
        await session.commit()
        notice_actor, entry_kind, notice_entry_id, worker, hr_only = notice
        people_notices.credential_rejected(
            notice_actor, entry_kind, notice_entry_id, worker, hr_only=hr_only
        )
        return entry

    @router.get(
        f"{prefix}/{{entry_id}}/history",
        response_model=spec.history_schema,
        dependencies=[CAN_READ, CAN_MANAGE_OR_VERIFY],
        name=f"get_worker_{kind_key}_history",
    )
    async def get_worker_entry_history(
        worker_id: uuid.UUID,
        entry_id: uuid.UUID,
        session: DatabaseSession,
        actor: CurrentActor,
        identity: Identity,
    ):
        return await service.get_entry_history(session, actor, identity, spec, worker_id, entry_id)


# --- Employee side (/workers/me/...) MUST stay ahead of HR side (/workers/{worker_id}/...) ----


@router.get("/workers/me/credentials", response_model=MyCredentialsResponse)
async def get_my_credentials(
    session: DatabaseSession, actor: CurrentActor, identity: Identity
) -> MyCredentialsResponse:
    return await service.get_credentials(session, actor, identity, worker_id=None, self_service=True)


@router.get("/workers/me/credentials/earlier-upload/file", response_model=PhotoLinkResponse)
async def get_my_earlier_upload_file(
    session: DatabaseSession, actor: CurrentActor, documents: Documents
) -> PhotoLinkResponse:
    link = await service.get_earlier_upload_link(session, actor, documents, worker_id=None, self_service=True)
    return PhotoLinkResponse(url=link.url, expires_at=link.expires_at, file_name=link.file_name)


_KIND_SPECS = (
    ("education", EducationCreate, EducationUpdate),
    ("certificate", CertificateCreate, CertificateUpdate),
    ("document", ExtraDocumentCreate, ExtraDocumentUpdate),
)

for _kind_key, _create_model, _update_model in _KIND_SPECS:
    _register_me_kind_routes(_kind_key, _create_model, _update_model)


# --- HR side (/workers/{worker_id}/...) -------------------------------------------------------


@router.get(
    "/workers/{worker_id}/credentials",
    response_model=HrCredentialsResponse,
    dependencies=[CAN_READ],
)
async def get_worker_credentials(
    worker_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor, identity: Identity
) -> HrCredentialsResponse:
    return await service.get_credentials(session, actor, identity, worker_id=worker_id, self_service=False)


@router.get(
    "/workers/{worker_id}/credentials/earlier-upload/file",
    response_model=PhotoLinkResponse,
    dependencies=[CAN_READ],
)
async def get_worker_earlier_upload_file(
    worker_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor, documents: Documents
) -> PhotoLinkResponse:
    link = await service.get_earlier_upload_link(
        session, actor, documents, worker_id=worker_id, self_service=False
    )
    return PhotoLinkResponse(url=link.url, expires_at=link.expires_at, file_name=link.file_name)


for _kind_key, _create_model, _update_model in _KIND_SPECS:
    _register_hr_kind_routes(_kind_key, _create_model, _update_model)
