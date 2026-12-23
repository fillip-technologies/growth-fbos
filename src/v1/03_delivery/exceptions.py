import uuid
from typing import Any, Optional

from fastapi import HTTPException, status


class DeliveryServiceError(HTTPException):
    """Base exception for all delivery service domain errors."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: Optional[list[dict[str, Any]]] = None,
        meta: Optional[dict[str, Any]] = None,
    ) -> None:
        self.code = code
        self.message = message
        self.details = details
        self.meta = meta
        payload: dict[str, Any] = {
            "code": code,
            "message": message,
            "status": status_code,
        }
        if details is not None:
            payload["details"] = details
        if meta is not None:
            payload["meta"] = meta
        super().__init__(status_code=status_code, detail=payload)


# --- Authentication & authorization ------------------------------------------


class AuthenticationRequiredError(DeliveryServiceError):
    """401: The request carries no bearer access token."""

    def __init__(self) -> None:
        super().__init__(status.HTTP_401_UNAUTHORIZED, "UNAUTHORIZED", "Authentication required")


class PermissionDeniedError(DeliveryServiceError):
    """403: The caller is signed in but lacks the permission for this action."""

    def __init__(self, required_permission: str) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "PERMISSION_DENIED",
            f"You need the '{required_permission}' permission to do this",
            meta={"required_permission": required_permission},
        )


class AuthServiceUnavailableError(DeliveryServiceError):
    """503: Identity could not be reached to authenticate the request."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "AUTH_SERVICE_UNAVAILABLE",
            "Sign-in could not be checked right now. Try again shortly.",
        )


class WorkingCalendarsUnavailableError(DeliveryServiceError):
    """503: Identity could not name the working calendars; time limits fall back to what is remembered."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "WORKING_CALENDARS_UNAVAILABLE",
            "The working calendars could not be read right now. Try again shortly.",
        )


class TeamMembersUnavailableError(DeliveryServiceError):
    """503: Identity could not say who belongs to a team, so nobody is given its work yet."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "TEAM_MEMBERS_UNAVAILABLE",
            "Who belongs to the team could not be checked right now. Try again shortly.",
        )


