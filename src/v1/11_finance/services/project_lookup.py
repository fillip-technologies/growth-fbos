"""
The projects a payment or cost file names, by code: the projects that exist (Delivery) and, when the file's projects are
imported with it, the ones that only that file adds. The file's meaning of a code counts only when its projects check
accepted it; a code that could mean two projects, or whose project row has errors, is a problem on the row, never a
guess.
"""
from dataclasses import dataclass, field
from typing import Optional
import uuid

from exceptions import ProjectImportNotRunError
from services.delivery_client import DeliveryClient, ProjectCodeAnswer, ProjectImportAnswer, ProjectRef

LOOKUP_BATCH_SIZE = 200


@dataclass
class ProjectLookup:
    # lower-case code -> a project that exists (found by code, or the one the file's projects import matched)
    projects: dict[str, ProjectRef] = field(default_factory=dict)
    # lower-case code -> a project only the file's projects import adds
    pending: dict[str, ProjectCodeAnswer] = field(default_factory=dict)
    # lower-case code -> why the code cannot be used
    problems: dict[str, str] = field(default_factory=dict)

    def key_of(self, token: str) -> Optional[str]:
        """What a row's project is called inside the file: its id, or "pending:<line>" for a project not made yet."""
        if token in self.projects:
            return str(self.projects[token].id)
        if token in self.pending:
            return f"pending:{self.pending[token].row_no}"
        return None


async def lookup(
    delivery: DeliveryClient, org_id: uuid.UUID, codes: list[str], project_import_id: Optional[uuid.UUID]
) -> ProjectLookup:
    found = ProjectLookup()
    for offset in range(0, len(codes), LOOKUP_BATCH_SIZE):
        found.projects.update(await delivery.projects_by_code(org_id, codes[offset : offset + LOOKUP_BATCH_SIZE]))
    if project_import_id is None:
        return found

    answer = await delivery.project_import(org_id, project_import_id, codes)
    for token, said in answer.codes.items():
        if said.status == "unknown":
            continue  # not in the file: a project there already, or none
        existing = found.projects.pop(token, None)
        if said.status == "has_errors":
            found.problems[token] = f"The project '{said.code}' cannot be used: {said.message}"
        elif said.status == "exists":
            if existing is not None and existing.id != said.project_id:
                found.problems[token] = (
                    f"'{said.code}' names two different projects: {existing.code}, which is already there, and the one "
                    f"on row {said.row_no} of the projects of this file."
                )
            else:
                found.projects[token] = ProjectRef(
                    id=said.project_id, name=said.project_name or "", client_id=said.client_id, code=said.project_code
                )
        elif existing is not None:
            found.problems[token] = (
                f"'{said.code}' is already the project {existing.code}, and the projects of this file add another "
                f"one under that name (row {said.row_no})."
            )
        else:
            found.pending[token] = said
    return found


async def require_imported(delivery: DeliveryClient, job, rows) -> Optional[ProjectImportAnswer]:
    """
    For a job that takes its projects from a projects import of the same file: that import must be imported before this
    one runs (ProjectImportNotRunError, 409; the job is left as it is). Returns Delivery's answer for the projects that
    were only in the file when this job was checked, to be applied by the caller. None for a job without such an import.
    """
    if job.project_import_id is None:
        return None
    codes = sorted({r.data["project_pending"]["code"] for r in rows if (r.data or {}).get("project_pending") and r.action == "create"})
    answer = await delivery.project_import(job.organization_id, job.project_import_id, codes)
    if answer.import_status != "imported":
        raise ProjectImportNotRunError(answer.import_status)
    return answer
