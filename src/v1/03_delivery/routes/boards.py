"""
Project boards (services/boards.py): a project's work divided into modules, in columns the team
names. Reading needs the project read permission; changing a board (columns, modules, linked
tasks) needs the project write permission or managing the project, checked in the service.
"""
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query, Response, status

import permissions
import services.boards as service
import services.template_installs as installs
from dependencies import CurrentActor, DatabaseSession, NameUsers, People, require_permission
from exceptions import ValidationFailedError
from schemas.boards import (
    BoardColumnCreate,
    BoardColumnOrder,
    BoardColumnResponse,
    BoardColumnUpdate,
    BoardDetailResponse,
    BoardSummary,
    BoardUpdate,
    CustomerBoardResponse,
    ModuleCreate,
    ModuleDetailResponse,
    ModulePlace,
    ModuleResponse,
    ModuleUpdate,
)
from schemas.common import PageMeta, PageResponse
from schemas.template_installs import PlanTaskCard, TaskBoardPlace

router = APIRouter(tags=["boards"])

CAN_READ = Depends(require_permission(permissions.WORK_UNIT_READ))


# --- Boards --------------------------------------------------------------------------


@router.get("/boards", response_model=PageResponse[BoardSummary], dependencies=[CAN_READ])
async def list_boards(
    session: DatabaseSession,
    actor: CurrentActor,
    work_unit_id: Optional[uuid.UUID] = Query(None, description="The project"),
    project_id: Optional[uuid.UUID] = Query(None, description="The project (preferred alias for work_unit_id)"),
) -> PageResponse[BoardSummary]:
    """A project's boards; its board is made the first time it's asked for."""
    if project_id is not None and work_unit_id is not None and project_id != work_unit_id:
        raise ValidationFailedError("project_id", "project_id and work_unit_id must match when both are provided")
    resolved_project_id = project_id if project_id is not None else work_unit_id
    if resolved_project_id is None:
        raise ValidationFailedError("project_id", "project_id or work_unit_id is required")
    boards = await service.list_boards(session, actor, resolved_project_id)
    await session.commit()
    return PageResponse(data=boards, page=PageMeta(next_cursor=None, has_more=False, limit=len(boards)))


@router.get("/boards/{board_id}", response_model=BoardDetailResponse, dependencies=[CAN_READ])
async def get_board(names: NameUsers, board_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor, response: Response) -> BoardDetailResponse:
    """The board's columns, each with its modules in order, their count, estimate total and limit."""
    board = await service.get_board(session, actor, board_id)
    response.headers["ETag"] = f'"{board.version}"'
    return await names(board)