class PeopleNamesUnavailableError(DeliveryServiceError):
    """503: Identity could not name people. Never surfaced: their names are left null instead (services/names.py)."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "PEOPLE_NAMES_UNAVAILABLE",
            "People's names could not be read right now.",
        )


# --- Not found (404) -----------------------------------------------------


class WorkUnitNotFoundError(DeliveryServiceError):
    def __init__(self, work_unit_id: Optional[str] = None) -> None:
        message = f"Work unit '{work_unit_id}' not found" if work_unit_id is not None else "Work unit not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "WORK_UNIT_NOT_FOUND", message)


class WorkUnitTypeNotFoundError(DeliveryServiceError):
    def __init__(self, type_id: Optional[str] = None) -> None:
        message = f"Work unit type '{type_id}' not found" if type_id is not None else "Work unit type not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "WORK_UNIT_TYPE_NOT_FOUND", message)


class TemplateNotFoundError(DeliveryServiceError):
    def __init__(self, template_code: Optional[str] = None) -> None:
        message = f"Template '{template_code}' not found" if template_code is not None else "Template not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "TEMPLATE_NOT_FOUND", message)


class TemplateVersionNotFoundError(DeliveryServiceError):
    def __init__(self, version_no: Optional[Any] = None) -> None:
        message = f"Template version '{version_no}' not found" if version_no is not None else "Template version not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "TEMPLATE_VERSION_NOT_FOUND", message)


class PhaseNotFoundError(DeliveryServiceError):
    def __init__(self, phase_id: Optional[str] = None) -> None:
        message = f"Phase '{phase_id}' not found" if phase_id is not None else "Phase not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "PHASE_NOT_FOUND", message)


class MilestoneNotFoundError(DeliveryServiceError):
    def __init__(self, milestone_id: Optional[str] = None) -> None:
        message = f"Milestone '{milestone_id}' not found" if milestone_id is not None else "Milestone not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "MILESTONE_NOT_FOUND", message)


class WorkPackageNotFoundError(DeliveryServiceError):
    def __init__(self, package_id: Optional[str] = None) -> None:
        message = f"Work package '{package_id}' not found" if package_id is not None else "Work package not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "WORK_PACKAGE_NOT_FOUND", message)


class DeliverableNotFoundError(DeliveryServiceError):
    def __init__(self, deliverable_id: Optional[str] = None) -> None:
        message = f"Deliverable '{deliverable_id}' not found" if deliverable_id is not None else "Deliverable not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "DELIVERABLE_NOT_FOUND", message)


class RiskNotFoundError(DeliveryServiceError):
    def __init__(self, risk_id: Optional[str] = None) -> None:
        message = f"Risk '{risk_id}' not found" if risk_id is not None else "Risk not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "RISK_NOT_FOUND", message)


class IssueNotFoundError(DeliveryServiceError):
    def __init__(self, issue_id: Optional[str] = None) -> None:
        message = f"Issue '{issue_id}' not found" if issue_id is not None else "Issue not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "ISSUE_NOT_FOUND", message)


class ChangeRequestNotFoundError(DeliveryServiceError):
    def __init__(self, cr_id: Optional[str] = None) -> None:
        message = f"Change request '{cr_id}' not found" if cr_id is not None else "Change request not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "CHANGE_REQUEST_NOT_FOUND", message)


class WorkflowDefinitionNotFoundError(DeliveryServiceError):
    def __init__(self, definition_code: Optional[str] = None) -> None:
        message = (
            f"Workflow definition '{definition_code}' not found"
            if definition_code is not None
            else "Workflow definition not found"
        )
        super().__init__(status.HTTP_404_NOT_FOUND, "WORKFLOW_DEFINITION_NOT_FOUND", message)


class WorkflowVersionNotFoundError(DeliveryServiceError):
    def __init__(self, version_no: Optional[Any] = None) -> None:
        message = (
            f"Workflow version '{version_no}' not found" if version_no is not None else "Workflow version not found"
        )
        super().__init__(status.HTTP_404_NOT_FOUND, "WORKFLOW_VERSION_NOT_FOUND", message)


class WorkflowInstanceNotFoundError(DeliveryServiceError):
    def __init__(self, instance_id: Optional[str] = None) -> None:
        message = f"Workflow instance '{instance_id}' not found" if instance_id is not None else "Workflow instance not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "WORKFLOW_INSTANCE_NOT_FOUND", message)


class TaskNotFoundError(DeliveryServiceError):
    def __init__(self, task_id: Optional[str] = None) -> None:
        message = f"Task '{task_id}' not found" if task_id is not None else "Task not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "TASK_NOT_FOUND", message)


class TaskTypeNotFoundError(DeliveryServiceError):
    def __init__(self, task_type_code: Optional[str] = None) -> None:
        message = f"Task type '{task_type_code}' not found" if task_type_code is not None else "Task type not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "TASK_TYPE_NOT_FOUND", message)


class ReviewTaskClosesItselfError(DeliveryServiceError):
    """409: A review task is done by reviewing the task it checks, never handed in by itself."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "REVIEW_TASK_CLOSES_ITSELF",
            "This review closes by itself: open the task it checks and pass it or send it back.",
        )


class WorkflowGovernsStatusError(DeliveryServiceError):
    """409: The task follows its type's workflow: its status moves by the workflow's steps."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "WORKFLOW_GOVERNS_STATUS",
            "This task follows its workflow: move it on with the workflow's steps.",
        )


class WorkflowTemplateNotFoundError(DeliveryServiceError):
    def __init__(self, template_code: str) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "WORKFLOW_TEMPLATE_NOT_FOUND", f"No workflow template '{template_code}'.")


class TemplateTeamsMissingError(DeliveryServiceError):
    """422: The template's stages belong to teams that weren't mapped to the company's units."""

    def __init__(self, missing: list[str]) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "TEMPLATE_TEAMS_MISSING",
            "Choose the team for: " + ", ".join(missing) + ".",
            meta={"missing_refs": missing},
        )


class TemplateTeamInvalidError(DeliveryServiceError):
    """422: A unit mapped to a template team isn't one of the company's active units."""

    def __init__(self, refs: list[str]) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "TEMPLATE_TEAM_INVALID",
            "These teams aren't active teams of this company: " + ", ".join(refs) + ".",
            meta={"invalid_refs": refs},
        )


class PeopleCostUnavailableError(DeliveryServiceError):
    """503: employees and their pay records could not be read, so a team cost file is neither checked nor imported."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "PEOPLE_COST_UNAVAILABLE",
            "Employees and their salary records could not be read right now, so nothing was checked or saved. "
            "Try again shortly.",
        )


class DocumentsUnavailableError(DeliveryServiceError):
    """503: The documents service couldn't say which documents a task has (B6): its stage isn't left unchecked."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "DOCUMENTS_UNAVAILABLE",
            "The task's required documents could not be checked right now. Try again shortly.",
        )


