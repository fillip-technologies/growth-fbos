"""One file of several kinds of data (customers, projects, payments, team cost, other costs): the record that ties its parts together."""
import uuid

from fastapi import APIRouter, Depends, Query, status

from dependencies import CurrentActor, DatabaseSession, Delivery, require_any_permission
from schemas.data_file_import import (
    DataFileImportCreate,
    DataFileImportProgress,
    DataFileImportResponse,
    DataFilePartAttach,
)
from services import data_file_import

router = APIRouter(
    prefix="/data-file-imports",
    tags=["imports"],
    dependencies=[Depends(require_any_permission(*data_file_import.ANY_IMPORT_PERMISSION))],
)


@router.post("", response_model=DataFileImportResponse, status_code=status.HTTP_201_CREATED)
async def start_data_file_import(
    payload: DataFileImportCreate, session: DatabaseSession, actor: CurrentActor, delivery: Delivery
) -> DataFileImportResponse:
    """Anyone who may import customers, projects, team cost, payments or other costs may start the record of a file."""
    record = await data_file_import.create(session, actor, payload)
    await session.commit()
    [response] = await data_file_import.to_responses(session, delivery, actor, [record], {actor.user_id: actor.name})
    return response


@router.get("", response_model=list[DataFileImportResponse])
async def list_data_file_imports(
    session: DatabaseSession, actor: CurrentActor, delivery: Delivery, limit: int = Query(20, ge=1, le=100)
) -> list[DataFileImportResponse]:
    """Newest first, each with only the parts the caller may use. 503 when an owning service can't say how its part is."""
    records = await data_file_import.list_files(session, actor.organization_id, limit)
    responses = await data_file_import.to_responses(session, delivery, actor, records, {actor.user_id: actor.name})
    await session.commit()
    return responses


@router.get("/{file_import_id}", response_model=DataFileImportResponse)
async def get_data_file_import(
    file_import_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor, delivery: Delivery
) -> DataFileImportResponse:
    record = await data_file_import.get(session, actor.organization_id, file_import_id)
    [response] = await data_file_import.to_responses(session, delivery, actor, [record], {actor.user_id: actor.name})
    await session.commit()
    return response


@router.post("/{file_import_id}/parts", response_model=DataFileImportResponse)
async def attach_data_file_part(
    file_import_id: uuid.UUID, payload: DataFilePartAttach, session: DatabaseSession, actor: CurrentActor, delivery: Delivery
) -> DataFileImportResponse:
    """
    Name the import that holds one kind of rows. The caller needs that kind's import permission, the import must exist
    in this organization (404) and have been started for `row_count` rows (422). Naming the same import again changes
    nothing; naming another one replaces it unless the first one is already imported (409).
    """
    record = await data_file_import.attach(session, delivery, actor, file_import_id, payload)
    await session.commit()
    [response] = await data_file_import.to_responses(session, delivery, actor, [record], {actor.user_id: actor.name})
    await session.commit()
    return response


@router.patch("/{file_import_id}", response_model=DataFileImportResponse)
async def update_data_file_import_progress(
    file_import_id: uuid.UUID, payload: DataFileImportProgress, session: DatabaseSession, actor: CurrentActor, delivery: Delivery
) -> DataFileImportResponse:
    """The browser says it has started (or stopped) running the parts. Only the status "importing" depends on it, for 15 minutes."""
    record = await data_file_import.set_importing(session, actor.organization_id, file_import_id, payload.importing)
    await session.commit()
    [response] = await data_file_import.to_responses(session, delivery, actor, [record], {actor.user_id: actor.name})
    await session.commit()
    return response