@router.patch("/boards/{board_id}", response_model=BoardSummary, dependencies=[CAN_READ])
async def update_board(
    board_id: uuid.UUID,
    payload: BoardUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> BoardSummary:
    """Rename the board."""
    board = await service.update_board(session, actor, board_id, payload, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{board.version}"'
    return board


@router.get("/customer-boards/{client_id}", response_model=CustomerBoardResponse, dependencies=[CAN_READ])
async def get_customer_board(names: NameUsers, client_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor) -> CustomerBoardResponse:
    """The modules of all the customer's projects you may see, in columns matched by name."""
    return await names(await service.get_customer_board(session, actor, client_id))


# --- Columns ---------------------------------------------------------------------------


@router.post("/boards/{board_id}/columns", response_model=BoardColumnResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_READ])
async def create_column(board_id: uuid.UUID, payload: BoardColumnCreate, session: DatabaseSession, actor: CurrentActor) -> BoardColumnResponse:
    """Add a column at the end of the board."""
    column = await service.create_column(session, actor, board_id, payload)
    await session.commit()
    return column


@router.put("/boards/{board_id}/columns/order", response_model=list[BoardColumnResponse], dependencies=[CAN_READ])
async def reorder_columns(
    board_id: uuid.UUID, payload: BoardColumnOrder, session: DatabaseSession, actor: CurrentActor
) -> list[BoardColumnResponse]:
    """Put the board's columns in a new order."""
    columns = await service.reorder_columns(session, actor, board_id, payload)
    await session.commit()
    return columns


@router.patch("/boards/{board_id}/columns/{column_id}", response_model=BoardColumnResponse, dependencies=[CAN_READ])
async def update_column(
    board_id: uuid.UUID, column_id: uuid.UUID, payload: BoardColumnUpdate, session: DatabaseSession, actor: CurrentActor
) -> BoardColumnResponse:
    """Rename a column, or change its description or item limit."""
    column = await service.update_column(session, actor, board_id, column_id, payload)
    await session.commit()
    return column


@router.delete("/boards/{board_id}/columns/{column_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_READ])
async def delete_column(board_id: uuid.UUID, column_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor) -> None:
    """Remove a column; its modules go to the bottom of the first column left."""
    await service.delete_column(session, actor, board_id, column_id)
    await session.commit()


# --- Modules ---------------------------------------------------------------------------


@router.post("/boards/{board_id}/modules", response_model=ModuleResponse, status_code=status.HTTP_201_CREATED, dependencies=[CAN_READ])
async def create_module(
    names: NameUsers,
    board_id: uuid.UUID, payload: ModuleCreate, session: DatabaseSession, actor: CurrentActor, response: Response
) -> ModuleResponse:
    """Add a module at the bottom of a column."""
    module = await service.create_module(session, actor, board_id, payload)
    await session.commit()
    response.headers["ETag"] = f'"{module.version}"'
    return await names(module)


@router.get("/boards/{board_id}/modules/{module_id}", response_model=ModuleDetailResponse, dependencies=[CAN_READ])
async def get_module(
    names: NameUsers,
    board_id: uuid.UUID, module_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor, response: Response
) -> ModuleDetailResponse:
    """A module with its linked tasks."""
    module = await service.get_module(session, actor, board_id, module_id)
    response.headers["ETag"] = f'"{module.version}"'
    return await names(module)


@router.patch("/boards/{board_id}/modules/{module_id}", response_model=ModuleResponse, dependencies=[CAN_READ])
async def update_module(
    names: NameUsers,
    board_id: uuid.UUID,
    module_id: uuid.UUID,
    payload: ModuleUpdate,
    session: DatabaseSession,
    actor: CurrentActor,
    response: Response,
    if_match: Optional[str] = Header(None, alias="If-Match"),
) -> ModuleResponse:
    """Change a module's title, description, owner, estimate, due date, priority or labels."""
    module = await service.update_module(session, actor, board_id, module_id, payload, if_match)
    await session.commit()
    response.headers["ETag"] = f'"{module.version}"'
    return await names(module)


@router.delete("/boards/{board_id}/modules/{module_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_READ])
async def delete_module(board_id: uuid.UUID, module_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor) -> None:
    """Remove a module; its tasks stay as they are."""
    await service.delete_module(session, actor, board_id, module_id)
    await session.commit()


@router.put("/boards/{board_id}/modules/{module_id}/position", response_model=ModuleResponse, dependencies=[CAN_READ])
async def place_module(
    names: NameUsers,
    board_id: uuid.UUID, module_id: uuid.UUID, payload: ModulePlace, session: DatabaseSession, actor: CurrentActor
) -> ModuleResponse:
    """Put a module in a column, after or before another one (neither: at the bottom)."""
    module = await service.place_module(session, actor, board_id, module_id, payload)
    await session.commit()
    return await names(module)


@router.put("/boards/{board_id}/modules/{module_id}/tasks/{task_id}", response_model=ModuleResponse, dependencies=[CAN_READ])
async def link_task(
    names: NameUsers,
    board_id: uuid.UUID, module_id: uuid.UUID, task_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor
) -> ModuleResponse:
    """Link one of the project's tasks to the module (a task belongs to one module at most)."""
    module = await service.link_task(session, actor, board_id, module_id, task_id)
    await session.commit()
    return await names(module)


@router.delete("/boards/{board_id}/modules/{module_id}/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[CAN_READ])
async def unlink_task(board_id: uuid.UUID, module_id: uuid.UUID, task_id: uuid.UUID, session: DatabaseSession, actor: CurrentActor) -> None:
    """Unlink a task from the module; the task doesn't change."""
    await service.unlink_task(session, actor, board_id, module_id, task_id)
    await session.commit()


@router.put("/tasks/{task_id}/board-position", response_model=PlanTaskCard, dependencies=[CAN_READ])
async def place_task_card(
    names: NameUsers, task_id: uuid.UUID, payload: TaskBoardPlace, session: DatabaseSession, actor: CurrentActor, people: People
) -> PlanTaskCard:
    """Move a task card to a stage of its milestone's board (T5). The stage plans the work; the task's status is its own."""
    card = await installs.place_task(session, actor, people, task_id, payload)
    await session.commit()
    return await names(card)