class OrgUnitsUnavailableError(DeliveryServiceError):
    """503: Identity could not confirm the company's units, so nothing that depends on them is saved."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "ORG_UNITS_UNAVAILABLE",
            "The company's teams could not be checked right now. Try again shortly.",
        )


class TaskHasNoWorkflowError(DeliveryServiceError):
    """409: No workflow governs the task, so it has no workflow steps."""

    def __init__(self) -> None:
        super().__init__(status.HTTP_409_CONFLICT, "TASK_HAS_NO_WORKFLOW", "This task doesn't follow a workflow.")


class WorkflowNotReadyForTasksError(DeliveryServiceError):
    """422: The workflow can't be one a task type follows yet (see `details`)."""

    def __init__(self, issues: list[str]) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "WORKFLOW_NOT_READY_FOR_TASKS",
            "This workflow can't be followed by a task type yet: " + "; ".join(issues),
            details=[{"field": "definition_code", "issue": issue} for issue in issues],
        )


class TaskTypeHasOutcomesError(DeliveryServiceError):
    """422: A type whose tasks record outcomes (and schedule follow-ups by them) can't follow a workflow."""

    def __init__(self, task_type_code: str) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "TASK_TYPE_HAS_OUTCOMES",
            f"Tasks of '{task_type_code}' record outcomes when submitted, which a workflow doesn't ask for yet.",
            meta={"task_type_code": task_type_code},
        )


class RoutingRuleNotFoundError(DeliveryServiceError):
    def __init__(self, rule_id: str) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "ROUTING_RULE_NOT_FOUND", f"Routing rule {rule_id} not found")


class DuplicateRoutingRuleError(DeliveryServiceError):
    """409: An active rule already routes the same work (task type or discipline, and vertical)."""

    def __init__(self, rule_id: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DUPLICATE_ROUTING_RULE",
            "An active rule already routes this kind of work; change that rule instead.",
            meta={"rule_id": rule_id},
        )


class NotRequestableError(DeliveryServiceError):
    """422: No team takes requests for this kind of work (an active routing rule with accepts_requests)."""

    def __init__(self, task_type_code: str) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "NOT_REQUESTABLE",
            f"No team takes requests for '{task_type_code}' work.",
            meta={"task_type_code": task_type_code},
        )


class TaskTemplateNotFoundError(DeliveryServiceError):
    def __init__(self, template_code: Optional[str] = None) -> None:
        message = (
            f"Task template '{template_code}' not found" if template_code is not None else "Task template not found"
        )
        super().__init__(status.HTTP_404_NOT_FOUND, "TASK_TEMPLATE_NOT_FOUND", message)


class ChecklistItemNotFoundError(DeliveryServiceError):
    def __init__(self, item_id: Optional[str] = None) -> None:
        message = f"Checklist item '{item_id}' not found" if item_id is not None else "Checklist item not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "CHECKLIST_ITEM_NOT_FOUND", message)


class HandoverNotFoundError(DeliveryServiceError):
    def __init__(self, handover_id: Optional[str] = None) -> None:
        message = f"Handover '{handover_id}' not found" if handover_id is not None else "Handover not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "HANDOVER_NOT_FOUND", message)


class TimeEntryNotFoundError(DeliveryServiceError):
    def __init__(self, entry_id: Optional[str] = None) -> None:
        message = f"Time entry '{entry_id}' not found" if entry_id is not None else "Time entry not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "TIME_ENTRY_NOT_FOUND", message)


class RecurringRuleNotFoundError(DeliveryServiceError):
    def __init__(self, rule_id: Optional[str] = None) -> None:
        message = f"Recurring task rule '{rule_id}' not found" if rule_id is not None else "Recurring task rule not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "RECURRING_RULE_NOT_FOUND", message)


# --- Conflict (409) --------------------------------------------------------


class DuplicateCodeError(DeliveryServiceError):
    """409: A record with the same code already exists in this organization."""

    def __init__(self, code: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DUPLICATE_CODE",
            f"A record with code '{code}' already exists in this organization.",
        )


class InvalidStateTransitionError(DeliveryServiceError):
    """409: The state machine does not allow this action from the record's current status."""

    def __init__(self, from_state: str, to_state: str, reason: Optional[str] = None) -> None:
        message = f"Cannot transition from '{from_state}' to '{to_state}'" + (f": {reason}" if reason else "")
        super().__init__(status.HTTP_409_CONFLICT, "INVALID_STATE_TRANSITION", message)


