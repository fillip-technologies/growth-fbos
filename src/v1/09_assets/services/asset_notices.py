"""
What assets tells people about, after the change is committed (best effort: a notice never fails the
request). Who hears is the organization's choice (communication's notification settings); this says
what happened and names the people it can: the custodian (`affected_user`), who is given the asset or has it taken for maintenance.
The returned notice goes to the admins, whom communication names itself.
"""
import logging
import uuid
from typing import Optional

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from models.asset import Asset

from schemas.assets import AssetAssignmentCreate, AssetResponse, AssetTransferCreate
from schemas.lifecycle import MaintenanceRecordResponse
from services.identity_client import Actor
from services.notification_client import notification_client

logger = logging.getLogger("assets.notifications")
ASSET_TYPE = "assets.asset"


def _link(asset_id: uuid.UUID) -> str:
    return f"/assets/{asset_id}"


def custodian_of(data: AssetAssignmentCreate | AssetTransferCreate) -> Optional[uuid.UUID]:
    """The person an assignment or transfer gives the asset to (the same rule the service applies)."""
    if isinstance(data, AssetAssignmentCreate):
        explicit, kind, target = data.custodian_user_id, data.assignee_type, data.assignee_id
    else:
        explicit, kind, target = data.to_custodian_user_id, data.to_assignee_type, data.to_assignee_id
    return explicit or (target if kind in ("identity.user", "user") else None)


def asset_assigned(actor: Actor, asset: AssetResponse, custodian_user_id: Optional[uuid.UUID]) -> None:
    if custodian_user_id is None:
        return
    notification_client.notify(
        actor.organization_id,
        [],
        roles={"affected_user": [custodian_user_id]},
        event_type="assets.asset.assigned.v1",
        title=f"{asset.name} is now with you",
        body=f"{asset.asset_tag} · handed over by {actor.name}",
        action_url=_link(asset.id),
        subject_type=ASSET_TYPE,
        subject_id=asset.id,
        skip_user_id=actor.user_id,
        data={"asset_name": asset.name, "asset_code": asset.asset_tag, "actor_name": actor.name, "link": _link(asset.id)},
    )


def asset_returned(actor: Actor, asset: AssetResponse) -> None:
    notification_client.notify(
        actor.organization_id,
        [],
        roles={"admins": []},
        send_if_nobody_named=True,  # communication names the admins
        event_type="assets.asset.returned.v1",
        title=f"{asset.name} was returned",
        body=f"{asset.asset_tag} · back in stock, recorded by {actor.name}",
        action_url=_link(asset.id),
        subject_type=ASSET_TYPE,
        subject_id=asset.id,
        skip_user_id=actor.user_id,
        data={"asset_name": asset.name, "asset_code": asset.asset_tag, "actor_name": actor.name, "link": _link(asset.id)},
    )


async def maintenance_scheduled(
    session: AsyncSession, actor: Actor, asset_id: uuid.UUID, record: MaintenanceRecordResponse
) -> None:
    """The admins (and the custodian, if there is one) hear about maintenance still to happen. A failed lookup only costs the notice."""
    if record.completed_on is not None:
        return  # already done: nothing is scheduled
    try:
        asset = await session.get(Asset, asset_id)
    except SQLAlchemyError as exc:
        logger.warning("Maintenance notice skipped: asset %s not loaded: %s", asset_id, exc)
        return
    if asset is None or asset.organization_id != actor.organization_id:
        return
    notification_client.notify(
        actor.organization_id,
        [],
        roles={"affected_user": [asset.custodian_user_id], "admins": []},
        send_if_nobody_named=True,  # an asset in stock has no custodian: the admins, whom communication names, are who is left
        event_type="assets.maintenance.scheduled.v1",
        title=f"Maintenance scheduled for {asset.name}",
        body=f"{record.maintenance_type} on {record.scheduled_on.isoformat()}",
        action_url=_link(asset.id),
        subject_type=ASSET_TYPE,
        subject_id=asset.id,
        skip_user_id=actor.user_id,
        data={
            "asset_name": asset.name, "asset_code": asset.asset_tag, "due_date": record.scheduled_on.isoformat(),
            "link": _link(asset.id),
        },
    )
