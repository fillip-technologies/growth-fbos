"""
Appraisal cycles and appraisals (gaps plan section 2).

Reading needs `people.appraisal.read`, which everyone holds for their own records (the appraisals they are
the employee, manager or reviewer of); the service narrows what such a holder sees. Cycles are set up,
opened and closed with `people.appraisal.manage`, as are the HR step, naming who rates, and cancelling.
"""

import uuid
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, Query, status

import permissions
from dependencies import CurrentActor, DatabaseSession, get_identity_client, get_management_client, require_permission
from schemas.appraisal import (
    AppraisalCancel,
    AppraisalCycleCreate,
    AppraisalCycleList,
    AppraisalCycleResponse,
    AppraisalCycleUpdate,
    AppraisalPartSave,
    AppraisalPartSubmit,
    AppraisalList,
    AppraisalPeopleUpdate,
    AppraisalResponse,
    AppraisalSendBack,
    CycleOpenResponse,
)
import services.appraisals as service
from services.identity_client import IdentityClient
from services.management_client import ManagementClient

router = APIRouter(tags=["appraisals"])

CAN_READ = Depends(require_permission(permissions.APPRAISAL_READ))
CAN_MANAGE = Depends(require_permission(permissions.APPRAISAL_MANAGE))
Identity = Annotated[IdentityClient, Depends(get_identity_client)]
Management = Annotated[ManagementClient, Depends(get_management_client)]


# --- Cycles -------------------------------------------------------------------


@router.get("/appraisal-cycles", response_model=AppraisalCycleList, dependencies=[CAN_READ])
async def list_cycles(session: DatabaseSession, actor: CurrentActor) -> AppraisalCycleList:
    """Every cycle for HR; anyone else sees the cycles they take part in."""
    return AppraisalCycleList(data=await service.list_cycles(session, actor))


@router.post("/appraisal-cycles", response_model=AppraisalCycleResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_MANAGE])
async def create_cycle(payload: AppraisalCycleCreate, session: DatabaseSession, actor: CurrentActor) -> AppraisalCycleResponse:
    """A draft cycle: nothing reaches anyone until it is opened."""
    cycle = await service.create_cycle(session, actor, payload)
    await session.commit()
    return cycle


@router.get("/appraisal-cycles/{cycle_id}", response_model=AppraisalCycleResponse, dependencies=[CAN_READ])
async def get_cycle(cycle_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor) -> AppraisalCycleResponse:
    return await service.get_cycle(session, actor, cycle_id)


@router.patch("/appraisal-cycles/{cycle_id}", response_model=AppraisalCycleResponse, dependencies=[CAN_MANAGE])
async def update_cycle(
    cycle_id: uuid.UUID, payload: AppraisalCycleUpdate, session: DatabaseSession, actor: CurrentActor
) -> AppraisalCycleResponse:
    """A draft changes anything; an open cycle only its name and due dates."""
    cycle = await service.update_cycle(session, actor, cycle_id, payload)
    await session.commit()
    return cycle


@router.post("/appraisal-cycles/{cycle_id}/open", response_model=CycleOpenResponse, dependencies=[CAN_MANAGE])
async def open_cycle(
    cycle_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor, identity: Identity, management: Management
) -> CycleOpenResponse:
    """
    One appraisal per person in the cycle, with their duties and approved KPI targets as lines; says who has
    no manager or no lines, and whether KPI targets could be read.
    """
    opened = await service.open_cycle(session, actor, identity, management, cycle_id)
    await session.commit()
    return CycleOpenResponse(**opened)


@router.post("/appraisal-cycles/{cycle_id}/close", response_model=AppraisalCycleResponse, dependencies=[CAN_MANAGE])
async def close_cycle(cycle_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor) -> AppraisalCycleResponse:
    """Close a cycle whose appraisals are all finished or cancelled."""
    cycle = await service.close_cycle(session, actor, cycle_id)
    await session.commit()
    return cycle


# --- Appraisals ---------------------------------------------------------------


@router.get("/appraisals", response_model=AppraisalList, dependencies=[CAN_READ])
async def list_appraisals(
    session: DatabaseSession,
    actor: CurrentActor,
    cycle_id: Optional[uuid.UUID] = Query(None),
    stage: Optional[Literal["self", "manager", "review", "hr", "done", "cancelled"]] = Query(None),
    unit_id: Optional[uuid.UUID] = Query(None),
    worker_id: Optional[uuid.UUID] = Query(None),
    role: Optional[Literal["employee", "manager", "reviewer", "to_act"]] = Query(
        None, description="Only those I am the employee, manager or reviewer of, or those waiting for me"
    ),
) -> AppraisalList:
    rows = await service.list_appraisals(
        session, actor, cycle_id=cycle_id, stage=stage, unit_id=unit_id, worker_id=worker_id, role=role
    )
    return AppraisalList(data=rows)


@router.get("/appraisals/{appraisal_id}", response_model=AppraisalResponse, dependencies=[CAN_READ])
async def get_appraisal(appraisal_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor) -> AppraisalResponse:
    """The appraisal with its lines; the employee sees the manager's ratings once they are handed in."""
    return await service.get_appraisal(session, actor, appraisal_id)


@router.patch("/appraisals/{appraisal_id}", response_model=AppraisalResponse, dependencies=[CAN_READ])
async def save_part(
    appraisal_id: uuid.UUID, payload: AppraisalPartSave, session: DatabaseSession, actor: CurrentActor
) -> AppraisalResponse:
    """Save the caller's ratings and comments for the step they are at (self or manager rate lines; review and HR comment)."""
    appraisal = await service.save_part(session, actor, appraisal_id, payload)
    await session.commit()
    return appraisal


@router.post("/appraisals/{appraisal_id}/submit", response_model=AppraisalResponse, dependencies=[CAN_READ])
async def submit_part(
    appraisal_id: uuid.UUID, payload: AppraisalPartSubmit, session: DatabaseSession, actor: CurrentActor
) -> AppraisalResponse:
    """Hand in the caller's step; HR's finishes the appraisal, optionally with a calibrated final rating."""
    appraisal = await service.submit_part(session, actor, appraisal_id, payload)
    await session.commit()
    return appraisal


@router.post("/appraisals/{appraisal_id}/send-back", response_model=AppraisalResponse, dependencies=[CAN_READ])
async def send_back(
    appraisal_id: uuid.UUID, payload: AppraisalSendBack, session: DatabaseSession, actor: CurrentActor
) -> AppraisalResponse:
    """Return the appraisal one step, with the reason."""
    appraisal = await service.send_back(session, actor, appraisal_id, payload.reason)
    await session.commit()
    return appraisal


@router.patch("/appraisals/{appraisal_id}/people", response_model=AppraisalResponse, dependencies=[CAN_MANAGE])
async def update_people(
    appraisal_id: uuid.UUID, payload: AppraisalPeopleUpdate, session: DatabaseSession, actor: CurrentActor
) -> AppraisalResponse:
    """Name who rates (manager) or reviews an unfinished appraisal."""
    appraisal = await service.update_people(session, actor, appraisal_id, payload)
    await session.commit()
    return appraisal


@router.post("/appraisals/{appraisal_id}/cancel", response_model=AppraisalResponse, dependencies=[CAN_MANAGE])
async def cancel_appraisal(
    appraisal_id: uuid.UUID, payload: AppraisalCancel, session: DatabaseSession, actor: CurrentActor
) -> AppraisalResponse:
    appraisal = await service.cancel(session, actor, appraisal_id, payload.reason)
    await session.commit()
    return appraisal