class VersionNotDraftError(DeliveryServiceError):
    """409: The version is published or retired."""

    def __init__(self, version_no: Any) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "VERSION_NOT_DRAFT",
            f"Version '{version_no}' is not a draft and can no longer be edited.",
        )


class BaselineChangeRequiresCrError(DeliveryServiceError):
    """409: Baseline dates/budget can't change directly after approval."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "BASELINE_CHANGE_REQUIRES_CR",
            "Baseline dates/budget can't change directly after approval; submit a change request instead.",
        )


class WorkUnitHasOpenItemsError(DeliveryServiceError):
    """409: Closing with open tasks, risks, change requests or incomplete milestones."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "WORK_UNIT_HAS_OPEN_ITEMS",
            "The work unit has open tasks, risks, change requests or incomplete milestones.",
        )


class DocumentScanPendingError(DeliveryServiceError):
    """409: Virus scan not finished (usually under 30 seconds). Retryable."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DOCUMENT_SCAN_PENDING",
            "One or more attached documents are still being scanned. Retry shortly.",
        )


class InstanceAlreadyRunningError(DeliveryServiceError):
    """409: One running instance per definition and subject."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "INSTANCE_ALREADY_RUNNING",
            "A running instance of this workflow definition already exists for this subject.",
        )


class TransitionNotAvailableError(DeliveryServiceError):
    """409: Unknown code, or not an outgoing transition of the active stage."""

    def __init__(self, transition_code: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "TRANSITION_NOT_AVAILABLE",
            f"Transition '{transition_code}' is unknown or not available from the active stage.",
        )


class TransitionConditionFailedError(DeliveryServiceError):
    """409: The JSON Logic condition evaluated to false."""

    def __init__(self, transition_code: str, reason: Optional[str] = None) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "TRANSITION_CONDITION_FAILED",
            reason or f"The condition guarding transition '{transition_code}' evaluated to false.",
            meta={"transition_code": transition_code},
        )


class InstanceNotRunningError(DeliveryServiceError):
    """409: Instance is on hold, waiting for approval, completed or cancelled."""

    def __init__(self, status_val: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "INSTANCE_NOT_RUNNING",
            f"Instance is not running (current status: '{status_val}').",
        )


class FieldNotEditableInStatusError(DeliveryServiceError):
    """409: For example changing estimate after completion."""

    def __init__(self, field: str, status_val: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "FIELD_NOT_EDITABLE_IN_STATUS",
            f"Field '{field}' cannot be changed while the task is '{status_val}'.",
        )


class DependenciesOpenError(DeliveryServiceError):
    """409: A finish-to-start dependency is still open."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DEPENDENCIES_OPEN",
            "A finish-to-start dependency of this task is still open.",
        )


class TaskChecklistIncompleteError(DeliveryServiceError):
    """409: Submit attempted with unchecked mandatory items."""

    def __init__(self, pending_items: Optional[list[str]] = None) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "TASK_CHECKLIST_INCOMPLETE",
            "Mandatory checklist items are not done.",
            meta={"pending_items": pending_items} if pending_items else None,
        )


class DailyMinutesExceededError(DeliveryServiceError):
    """422: Sum of the user's minutes for work_date would exceed 1440."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "DAILY_MINUTES_EXCEEDED",
            "The sum of this user's logged minutes for the day would exceed 1440.",
        )


class TimeEntryLockedError(DeliveryServiceError):
    """409: The week was approved and locked."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "TIME_ENTRY_LOCKED",
            "This time entry's week was approved and locked.",
        )


class DependencyCycleError(DeliveryServiceError):
    """409: The new dependency makes the graph cyclic."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DEPENDENCY_CYCLE",
            "Adding this dependency would create a cycle in the task graph.",
        )


class NotHandoverSenderError(DeliveryServiceError):
    """403: Only whoever sent a linked handover verifies or rejects its result (B12)."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN, "NOT_HANDOVER_SENDER", "Only whoever sent the handover decides on its result."
        )


class HandoverAlreadyOpenError(DeliveryServiceError):
    """409: Only one open handover per subject."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "HANDOVER_ALREADY_OPEN",
            "There is already an open handover for this subject.",
        )


class TaskAlreadyClaimedError(DeliveryServiceError):
    """409: Someone already took the task from the team's queue."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "TASK_ALREADY_CLAIMED",
            "Someone already took this task. Pick another one from the queue.",
        )


class BuiltInReadOnlyError(DeliveryServiceError):
    """409: Built-in types are shared by every organization and can't be changed."""

    def __init__(self, code: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "BUILT_IN_READ_ONLY",
            f"'{code}' is built in and can't be changed; create your own type instead.",
        )


