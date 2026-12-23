"""The project a payment was received for (data import plan, step A3)."""
from typing import Optional
import uuid

from exceptions import DeliveryUnavailableError, ValidationFailedError
from services.delivery_client import DeliveryClient, ProjectRef

NOT_THIS_CUSTOMERS = "That project belongs to a different customer. Choose one of this customer's projects."
NOT_FOUND = "That project was not found."


def check_belongs(ref: Optional[ProjectRef], client_id: uuid.UUID) -> ProjectRef:
    """The project, when it is the customer's (any status); otherwise a plain refusal."""
    if ref is None:
        raise ValidationFailedError("work_unit_id", NOT_FOUND)
    if ref.client_id != client_id:
        raise ValidationFailedError("work_unit_id", NOT_THIS_CUSTOMERS)
    return ref


async def check_project(
    delivery: Optional[DeliveryClient], organization_id: uuid.UUID, client_id: uuid.UUID, work_unit_id: uuid.UUID
) -> ProjectRef:
    """Refuses a project that is not this customer's, and refuses when Delivery cannot be asked."""
    if delivery is None:
        raise DeliveryUnavailableError()
    refs = await delivery.project_refs(organization_id, [work_unit_id])
    return check_belongs(refs.get(work_unit_id), client_id)


async def name_projects(
    delivery: Optional[DeliveryClient], organization_id: uuid.UUID, responses: list
) -> None:
    """Fill `project_name` on payment responses (best effort: a missing name is left empty)."""
    ids = [r.work_unit_id for r in responses if r.work_unit_id is not None]
    if not ids or delivery is None:
        return
    names = await delivery.work_unit_names(organization_id, ids)
    for response in responses:
        if response.work_unit_id is not None:
            response.project_name = names.get(response.work_unit_id)