class TimeEntryNotOwnError(DeliveryServiceError):
    """403: Only the person who logged time can remove it."""

    def __init__(self) -> None:
        super().__init__(status.HTTP_403_FORBIDDEN, "NOT_TIME_ENTRY_OWNER", "You can only remove time you logged yourself.")


# --- Validation (422) -------------------------------------------------------


class ValidationFailedError(DeliveryServiceError):
    """422: A request value the schema couldn't check (e.g. 'me' or a user id) is invalid."""

    def __init__(self, field: str, issue: str) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "VALIDATION_ERROR",
            "One or more fields are invalid.",
            details=[{"field": field, "issue": issue}],
        )


class TemplateInvalidError(DeliveryServiceError):
    """422: Structure fails the template JSON Schema."""

    def __init__(self, detail_msg: str = "Template structure fails validation.") -> None:
        super().__init__(status.HTTP_422_UNPROCESSABLE_ENTITY, "TEMPLATE_INVALID", detail_msg)


class TemplateRetiredError(DeliveryServiceError):
    """409: The template is retired, so no new project may start from it."""

    def __init__(self, template_code: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "TEMPLATE_RETIRED",
            f"Template '{template_code}' is retired; make it active again to start projects from it.",
        )


class TemplateNotPublishedError(DeliveryServiceError):
    """422: The requested template (or version) is not published."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "TEMPLATE_NOT_PUBLISHED",
            "The requested template, or version, is not published.",
        )


class ClientRequiredError(DeliveryServiceError):
    """422: The work unit type requires client_id."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "CLIENT_REQUIRED",
            "The work unit type requires client_id.",
        )


class NoApprovalPolicyError(DeliveryServiceError):
    """422: No active policy matches and the organization requires one."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "NO_APPROVAL_POLICY",
            "No active approval policy matches and the organization requires one.",
        )


class TemplateAlreadyInstalledError(DeliveryServiceError):
    """409: The project already has its template installed."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "TEMPLATE_ALREADY_INSTALLED",
            "This project already has a template installed: change its plan on the project instead.",
        )


class NotTeamHeadError(DeliveryServiceError):
    """403: Only the head of the project's team (or a unit above it) or its manager installs its template."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "NOT_TEAM_HEAD",
            "Only the head of the project's team, or the project's manager, sets up its plan.",
        )


class ProjectWorkflowsRemovedError(DeliveryServiceError):
    """422: Projects don't run workflows any more: a project's plan comes from its template."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "PROJECT_WORKFLOWS_REMOVED",
            "Projects don't run workflows any more: a project's milestones, stages and tasks come from its template.",
        )


class SubjectTypeMismatchError(DeliveryServiceError):
    """422: definition.subject_type differs from subject.type."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "SUBJECT_TYPE_MISMATCH",
            "The workflow definition's subject_type differs from the subject's type.",
        )


class SubjectNotFoundError(DeliveryServiceError):
    """422: subject.type is unknown, or the object does not exist or is not visible to you."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "SUBJECT_NOT_FOUND",
            "subject.type is unknown, or the object does not exist or is not visible to you.",
        )


class WorkflowVersionInvalidError(DeliveryServiceError):
    """422: Publish-time validation failed."""

    def __init__(self, issues: Optional[list[dict[str, Any]]] = None) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "WORKFLOW_VERSION_INVALID",
            "Publish-time validation failed.",
            details=issues,
        )


class AssigneeNotInUnitError(DeliveryServiceError):
    """422: Tasks are team-owned; with team assignment on, the assignee must belong to the team."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "ASSIGNEE_NOT_IN_UNIT",
            "Only an active member of the task's team can be given it.",
        )


class FeedbackRequiredError(DeliveryServiceError):
    """422: result=fail without feedback."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "FEEDBACK_REQUIRED",
            "Feedback is required when the review result is 'fail'.",
        )


class SameUnitError(DeliveryServiceError):
    """422: Handover to the same unit."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "SAME_UNIT",
            "from_unit_id and to_unit_id must be different units.",
        )


class TaskAttributesInvalidError(DeliveryServiceError):
    """422: A task's attributes don't fit its type's fields (wrong kind of value, a required one missing)."""

    def __init__(self, issues: list[dict[str, str]]) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "TASK_ATTRIBUTES_INVALID",
            "Some of the task's fields are missing or invalid.",
            details=issues,
        )


class TaskTypeArchivedError(DeliveryServiceError):
    """422: New tasks can't use an archived task type."""

    def __init__(self, code: str) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "TASK_TYPE_ARCHIVED",
            f"Task type '{code}' is archived and takes no new tasks.",
        )


class RRuleInvalidError(DeliveryServiceError):
    """422: Not a valid RFC 5545 RRULE, or it produces no occurrences."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "RRULE_INVALID",
            "rrule is not a valid RFC 5545 recurrence rule, or it produces no occurrences.",
        )


# --- Forbidden (403) --------------------------------------------------------


class NotHolderError(DeliveryServiceError):
    """403: Resume attempted by someone who neither put the task on hold, works on it, nor manages tasks."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "NOT_HOLDER",
            "Only whoever put the task on hold, its assignee or a task manager can resume it.",
        )


class NotAssigneeError(DeliveryServiceError):
    """403: Start/submit attempted by someone other than the assignee."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "NOT_ASSIGNEE",
            "Only the task's assignee can perform this action.",
        )


class TaskNotAboutRecordError(DeliveryServiceError):
    """422: The task chosen to finish with an activity is about another record."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "TASK_NOT_ABOUT_RECORD",
            "That task is about another record. Pick one of your tasks about this one.",
        )


class TaskNeedsReviewError(DeliveryServiceError):
    """409: A task that goes for review can't be finished from an activity; it is handed in from the task."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "TASK_NEEDS_REVIEW",
            "This task goes for review: hand it in from the task itself.",
        )


class PersonalTaskOwnOnlyError(DeliveryServiceError):
    """422: A task with no team was given to someone else."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "PERSONAL_TASK_OWN_ONLY",
            "A task with no team is your own: it can't be assigned to someone else.",
        )


class ReviewerRequiredError(DeliveryServiceError):
    """422: A personal task of a kind that goes for review was handed in with nobody to review it."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "REVIEWER_REQUIRED",
            "This kind of task goes for review: choose who will review it.",
        )


class ReviewerNotAllowedError(DeliveryServiceError):
    """422: The reviewer named is the task's own assignee, or not an active person of the company."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "REVIEWER_NOT_ALLOWED",
            "Choose someone else in the company to review it, not yourself.",
        )


class MakerCheckerRequiredError(DeliveryServiceError):
    """403: The caller did the work being checked; someone else must check it (the maker-checker setting)."""

    MESSAGE = "You did work on this task, so someone else must check it."

    def __init__(self) -> None:
        super().__init__(status.HTTP_403_FORBIDDEN, "MAKER_CHECKER_REQUIRED", self.MESSAGE)


class NotStageCheckerError(DeliveryServiceError):
    """403: The review stage names its checker, and the caller isn't them (B2)."""

    def __init__(self, message: str) -> None:
        super().__init__(status.HTTP_403_FORBIDDEN, "NOT_STAGE_CHECKER", message)


class NotReviewerError(DeliveryServiceError):
    """403: Caller is not the reviewer and lacks review permission in scope."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "NOT_REVIEWER",
            "Caller is not the task's reviewer and lacks review permission in scope.",
        )


# --- Linking a project to its contract ----------------------------------------


class WorkstreamFollowsProjectError(DeliveryServiceError):
    """422: A workstream takes its contract from its project; link the project instead."""

    def __init__(self, project_id: Optional[uuid.UUID] = None) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "WORKSTREAM_FOLLOWS_PROJECT",
            "A workstream follows its project's contract. Link the project instead.",
            meta={"project_id": str(project_id)} if project_id else None,
        )


class ProjectAlreadyHasContractError(DeliveryServiceError):
    """409: The project is linked to a contract already; it cannot be changed or removed."""

    def __init__(self, contract_id: uuid.UUID) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "PROJECT_ALREADY_HAS_CONTRACT",
            "This project is linked to a contract already.",
            meta={"contract_id": str(contract_id)},
        )


class ContractNotFoundError(DeliveryServiceError):
    """404: No such contract, or the caller may not see it."""

    def __init__(self) -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "CONTRACT_NOT_FOUND", "Contract not found")


class ContractCustomerMismatchError(DeliveryServiceError):
    """422: The contract belongs to another customer than the project."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "CONTRACT_CUSTOMER_MISMATCH",
            "The contract is for another customer than this project.",
        )


class ContractNotLinkableError(DeliveryServiceError):
    """409: Only a contract waiting for signature or running can be linked."""

    def __init__(self, contract_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CONTRACT_NOT_LINKABLE",
            f"A contract that is '{contract_status}' cannot be linked to a project.",
            meta={"status": contract_status},
        )


class ContractAlreadyHasProjectError(DeliveryServiceError):
    """409: Another project delivers this contract already."""

    def __init__(self, work_unit_id: uuid.UUID, code: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "CONTRACT_ALREADY_HAS_PROJECT",
            f"Project {code} is linked to this contract already.",
            meta={"work_unit_id": str(work_unit_id), "code": code},
        )


# --- Concurrency (412 / 428) ------------------------------------------------


class PreconditionRequiredError(DeliveryServiceError):
    """428: If-Match header with the current ETag is required for this update."""

    def __init__(self, message: str = "If-Match header with the current ETag is required for this update.") -> None:
        super().__init__(status.HTTP_428_PRECONDITION_REQUIRED, "PRECONDITION_REQUIRED", message)


class VersionConflictError(DeliveryServiceError):
    """412: If-Match did not match the record's current version."""

    def __init__(self, current_version: Any) -> None:
        super().__init__(
            status.HTTP_412_PRECONDITION_FAILED,
            "VERSION_CONFLICT",
            f"The resource was modified by another request. Current version is '{current_version}'.",
            meta={"current_version": current_version},
        )


# --- Document attachments & subject access ----------------------------------


class SubjectNotFoundError(DeliveryServiceError):
    """404: The requested subject record does not exist or is of an unknown type."""

    def __init__(self, subject_type: str = "record") -> None:
        super().__init__(status.HTTP_404_NOT_FOUND, "NOT_FOUND", f"No such '{subject_type}' record")


class SubjectLockedError(DeliveryServiceError):
    """409: The record is closed and no longer accepts documents."""

    def __init__(self, subject_type: str, current_status: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "SUBJECT_LOCKED",
            f"A {current_status} {subject_type.split('.')[-1]} no longer accepts documents.",
            meta={"status": current_status},
        )


# --- Boards ------------------------------------------------------------------


class BoardNotFoundError(DeliveryServiceError):
    def __init__(self, board_id: Optional[str] = None) -> None:
        message = f"Board '{board_id}' not found" if board_id is not None else "Board not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "BOARD_NOT_FOUND", message)


class BoardColumnNotFoundError(DeliveryServiceError):
    def __init__(self, column_id: Optional[str] = None) -> None:
        message = f"Column '{column_id}' is not on this board" if column_id is not None else "Column not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "BOARD_COLUMN_NOT_FOUND", message)


class BoardModuleNotFoundError(DeliveryServiceError):
    def __init__(self, module_id: Optional[str] = None) -> None:
        message = f"Module '{module_id}' is not on this board" if module_id is not None else "Module not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "BOARD_MODULE_NOT_FOUND", message)


class TaskNotInProjectError(DeliveryServiceError):
    """422: Only the board's own project's tasks can be linked to its modules."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            "TASK_NOT_IN_PROJECT",
            "Only this project's tasks can be linked to its modules.",
        )


class LastBoardColumnError(DeliveryServiceError):
    """409: A board keeps at least one column."""

    def __init__(self) -> None:
        super().__init__(status.HTTP_409_CONFLICT, "LAST_BOARD_COLUMN", "A board needs at least one column.")


class WorkBudgetsMovedError(DeliveryServiceError):
    """410: Project budgets now live in Management (`budgets`), not Delivery (`work_budgets`, C7)."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_410_GONE,
            "WORK_BUDGETS_MOVED",
            "Project budgets are now kept with the other budgets (/api/management/v1/budgets).",
            meta={"management_budgets_path": "/api/management/v1/budgets"},
        )


class SupportTicketNotFoundError(DeliveryServiceError):
    def __init__(self, ticket_id: Optional[str] = None) -> None:
        msg = f"Support ticket '{ticket_id}' not found" if ticket_id else "Support ticket not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "SUPPORT_TICKET_NOT_FOUND", msg)


class DevSprintNotFoundError(DeliveryServiceError):
    def __init__(self, sprint_id: Optional[str] = None) -> None:
        msg = f"Sprint '{sprint_id}' not found" if sprint_id else "Sprint not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "DEV_SPRINT_NOT_FOUND", msg)


class DevRequirementNotFoundError(DeliveryServiceError):
    def __init__(self, req_id: Optional[str] = None) -> None:
        msg = f"Requirement '{req_id}' not found" if req_id else "Requirement not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "DEV_REQUIREMENT_NOT_FOUND", msg)


class DevReleaseNotFoundError(DeliveryServiceError):
    def __init__(self, release_id: Optional[str] = None) -> None:
        msg = f"Release '{release_id}' not found" if release_id else "Release not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "DEV_RELEASE_NOT_FOUND", msg)


class QaTestCaseNotFoundError(DeliveryServiceError):
    def __init__(self, case_id: Optional[str] = None) -> None:
        msg = f"Test case '{case_id}' not found" if case_id else "Test case not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "QA_TEST_CASE_NOT_FOUND", msg)


class QaTestRunNotFoundError(DeliveryServiceError):
    def __init__(self, run_id: Optional[str] = None) -> None:
        msg = f"Test run '{run_id}' not found" if run_id else "Test run not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "QA_TEST_RUN_NOT_FOUND", msg)


class QaDefectNotFoundError(DeliveryServiceError):
    def __init__(self, defect_id: Optional[str] = None) -> None:
        msg = f"Defect '{defect_id}' not found" if defect_id else "Defect not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "QA_DEFECT_NOT_FOUND", msg)


# --- Admin deletion (client admin only) -------------------------------------


class ClientAdminRequiredError(DeliveryServiceError):
    """403: Only a client administrator may delete records."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_403_FORBIDDEN,
            "CLIENT_ADMIN_REQUIRED",
            "Only a client administrator can delete this.",
        )


class DeleteBlockedError(DeliveryServiceError):
    """409: Financial or signed contract records prevent deletion."""

    def __init__(self, blockers: list[Any], message: Optional[str] = None) -> None:
        serialized = [b.model_dump() if hasattr(b, "model_dump") else dict(b) for b in blockers]
        first = serialized[0]["message"] if serialized else "This record cannot be deleted."
        super().__init__(
            status.HTTP_409_CONFLICT,
            "DELETE_BLOCKED",
            message or first,
            meta={"blockers": serialized},
        )


class DeleteIncompleteError(DeliveryServiceError):
    """503: Cleanup in another service failed before local deletion."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "DELETE_INCOMPLETE",
            "Some linked records couldn't be removed. Nothing here was deleted; try again.",
        )


class AmcNotFoundError(DeliveryServiceError):
    """404: AMC not found in this organization."""

    def __init__(self, amc_id: Optional[str] = None) -> None:
        message = f"AMC '{amc_id}' not found" if amc_id else "AMC not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "AMC_NOT_FOUND", message)


class AmcClientMismatchError(DeliveryServiceError):
    """422: Ticket customer does not match the AMC customer."""

    def __init__(self) -> None:
        super().__init__(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "AMC_CLIENT_MISMATCH",
            "The ticket's customer does not match the chosen AMC's customer.",
        )


class KbCategoryNotFoundError(DeliveryServiceError):
    def __init__(self, category_id: Optional[str] = None) -> None:
        message = f"Knowledge category '{category_id}' not found" if category_id else "Knowledge category not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "KB_CATEGORY_NOT_FOUND", message)


class KbCategoryExistsError(DeliveryServiceError):
    def __init__(self, name: str) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "KB_CATEGORY_EXISTS",
            f"A knowledge category named '{name}' already exists.",
            meta={"name": name},
        )


class KbArticleNotFoundError(DeliveryServiceError):
    def __init__(self, article_id: Optional[str] = None) -> None:
        message = f"Knowledge article '{article_id}' not found" if article_id else "Knowledge article not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "KB_ARTICLE_NOT_FOUND", message)


class KbVersionConflictError(DeliveryServiceError):
    """409: Article version sent in PATCH does not match the current stored version."""

    def __init__(self, current_version: int) -> None:
        super().__init__(
            status.HTTP_409_CONFLICT,
            "VERSION_CONFLICT",
            f"The article was updated by someone else. Current version is {current_version}.",
            meta={"current_version": current_version},
        )


class StakeholderNotFoundError(DeliveryServiceError):
    def __init__(self, stakeholder_id: Optional[str] = None) -> None:
        message = f"Stakeholder '{stakeholder_id}' not found" if stakeholder_id else "Stakeholder not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "STAKEHOLDER_NOT_FOUND", message)


class LessonNotFoundError(DeliveryServiceError):
    def __init__(self, lesson_id: Optional[str] = None) -> None:
        message = f"Lesson '{lesson_id}' not found" if lesson_id else "Lesson not found"
        super().__init__(status.HTTP_404_NOT_FOUND, "LESSON_NOT_FOUND", message)
