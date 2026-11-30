"""
Ready-made workflows for tasks, one per common kind of work. A company installs one: it becomes
the company's own task workflow (published as version 1), which a task type can then follow
(services/task_workflows.py) and which the company may change in later versions. The templates
here never change what a company installed.

Every stage names the task status it stands for, and every template ends in done or cancelled,
so each is ready for task types as installed.

A template may say which team does a stage by a logical name (`team_refs`, e.g. DEV_TEAM for
Technical SEO's "Development assistance"). Installing it then needs `team_map`: each name to one
of the company's active units, checked with identity before anything is written. Those stages
are installed owned by that unit (`owner_unit_selector`), so the task moves to that team there.
A stage without a name stays with the task's own team.
"""
from dataclasses import dataclass, field
from typing import Mapping, Optional, Protocol
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import TemplateTeamInvalidError, TemplateTeamsMissingError, WorkflowTemplateNotFoundError
from schemas.workflows import (
    StageDef,
    TransitionDef,
    WorkflowDefinitionCreate,
    WorkflowDefinitionResponse,
    WorkflowTemplateInstall,
    WorkflowTemplateResponse,
    WorkflowTemplateStage,
    WorkflowVersionContent,
)
from services.workflows import (
    create_workflow_definition,
    create_workflow_version,
    definition_response,
    get_definition_by_code,
    publish_workflow_version,
)

TASK_SUBJECT = "task.task"


class UnitDirectory(Protocol):
    """The company's units and people: identity, through `IdentityClient`."""

    async def org_units(self, organization_id: uuid.UUID, unit_ids: list[uuid.UUID]) -> dict: ...

    async def people(self, organization_id: uuid.UUID, unit_id=None, user_id=None) -> list: ...


@dataclass(frozen=True)
class Template:
    code: str
    name: str
    discipline: str
    summary: str
    # (code, name, stage type, status category), in order.
    stages: tuple[tuple[str, str, str, str], ...]
    # (code, name, from stage, to stage)
    steps: tuple[tuple[str, str, str, str], ...]
    # Stage code -> the logical team doing it (e.g. "DEV_TEAM"), mapped to a unit on install.
    team_refs: Mapping[str, str] = field(default_factory=dict)

    @property
    def required_refs(self) -> list[str]:
        return sorted(set(self.team_refs.values()))

    def content(self, team_map: Optional[Mapping[str, uuid.UUID]] = None) -> WorkflowVersionContent:
        team_map = team_map or {}

        def owner(stage_code: str) -> dict:
            ref = self.team_refs.get(stage_code)
            return {"unit_id": str(team_map[ref])} if ref else {}

        return WorkflowVersionContent(
            stages=[
                StageDef(
                    code=code, name=name, seq=seq, stage_type=stage_type, status_category=category,
                    owner_unit_selector=owner(code),
                )
                for seq, (code, name, stage_type, category) in enumerate(self.stages, start=1)
            ],
            transitions=[
                TransitionDef(code=code, name=name, from_=source, to=target, trigger_type="manual")
                for code, name, source, target in self.steps
            ],
        )


TEMPLATES = (
    Template(
        code="bug-fix",
        name="Bug fix",
        discipline="software",
        summary="Reported, fixed, then verified by someone else before it counts as fixed.",
        stages=(
            ("reported", "Reported", "start", "open"),
            ("fixing", "Fixing", "normal", "in_progress"),
            ("verifying", "Verifying", "normal", "in_review"),
            ("fixed", "Fixed", "end", "done"),
            ("wont_fix", "Won't fix", "end", "cancelled"),
        ),
        steps=(
            ("start_fix", "Start fixing", "reported", "fixing"),
            ("decline", "Won't fix", "reported", "wont_fix"),
            ("ready", "Ready to verify", "fixing", "verifying"),
            ("still_broken", "Still broken", "verifying", "fixing"),
            ("verified", "Verified", "verifying", "fixed"),
        ),
    ),
    Template(
        code="feature",
        name="Feature",
        discipline="software",
        summary="Planned, built, code-reviewed and tested before it ships.",
        stages=(
            ("planned", "Planned", "start", "open"),
            ("building", "Building", "normal", "in_progress"),
            ("code_review", "Code review", "normal", "in_review"),
            ("testing", "Testing", "normal", "in_review"),
            ("shipped", "Shipped", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start building", "planned", "building"),
            ("drop", "Drop", "planned", "dropped"),
            ("request_review", "Request review", "building", "code_review"),
            ("request_changes", "Request changes", "code_review", "building"),
            ("approve", "Approve", "code_review", "testing"),
            ("failed", "Failed testing", "testing", "building"),
            ("ship", "Ship", "testing", "shipped"),
        ),
    ),
    Template(
        code="creative-deliverable",
        name="Creative deliverable",
        discipline="creative",
        summary="From the brief to a draft, reviewed inside the team and then by the client.",
        stages=(
            ("brief", "Brief", "start", "open"),
            ("drafting", "Drafting", "normal", "in_progress"),
            ("internal_review", "Internal review", "normal", "in_review"),
            ("client_review", "Client review", "normal", "in_review"),
            ("approved", "Approved", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start drafting", "brief", "drafting"),
            ("drop", "Drop", "brief", "dropped"),
            ("share", "Share for review", "drafting", "internal_review"),
            ("needs_changes", "Needs changes", "internal_review", "drafting"),
            ("send_to_client", "Send to the client", "internal_review", "client_review"),
            ("client_changes", "Client wants changes", "client_review", "drafting"),
            ("client_approved", "Client approved", "client_review", "approved"),
        ),
    ),
    Template(
        code="service-ticket",
        name="Service ticket",
        discipline="operations",
        summary="Picked up, worked and resolved; or closed when there is nothing to do.",
        stages=(
            ("new", "New", "start", "open"),
            ("working", "Working on it", "normal", "in_progress"),
            ("resolved", "Resolved", "end", "done"),
            ("closed", "Closed without action", "end", "cancelled"),
        ),
        steps=(
            ("pick_up", "Pick up", "new", "working"),
            ("close", "Close without action", "new", "closed"),
            ("resolve", "Resolve", "working", "resolved"),
        ),
    ),
    Template(
        code="field-work-order",
        name="Field work order",
        discipline="operations",
        summary="Scheduled, worked on site, then signed off by the customer.",
        stages=(
            ("scheduled", "Scheduled", "start", "open"),
            ("on_site", "On site", "normal", "in_progress"),
            ("sign_off", "Customer sign-off", "normal", "in_review"),
            ("completed", "Completed", "end", "done"),
            ("cancelled", "Cancelled", "end", "cancelled"),
        ),
        steps=(
            ("arrive", "Arrive on site", "scheduled", "on_site"),
            ("cancel", "Cancel the visit", "scheduled", "cancelled"),
            ("finish", "Work finished", "on_site", "sign_off"),
            ("another_visit", "Needs another visit", "sign_off", "on_site"),
            ("signed", "Signed off", "sign_off", "completed"),
        ),
    ),
    Template(
        code="do-and-review",
        name="Do and review",
        discipline="general",
        summary="Any work someone else checks before it is done.",
        stages=(
            ("to_do", "To do", "start", "open"),
            ("doing", "Doing", "normal", "in_progress"),
            ("review", "Review", "normal", "in_review"),
            ("done", "Done", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start", "to_do", "doing"),
            ("drop", "Drop", "to_do", "dropped"),
            ("hand_in", "Hand in", "doing", "review"),
            ("send_back", "Send back", "review", "doing"),
            ("approve", "Approve", "review", "done"),
        ),
    ),
    # ---------------------------------------------------------------- Department library (B4)
    # ---------------------------------------------------------------- SEO
    Template(
        code="seo-audit", name="SEO audit", discipline="digital_marketing",
        summary="Crawl the site, analyse it, write the findings, and have them reviewed.",
        stages=(
            ("crawling", "Website crawling", "start", "open"),
            ("technical", "Technical analysis", "normal", "in_progress"),
            ("onpage", "On-page analysis", "normal", "in_progress"),
            ("findings", "Findings", "normal", "in_progress"),
            ("review", "Review", "normal", "in_review"),
            ("completed", "Completed", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start crawling", "crawling", "technical"),
            ("drop", "Drop", "crawling", "dropped"),
            ("to_onpage", "Technical done", "technical", "onpage"),
            ("to_findings", "On-page done", "onpage", "findings"),
            ("hand_in", "Hand in for review", "findings", "review"),
            ("send_back", "Send back", "review", "findings"),
            ("approve", "Approve", "review", "completed"),
        ),
    ),
    Template(
        code="seo-keyword-research", name="Keyword research", discipline="digital_marketing",
        summary="Research, competitor analysis and keyword mapping, approved before use.",
        stages=(
            ("research", "Research", "start", "open"),
            ("competitors", "Competitor analysis", "normal", "in_progress"),
            ("mapping", "Keyword mapping", "normal", "in_progress"),
            ("review", "Review", "normal", "in_review"),
            ("approved", "Approved", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start research", "research", "competitors"),
            ("drop", "Drop", "research", "dropped"),
            ("to_mapping", "Competitors done", "competitors", "mapping"),
            ("hand_in", "Hand in for review", "mapping", "review"),
            ("send_back", "Send back", "review", "mapping"),
            ("approve", "Approve", "review", "approved"),
        ),
    ),
    Template(
        code="seo-on-page", name="On-page SEO", discipline="digital_marketing",
        summary="Pick the page, map keywords, optimise, review, implement and verify.",
        stages=(
            ("page", "Page selection", "start", "open"),
            ("mapping", "Keyword mapping", "normal", "in_progress"),
            ("optimising", "Optimisation", "normal", "in_progress"),
            ("review", "Review", "normal", "in_review"),
            ("implementing", "Implementation", "normal", "in_progress"),
            ("verifying", "Verification", "normal", "in_review"),
            ("completed", "Completed", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start", "page", "mapping"),
            ("drop", "Drop", "page", "dropped"),
            ("to_optimise", "Keywords mapped", "mapping", "optimising"),
            ("hand_in", "Hand in for review", "optimising", "review"),
            ("send_back", "Send back", "review", "optimising"),
            ("approve", "Approve", "review", "implementing"),
            ("implemented", "Implemented", "implementing", "verifying"),
            ("not_live", "Not live yet", "verifying", "implementing"),
            ("verified", "Verified", "verifying", "completed"),
        ),
    ),
    Template(
        code="seo-technical", name="Technical SEO", discipline="digital_marketing",
        summary="Find the issue, plan the fix, fix it (SEO or Development), test and verify.",
        stages=(
            ("identified", "Issue identified", "start", "open"),
            ("analysis", "Analysis", "normal", "in_progress"),
            ("planning", "Fix planning", "normal", "in_progress"),
            ("dev_assist", "Development assistance", "normal", "in_progress"),
            ("implementing", "Implementation", "normal", "in_progress"),
            ("dev_testing", "Testing", "normal", "in_review"),
            ("seo_verify", "SEO verification", "normal", "in_review"),
            ("review", "Review", "normal", "in_review"),
            ("completed", "Completed", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start analysis", "identified", "analysis"),
            ("drop", "Drop", "identified", "dropped"),
            ("to_plan", "Analysis done", "analysis", "planning"),
            ("seo_fix", "SEO fixes it directly", "planning", "implementing"),
            ("needs_dev", "Needs development", "planning", "dev_assist"),
            ("dev_done", "Development done", "dev_assist", "dev_testing"),
            ("seo_done", "Fix done", "implementing", "dev_testing"),
            ("test_failed", "Test failed", "dev_testing", "implementing"),
            ("tested", "Tested", "dev_testing", "seo_verify"),
            ("not_fixed", "Not fixed", "seo_verify", "implementing"),
            ("verified", "Verified", "seo_verify", "review"),
            ("send_back", "Send back", "review", "implementing"),
            ("approve", "Approve", "review", "completed"),
        ),
        team_refs={
            "identified": "SEO_TEAM",
            "analysis": "SEO_TEAM",
            "planning": "SEO_TEAM",
            "dev_assist": "DEV_TEAM",
            "implementing": "SEO_TEAM",
            "dev_testing": "DEV_TEAM",
            "seo_verify": "SEO_TEAM",
            "review": "SEO_TEAM",
            "completed": "SEO_TEAM",
            "dropped": "SEO_TEAM",
        },
    ),
    Template(
        code="seo-off-page", name="Off-page SEO", discipline="digital_marketing",
        summary="Find prospects, check their quality, reach out, follow up, verify the link and report.",
        stages=(
            ("research", "Prospect research", "start", "open"),
            ("quality", "Quality assessment", "normal", "in_progress"),
            ("outreach", "Outreach", "normal", "in_progress"),
            ("followup", "Follow-up", "normal", "in_progress"),
            ("verifying", "Verification", "normal", "in_review"),
            ("reporting", "Reporting", "normal", "in_progress"),
            ("completed", "Completed", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start research", "research", "quality"),
            ("drop", "Drop", "research", "dropped"),
            ("approved_prospect", "Prospect is good", "quality", "outreach"),
            ("reject_prospect", "Not suitable", "quality", "dropped"),
            ("sent", "Outreach sent", "outreach", "followup"),
            ("link_live", "Link is live", "followup", "verifying"),
            ("no_reply", "No reply, try again", "followup", "outreach"),
            ("not_live", "Not live", "verifying", "followup"),
            ("verified", "Verified", "verifying", "reporting"),
            ("reported", "Reported", "reporting", "completed"),
        ),
    ),
    Template(
        code="seo-content", name="SEO content", discipline="digital_marketing",
        summary="Topic, keywords, brief, writing, SEO review, approval and publishing.",
        stages=(
            ("topic", "Topic", "start", "open"),
            ("keywords", "Keyword research", "normal", "in_progress"),
            ("brief", "Content brief", "normal", "in_progress"),
            ("writing", "Writing", "normal", "in_progress"),
            ("seo_review", "SEO review", "normal", "in_review"),
            ("approval", "Approval", "normal", "in_review"),
            ("publishing", "Publishing", "normal", "in_progress"),
            ("published", "Published", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start", "topic", "keywords"),
            ("drop", "Drop", "topic", "dropped"),
            ("to_brief", "Keywords ready", "keywords", "brief"),
            ("to_writing", "Brief ready", "brief", "writing"),
            ("hand_in", "Hand in for SEO review", "writing", "seo_review"),
            ("send_back", "Send back", "seo_review", "writing"),
            ("seo_ok", "SEO approved", "seo_review", "approval"),
            ("rework", "Needs changes", "approval", "writing"),
            ("approved", "Approved", "approval", "publishing"),
            ("publish", "Published", "publishing", "published"),
        ),
        team_refs={
            "topic": "SEO_TEAM",
            "keywords": "SEO_TEAM",
            "brief": "SEO_TEAM",
            "writing": "CONTENT_TEAM",
            "seo_review": "SEO_TEAM",
            "approval": "SEO_TEAM",
            "publishing": "SEO_TEAM",
            "published": "SEO_TEAM",
            "dropped": "SEO_TEAM",
        },
    ),
    Template(
        code="seo-reporting", name="SEO report", discipline="digital_marketing",
        summary="Collect data, analyse rankings and traffic, prepare, review and submit to the client.",
        stages=(
            ("collect", "Data collection", "start", "open"),
            ("ranking", "Ranking analysis", "normal", "in_progress"),
            ("traffic", "Traffic analysis", "normal", "in_progress"),
            ("preparing", "Report preparation", "normal", "in_progress"),
            ("review", "Review", "normal", "in_review"),
            ("submitted", "Submitted to client", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start", "collect", "ranking"),
            ("drop", "Drop", "collect", "dropped"),
            ("to_traffic", "Rankings done", "ranking", "traffic"),
            ("to_report", "Traffic done", "traffic", "preparing"),
            ("hand_in", "Hand in for review", "preparing", "review"),
            ("send_back", "Send back", "review", "preparing"),
            ("submit", "Submit to client", "review", "submitted"),
        ),
    ),
    # ---------------------------------------------------------------- Social media
    Template(
        code="social-media-post", name="Social media post", discipline="digital_marketing",
        summary="Caption, design and marketing checks, client approval, then scheduled, published and verified.",
        stages=(
            ("requirement", "Requirement", "start", "open"),
            ("caption", "Caption writing", "normal", "in_progress"),
            ("content_review", "Content review", "normal", "in_review"),
            ("design", "Graphic design", "normal", "in_progress"),
            ("design_review", "Design review", "normal", "in_review"),
            ("marketing_review", "Marketing review", "normal", "in_review"),
            ("client_approval", "Client approval", "normal", "in_review"),
            ("scheduling", "Scheduling", "normal", "in_progress"),
            ("publishing", "Publishing", "normal", "in_progress"),
            ("verifying", "Verification", "normal", "in_review"),
            ("completed", "Completed", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start caption", "requirement", "caption"),
            ("drop", "Drop", "requirement", "dropped"),
            ("caption_done", "Caption ready", "caption", "content_review"),
            ("caption_changes", "Caption needs changes", "content_review", "caption"),
            ("content_ok", "Content approved", "content_review", "design"),
            ("design_done", "Design ready", "design", "design_review"),
            ("design_changes", "Design needs changes", "design_review", "design"),
            ("design_ok", "Design approved", "design_review", "marketing_review"),
            ("marketing_changes", "Marketing wants changes", "marketing_review", "design"),
            ("needs_client", "Send to client", "marketing_review", "client_approval"),
            ("no_client", "No client approval needed", "marketing_review", "scheduling"),
            ("client_changes", "Client wants changes", "client_approval", "design"),
            ("client_ok", "Client approved", "client_approval", "scheduling"),
            ("scheduled", "Scheduled", "scheduling", "publishing"),
            ("published", "Published", "publishing", "verifying"),
            ("not_live", "Not live", "verifying", "publishing"),
            ("verified", "Verified", "verifying", "completed"),
        ),
        team_refs={
            "requirement": "SOCIAL_TEAM",
            "caption": "CONTENT_TEAM",
            "content_review": "CONTENT_TEAM",
            "design": "DESIGN_TEAM",
            "design_review": "DESIGN_TEAM",
            "marketing_review": "SOCIAL_TEAM",
            "client_approval": "SOCIAL_TEAM",
            "scheduling": "SOCIAL_TEAM",
            "publishing": "SOCIAL_TEAM",
            "verifying": "SOCIAL_TEAM",
            "completed": "SOCIAL_TEAM",
            "dropped": "SOCIAL_TEAM",
        },
    ),
    # ---------------------------------------------------------------- Paid ads
    Template(
        code="google-ads", name="Google Ads campaign", discipline="digital_marketing",
        summary="Research, strategy, budget approval, setup, tracking check, launch, monitor and report.",
        stages=(
            ("requirement", "Requirement", "start", "open"),
            ("research", "Research", "normal", "in_progress"),
            ("strategy", "Strategy", "normal", "in_progress"),
            ("budget", "Budget approval", "normal", "in_review"),
            ("setup", "Campaign setup", "normal", "in_progress"),
            ("creative", "Creative", "normal", "in_progress"),
            ("tracking", "Tracking verification", "normal", "in_review"),
            ("review", "Review", "normal", "in_review"),
            ("launched", "Launched, monitoring", "normal", "in_progress"),
            ("reporting", "Optimisation and reporting", "normal", "in_progress"),
            ("completed", "Completed", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start research", "requirement", "research"),
            ("drop", "Drop", "requirement", "dropped"),
            ("to_strategy", "Research done", "research", "strategy"),
            ("to_budget", "Strategy ready", "strategy", "budget"),
            ("budget_no", "Budget not approved", "budget", "strategy"),
            ("budget_ok", "Budget approved", "budget", "setup"),
            ("needs_creative", "Needs creative", "setup", "creative"),
            ("creative_done", "Creative ready", "creative", "setup"),
            ("to_tracking", "Setup done", "setup", "tracking"),
            ("tracking_bad", "Tracking not working", "tracking", "setup"),
            ("tracking_ok", "Tracking verified", "tracking", "review"),
            ("send_back", "Send back", "review", "setup"),
            ("launch", "Launch", "review", "launched"),
            ("to_report", "Monitoring done", "launched", "reporting"),
            ("optimise", "Needs optimisation", "reporting", "launched"),
            ("reported", "Reported", "reporting", "completed"),
        ),
        team_refs={
            "requirement": "GOOGLE_ADS_TEAM",
            "research": "GOOGLE_ADS_TEAM",
            "strategy": "GOOGLE_ADS_TEAM",
            "budget": "GOOGLE_ADS_TEAM",
            "setup": "GOOGLE_ADS_TEAM",
            "creative": "DESIGN_TEAM",
            "tracking": "GOOGLE_ADS_TEAM",
            "review": "GOOGLE_ADS_TEAM",
            "launched": "GOOGLE_ADS_TEAM",
            "reporting": "GOOGLE_ADS_TEAM",
            "completed": "GOOGLE_ADS_TEAM",
            "dropped": "GOOGLE_ADS_TEAM",
        },
    ),
    Template(
        code="meta-ads", name="Meta Ads campaign", discipline="digital_marketing",
        summary="Audience research, strategy, creative, setup, review, launch, optimise and report.",
        stages=(
            ("requirement", "Requirement", "start", "open"),
            ("audience", "Audience research", "normal", "in_progress"),
            ("strategy", "Strategy", "normal", "in_progress"),
            ("creative", "Creative production", "normal", "in_progress"),
            ("setup", "Campaign setup", "normal", "in_progress"),
            ("review", "Review", "normal", "in_review"),
            ("launched", "Launched, optimising", "normal", "in_progress"),
            ("reporting", "Reporting", "normal", "in_progress"),
            ("completed", "Completed", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start research", "requirement", "audience"),
            ("drop", "Drop", "requirement", "dropped"),
            ("to_strategy", "Audience ready", "audience", "strategy"),
            ("to_creative", "Strategy ready", "strategy", "creative"),
            ("to_setup", "Creative ready", "creative", "setup"),
            ("hand_in", "Hand in for review", "setup", "review"),
            ("send_back", "Send back", "review", "setup"),
            ("launch", "Launch", "review", "launched"),
            ("to_report", "Optimisation done", "launched", "reporting"),
            ("reported", "Reported", "reporting", "completed"),
        ),
        team_refs={
            "requirement": "META_ADS_TEAM",
            "audience": "META_ADS_TEAM",
            "strategy": "META_ADS_TEAM",
            "creative": "DESIGN_TEAM",
            "setup": "META_ADS_TEAM",
            "review": "META_ADS_TEAM",
            "launched": "META_ADS_TEAM",
            "reporting": "META_ADS_TEAM",
            "completed": "META_ADS_TEAM",
            "dropped": "META_ADS_TEAM",
        },
    ),
    # ---------------------------------------------------------------- Content writing
    Template(
        code="content-writing", name="Content writing", discipline="creative",
        summary="Research, outline, write, edit, review and approve before delivery or publishing.",
        stages=(
            ("requirement", "Requirement", "start", "open"),
            ("research", "Research", "normal", "in_progress"),
            ("outline", "Outline", "normal", "in_progress"),
            ("writing", "Writing", "normal", "in_progress"),
            ("editing", "Editing", "normal", "in_review"),
            ("review", "Review", "normal", "in_review"),
            ("delivered", "Delivered", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start research", "requirement", "research"),
            ("drop", "Drop", "requirement", "dropped"),
            ("to_outline", "Research done", "research", "outline"),
            ("to_write", "Outline ready", "outline", "writing"),
            ("to_edit", "Draft ready", "writing", "editing"),
            ("edit_back", "Needs rewrite", "editing", "writing"),
            ("to_review", "Edited", "editing", "review"),
            ("send_back", "Send back", "review", "writing"),
            ("approve", "Approve and deliver", "review", "delivered"),
        ),
    ),
    # ---------------------------------------------------------------- Sales to delivery
    Template(
        code="department-handoff", name="Department handoff", discipline="sales",
        summary="After a deal is won: share the requirement with the delivery team and confirm they accepted it.",
        stages=(
            ("won", "Deal won", "start", "open"),
            ("briefing", "Preparing the handoff", "normal", "in_progress"),
            ("accepting", "Delivery team accepts", "normal", "in_review"),
            ("handed_over", "Handed over", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start handoff", "won", "briefing"),
            ("drop", "Drop", "won", "dropped"),
            ("share", "Share with the team", "briefing", "accepting"),
            ("more_info", "Needs more detail", "accepting", "briefing"),
            ("accept", "Team accepts", "accepting", "handed_over"),
        ),
    ),
    # ---------------------------------------------------------------- Sales
    Template(
        code="sales-follow-up", name="Client follow-up", discipline="sales",
        summary="A follow-up that is due, done, and its result recorded.",
        stages=(
            ("due", "Follow-up due", "start", "open"),
            ("contacting", "Contacting the client", "normal", "in_progress"),
            ("recorded", "Result recorded", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start", "due", "contacting"),
            ("drop", "Drop", "due", "dropped"),
            ("reschedule", "Client asked to call later", "contacting", "due"),
            ("record", "Result recorded", "contacting", "recorded"),
        ),
    ),
    Template(
        code="sales-meeting", name="Client meeting", discipline="sales",
        summary="Scheduled, held, requirements written down and checked by the sales head.",
        stages=(
            ("scheduled", "Meeting scheduled", "start", "open"),
            ("meeting", "Meeting", "normal", "in_progress"),
            ("notes", "Requirements and notes", "normal", "in_progress"),
            ("review", "Review", "normal", "in_review"),
            ("completed", "Completed", "end", "done"),
            ("cancelled", "Cancelled", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start meeting", "scheduled", "meeting"),
            ("cancel", "Cancel", "scheduled", "cancelled"),
            ("held", "Meeting held", "meeting", "notes"),
            ("hand_in", "Hand in notes", "notes", "review"),
            ("send_back", "Send back", "review", "notes"),
            ("approve", "Approve", "review", "completed"),
        ),
    ),
    Template(
        code="sales-renewal", name="Renewal", discipline="sales",
        summary="A renewal that is due: contact, quote, negotiate, confirm; or lost.",
        stages=(
            ("due", "Renewal due", "start", "open"),
            ("contacting", "Contacting the client", "normal", "in_progress"),
            ("quotation", "Quotation", "normal", "in_progress"),
            ("negotiation", "Negotiation", "normal", "in_progress"),
            ("confirmation", "Confirmation", "normal", "in_review"),
            ("renewed", "Renewed", "end", "done"),
            ("lost", "Lost", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start", "due", "contacting"),
            ("to_quote", "Client wants to renew", "contacting", "quotation"),
            ("not_renewing", "Not renewing", "contacting", "lost"),
            ("to_negotiate", "Quotation sent", "quotation", "negotiation"),
            ("revise", "Revise quotation", "negotiation", "quotation"),
            ("to_confirm", "Agreed", "negotiation", "confirmation"),
            ("fell_through", "Fell through", "negotiation", "lost"),
            ("reopen", "Not confirmed yet", "confirmation", "negotiation"),
            ("confirm", "Confirmed", "confirmation", "renewed"),
        ),
    ),
    # ---------------------------------------------------------------- Software development
    Template(
        code="dev-project", name="Software project", discipline="software",
        summary="Requirement to handover: analysis, planning, design, build, code review, QA, client UAT and deployment.",
        stages=(
            ("requirement", "Requirement", "start", "open"),
            ("analysis", "Analysis", "normal", "in_progress"),
            ("planning", "Planning", "normal", "in_progress"),
            ("design", "Design", "normal", "in_progress"),
            ("development", "Development", "normal", "in_progress"),
            ("code_review", "Code review", "normal", "in_review"),
            ("qa", "QA", "normal", "in_review"),
            ("uat", "Client UAT", "normal", "in_review"),
            ("deployment", "Deployment", "normal", "in_progress"),
            ("handed_over", "Handed over", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start analysis", "requirement", "analysis"),
            ("drop", "Drop", "requirement", "dropped"),
            ("to_plan", "Analysis done", "analysis", "planning"),
            ("to_design", "Plan ready", "planning", "design"),
            ("to_dev", "Design approved", "design", "development"),
            ("request_review", "Request code review", "development", "code_review"),
            ("review_changes", "Request changes", "code_review", "development"),
            ("to_qa", "Code approved", "code_review", "qa"),
            ("qa_failed", "QA failed", "qa", "development"),
            ("to_uat", "QA passed", "qa", "uat"),
            ("uat_changes", "Client wants changes", "uat", "development"),
            ("to_deploy", "Client accepted", "uat", "deployment"),
            ("handover", "Deployed and handed over", "deployment", "handed_over"),
        ),
        team_refs={
            "requirement": "DEV_TEAM",
            "analysis": "DEV_TEAM",
            "planning": "DEV_TEAM",
            "design": "DEV_TEAM",
            "development": "DEV_TEAM",
            "code_review": "DEV_TEAM",
            "qa": "QA_TEAM",
            "uat": "DEV_TEAM",
            "deployment": "DEV_TEAM",
            "handed_over": "DEV_TEAM",
            "dropped": "DEV_TEAM",
        },
    ),
    Template(
        code="dev-feature", name="Feature with verification", discipline="software",
        summary="Requirement, development, code review, testing and verification before it is completed.",
        stages=(
            ("requirement", "Requirement", "start", "open"),
            ("development", "Development", "normal", "in_progress"),
            ("code_review", "Code review", "normal", "in_review"),
            ("testing", "Testing", "normal", "in_review"),
            ("verification", "Verification", "normal", "in_review"),
            ("completed", "Completed", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start development", "requirement", "development"),
            ("drop", "Drop", "requirement", "dropped"),
            ("request_review", "Request review", "development", "code_review"),
            ("request_changes", "Request changes", "code_review", "development"),
            ("approve", "Approve code", "code_review", "testing"),
            ("failed", "Failed testing", "testing", "development"),
            ("tested", "Tested", "testing", "verification"),
            ("not_ok", "Not as required", "verification", "development"),
            ("verified", "Verified", "verification", "completed"),
        ),
        team_refs={
            "requirement": "DEV_TEAM",
            "development": "DEV_TEAM",
            "code_review": "DEV_TEAM",
            "testing": "QA_TEAM",
            "verification": "DEV_TEAM",
            "completed": "DEV_TEAM",
            "dropped": "DEV_TEAM",
        },
    ),
    Template(
        code="dev-bug", name="Bug with retest", discipline="software",
        summary="Reported, investigated, fixed, retested and verified before it is closed.",
        stages=(
            ("reported", "Reported", "start", "open"),
            ("investigation", "Investigation", "normal", "in_progress"),
            ("fixing", "Fixing", "normal", "in_progress"),
            ("retesting", "Retesting", "normal", "in_review"),
            ("verification", "Verification", "normal", "in_review"),
            ("closed", "Closed", "end", "done"),
            ("wont_fix", "Won't fix", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start investigating", "reported", "investigation"),
            ("decline", "Won't fix", "reported", "wont_fix"),
            ("found", "Cause found", "investigation", "fixing"),
            ("not_a_bug", "Not a bug", "investigation", "wont_fix"),
            ("fixed", "Fix ready", "fixing", "retesting"),
            ("still_broken", "Still broken", "retesting", "fixing"),
            ("retested", "Retest passed", "retesting", "verification"),
            ("reopen", "Not verified", "verification", "fixing"),
            ("verified", "Verified and closed", "verification", "closed"),
        ),
        team_refs={
            "reported": "DEV_TEAM",
            "investigation": "DEV_TEAM",
            "fixing": "DEV_TEAM",
            "retesting": "QA_TEAM",
            "verification": "DEV_TEAM",
            "closed": "DEV_TEAM",
            "wont_fix": "DEV_TEAM",
        },
    ),
    Template(
        code="dev-change-request", name="Change request", discipline="software",
        summary="A client change: assess, get approval, build, test.",
        stages=(
            ("requested", "Requested", "start", "open"),
            ("impact", "Impact analysis", "normal", "in_progress"),
            ("approval", "Approval", "normal", "in_review"),
            ("implementing", "Implementation", "normal", "in_progress"),
            ("testing", "Testing", "normal", "in_review"),
            ("completed", "Completed", "end", "done"),
            ("rejected", "Rejected", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start analysis", "requested", "impact"),
            ("to_approval", "Impact assessed", "impact", "approval"),
            ("reject", "Reject", "approval", "rejected"),
            ("rethink", "Needs more analysis", "approval", "impact"),
            ("approve", "Approve", "approval", "implementing"),
            ("to_test", "Built", "implementing", "testing"),
            ("failed", "Failed testing", "testing", "implementing"),
            ("done", "Tested", "testing", "completed"),
        ),
        team_refs={
            "requested": "DEV_TEAM",
            "impact": "DEV_TEAM",
            "approval": "DEV_TEAM",
            "implementing": "DEV_TEAM",
            "testing": "QA_TEAM",
            "completed": "DEV_TEAM",
            "rejected": "DEV_TEAM",
        },
    ),
    Template(
        code="dev-deployment", name="Deployment", discipline="software",
        summary="Planned, checked, deployed and verified; or rolled back.",
        stages=(
            ("planned", "Planned", "start", "open"),
            ("pre_checks", "Pre-checks", "normal", "in_progress"),
            ("deploying", "Deploying", "normal", "in_progress"),
            ("verifying", "Verification", "normal", "in_review"),
            ("completed", "Completed", "end", "done"),
            ("rolled_back", "Rolled back", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start checks", "planned", "pre_checks"),
            ("go", "Checks passed", "pre_checks", "deploying"),
            ("deployed", "Deployed", "deploying", "verifying"),
            ("roll_back", "Roll back", "verifying", "rolled_back"),
            ("verified", "Verified", "verifying", "completed"),
        ),
    ),
    # ---------------------------------------------------------------- QA
    Template(
        code="qa-testing", name="QA testing", discipline="software",
        summary="Test preparation, testing, defects to Development, retest and QA verification.",
        stages=(
            ("assigned", "Testing assigned", "start", "open"),
            ("preparation", "Test preparation", "normal", "in_progress"),
            ("testing", "Testing", "normal", "in_progress"),
            ("defects", "Defect reporting", "normal", "in_progress"),
            ("dev_fix", "Development fix", "normal", "in_progress"),
            ("retesting", "Retesting", "normal", "in_progress"),
            ("verification", "QA verification", "normal", "in_review"),
            ("completed", "Completed", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start preparation", "assigned", "preparation"),
            ("drop", "Drop", "assigned", "dropped"),
            ("to_test", "Ready to test", "preparation", "testing"),
            ("found_defects", "Defects found", "testing", "defects"),
            ("all_passed", "Everything passed", "testing", "verification"),
            ("to_dev", "Sent to Development", "defects", "dev_fix"),
            ("fixed", "Fixed", "dev_fix", "retesting"),
            ("still_broken", "Still broken", "retesting", "defects"),
            ("retested", "Retest passed", "retesting", "verification"),
            ("reopen", "Not verified", "verification", "testing"),
            ("verified", "Verified", "verification", "completed"),
        ),
        team_refs={
            "assigned": "QA_TEAM",
            "preparation": "QA_TEAM",
            "testing": "QA_TEAM",
            "defects": "QA_TEAM",
            "dev_fix": "DEV_TEAM",
            "retesting": "QA_TEAM",
            "verification": "QA_TEAM",
            "completed": "QA_TEAM",
            "dropped": "QA_TEAM",
        },
    ),
    # ---------------------------------------------------------------- HR
    Template(
        code="hr-recruitment", name="Recruitment", discipline="operations",
        summary="Requisition, approval, posting, screening, interview, selection, offer and joining.",
        stages=(
            ("requisition", "Requisition", "start", "open"),
            ("approval", "Approval", "normal", "in_review"),
            ("posting", "Job posting", "normal", "in_progress"),
            ("screening", "Screening", "normal", "in_progress"),
            ("interview", "Interview", "normal", "in_progress"),
            ("selection", "Selection", "normal", "in_review"),
            ("offer", "Offer", "normal", "in_progress"),
            ("joined", "Joined", "end", "done"),
            ("closed", "Closed without hiring", "end", "cancelled"),
        ),
        steps=(
            ("submit", "Send for approval", "requisition", "approval"),
            ("rejected", "Not approved", "approval", "closed"),
            ("approved", "Approved", "approval", "posting"),
            ("to_screen", "Job posted", "posting", "screening"),
            ("to_interview", "Shortlisted", "screening", "interview"),
            ("to_select", "Interviews done", "interview", "selection"),
            ("more_interviews", "Needs more interviews", "selection", "interview"),
            ("to_offer", "Selected", "selection", "offer"),
            ("declined", "Offer declined", "offer", "screening"),
            ("join", "Joined", "offer", "joined"),
            ("close", "Close without hiring", "posting", "closed"),
        ),
    ),
    Template(
        code="hr-onboarding", name="Onboarding", discipline="operations",
        summary="Documents, verification, employee record, asset and access requests, induction.",
        stages=(
            ("documents", "Document collection", "start", "open"),
            ("verification", "Verification", "normal", "in_review"),
            ("employee", "Employee creation", "normal", "in_progress"),
            ("assets", "Asset request", "normal", "in_progress"),
            ("access", "Access provisioning", "normal", "in_progress"),
            ("induction", "Induction", "normal", "in_progress"),
            ("completed", "Completed", "end", "done"),
            ("dropped", "Not joining", "end", "cancelled"),
        ),
        steps=(
            ("collected", "Documents collected", "documents", "verification"),
            ("drop", "Not joining", "documents", "dropped"),
            ("missing", "Documents missing", "verification", "documents"),
            ("verified", "Verified", "verification", "employee"),
            ("to_assets", "Employee created", "employee", "assets"),
            ("to_access", "Assets requested", "assets", "access"),
            ("to_induction", "Access given", "access", "induction"),
            ("complete", "Induction done", "induction", "completed"),
        ),
        team_refs={
            "documents": "HR_TEAM",
            "verification": "HR_TEAM",
            "employee": "HR_TEAM",
            "assets": "IT_TEAM",
            "access": "IT_TEAM",
            "induction": "HR_TEAM",
            "completed": "HR_TEAM",
            "dropped": "HR_TEAM",
        },
    ),
    # ---------------------------------------------------------------- Finance
    Template(
        code="finance-invoice", name="Client invoice", discipline="operations",
        summary="Billing requirement, preparation, verification and approval before the invoice is issued.",
        stages=(
            ("requirement", "Billing requirement", "start", "open"),
            ("preparing", "Invoice preparation", "normal", "in_progress"),
            ("verification", "Verification", "normal", "in_review"),
            ("approval", "Approval", "normal", "in_review"),
            ("issued", "Invoice issued", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start", "requirement", "preparing"),
            ("drop", "Drop", "requirement", "dropped"),
            ("hand_in", "Ready to verify", "preparing", "verification"),
            ("send_back", "Send back", "verification", "preparing"),
            ("verified", "Verified", "verification", "approval"),
            ("changes", "Needs changes", "approval", "preparing"),
            ("issue", "Approve and issue", "approval", "issued"),
        ),
        team_refs={
            "requirement": "FINANCE_TEAM",
            "preparing": "FINANCE_TEAM",
            "verification": "FINANCE_TEAM",
            "approval": "FINANCE_TEAM",
            "issued": "FINANCE_TEAM",
            "dropped": "FINANCE_TEAM",
        },
    ),
    Template(
        code="finance-collection", name="Payment collection", discipline="operations",
        summary="Payment due, follow-up, received, verified and reconciled.",
        stages=(
            ("due", "Payment due", "start", "open"),
            ("follow_up", "Follow-up", "normal", "in_progress"),
            ("received", "Payment received", "normal", "in_progress"),
            ("verification", "Verification", "normal", "in_review"),
            ("reconciliation", "Reconciliation", "normal", "in_progress"),
            ("reconciled", "Reconciled", "end", "done"),
            ("written_off", "Written off", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start follow-up", "due", "follow_up"),
            ("got_paid", "Payment received", "follow_up", "received"),
            ("write_off", "Write off", "follow_up", "written_off"),
            ("to_verify", "Ready to verify", "received", "verification"),
            ("mismatch", "Does not match", "verification", "received"),
            ("verified", "Verified", "verification", "reconciliation"),
            ("reconcile", "Reconciled", "reconciliation", "reconciled"),
        ),
    ),
    # ---------------------------------------------------------------- Administration
    Template(
        code="admin-request", name="Administration request", discipline="operations",
        summary="Procurement, maintenance or an internal request: assign, process, approve, do, verify.",
        stages=(
            ("requirement", "Requirement", "start", "open"),
            ("assignment", "Assignment", "normal", "in_progress"),
            ("processing", "Processing", "normal", "in_progress"),
            ("approval", "Approval", "normal", "in_review"),
            ("execution", "Execution", "normal", "in_progress"),
            ("verification", "Verification", "normal", "in_review"),
            ("completed", "Completed", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Assign", "requirement", "assignment"),
            ("drop", "Drop", "requirement", "dropped"),
            ("to_process", "Start processing", "assignment", "processing"),
            ("needs_approval", "Needs approval", "processing", "approval"),
            ("no_approval", "No approval needed", "processing", "execution"),
            ("changes", "Needs changes", "approval", "processing"),
            ("approved", "Approved", "approval", "execution"),
            ("to_verify", "Done", "execution", "verification"),
            ("not_ok", "Not as asked", "verification", "execution"),
            ("verified", "Verified", "verification", "completed"),
        ),
    ),
    # ---------------------------------------------------------------- Support
    Template(
        code="support-case", name="Support case", discipline="operations",
        summary="Request received, classified, assigned, investigated, resolved and verified before closing.",
        stages=(
            ("received", "Request received", "start", "open"),
            ("classification", "Classification", "normal", "in_progress"),
            ("assignment", "Assignment", "normal", "in_progress"),
            ("investigation", "Investigation", "normal", "in_progress"),
            ("resolution", "Resolution", "normal", "in_progress"),
            ("verification", "Verification", "normal", "in_review"),
            ("closed", "Closed", "end", "done"),
            ("rejected", "Closed without action", "end", "cancelled"),
        ),
        steps=(
            ("classify", "Classify", "received", "classification"),
            ("reject", "Close without action", "received", "rejected"),
            ("assign", "Assign", "classification", "assignment"),
            ("investigate", "Start investigating", "assignment", "investigation"),
            ("resolve", "Resolution ready", "investigation", "resolution"),
            ("to_verify", "Ready to verify", "resolution", "verification"),
            ("not_fixed", "Not fixed", "verification", "investigation"),
            ("close", "Verified and closed", "verification", "closed"),
        ),
        team_refs={
            "received": "SUPPORT_TEAM",
            "classification": "SUPPORT_TEAM",
            "assignment": "SUPPORT_TEAM",
            "investigation": "DEV_TEAM",
            "resolution": "SUPPORT_TEAM",
            "verification": "SUPPORT_TEAM",
            "closed": "SUPPORT_TEAM",
            "rejected": "SUPPORT_TEAM",
        },
    ),
    # ---------------------------------------------------------------- IT, assets, subscriptions
    Template(
        code="it-asset", name="Asset lifecycle", discipline="operations",
        summary="Requirement, approval, procurement, registration, assignment and monitoring until return or retirement.",
        stages=(
            ("requirement", "Requirement", "start", "open"),
            ("approval", "Approval", "normal", "in_review"),
            ("procurement", "Procurement", "normal", "in_progress"),
            ("registration", "Registration", "normal", "in_progress"),
            ("assignment", "Assignment", "normal", "in_progress"),
            ("monitoring", "Monitoring", "normal", "in_progress"),
            ("closed", "Retired or returned", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("submit", "Send for approval", "requirement", "approval"),
            ("reject", "Not approved", "approval", "dropped"),
            ("approved", "Approved", "approval", "procurement"),
            ("received", "Received", "procurement", "registration"),
            ("registered", "Registered", "registration", "assignment"),
            ("assigned", "Assigned", "assignment", "monitoring"),
            ("reassign", "Returned for reassignment", "monitoring", "assignment"),
            ("retire", "Retire or return", "monitoring", "closed"),
        ),
    ),
    Template(
        code="subscription-renewal", name="Subscription renewal", discipline="operations",
        summary="Domain, hosting, licence or API renewal: review, approve, renew and record.",
        stages=(
            ("due", "Renewal due", "start", "open"),
            ("review", "Still needed?", "normal", "in_review"),
            ("approval", "Approval", "normal", "in_review"),
            ("renewing", "Renewing", "normal", "in_progress"),
            ("recorded", "Recording", "normal", "in_progress"),
            ("renewed", "Renewed", "end", "done"),
            ("cancelled", "Not renewed", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start review", "due", "review"),
            ("stop", "No longer needed", "review", "cancelled"),
            ("to_approval", "Still needed", "review", "approval"),
            ("declined", "Not approved", "approval", "cancelled"),
            ("approved", "Approved", "approval", "renewing"),
            ("renewed", "Renewed", "renewing", "recorded"),
            ("recorded", "Recorded", "recorded", "renewed"),
        ),
    ),
    # ---------------------------------------------------------------- Management
    Template(
        code="mgmt-review", name="Management objective", discipline="general",
        summary="Objective, plan, targets, execution, performance review, decision, corrective action and follow-up.",
        stages=(
            ("objective", "Objective", "start", "open"),
            ("planning", "Planning", "normal", "in_progress"),
            ("targets", "Target allocation", "normal", "in_progress"),
            ("execution", "Execution", "normal", "in_progress"),
            ("review", "Performance review", "normal", "in_review"),
            ("decision", "Decision", "normal", "in_review"),
            ("corrective", "Corrective action", "normal", "in_progress"),
            ("follow_up", "Follow-up", "normal", "in_progress"),
            ("closed", "Closed", "end", "done"),
            ("dropped", "Dropped", "end", "cancelled"),
        ),
        steps=(
            ("start", "Start planning", "objective", "planning"),
            ("drop", "Drop", "objective", "dropped"),
            ("to_targets", "Plan ready", "planning", "targets"),
            ("to_execute", "Targets given", "targets", "execution"),
            ("to_review", "Ready for review", "execution", "review"),
            ("more_work", "Needs more work", "review", "execution"),
            ("to_decide", "Reviewed", "review", "decision"),
            ("no_action", "No action needed", "decision", "closed"),
            ("act", "Corrective action needed", "decision", "corrective"),
            ("to_follow", "Action taken", "corrective", "follow_up"),
            ("recheck", "Not resolved", "follow_up", "review"),
            ("close", "Close", "follow_up", "closed"),
        ),
    ),
)
_BY_CODE = {template.code: template for template in TEMPLATES}


def _response(template: Template) -> WorkflowTemplateResponse:
    return WorkflowTemplateResponse(
        code=template.code,
        name=template.name,
        discipline=template.discipline,
        summary=template.summary,
        stages=[
            WorkflowTemplateStage(code=c, name=n, status_category=category, team_ref=template.team_refs.get(c))
            for c, n, _, category in template.stages
        ],
        steps=[name for _, name, _, _ in template.steps],
        required_refs=template.required_refs,
    )


def list_templates(discipline: Optional[str]) -> list[WorkflowTemplateResponse]:
    return [_response(t) for t in TEMPLATES if discipline is None or t.discipline == discipline]


async def _checked_team_map(
    units: UnitDirectory, org_id: uuid.UUID, template: Template, team_map: Mapping[str, uuid.UUID]
) -> dict[str, uuid.UUID]:
    """
    The template's teams as the company's units: every required name mapped (TEMPLATE_TEAMS_MISSING
    otherwise), each to an active unit of this organization (TEMPLATE_TEAM_INVALID otherwise).
    Names the template doesn't use are ignored.
    """
    required = template.required_refs
    missing = [ref for ref in required if ref not in team_map]
    if missing:
        raise TemplateTeamsMissingError(missing)
    if not required:
        return {}
    wanted = {ref: team_map[ref] for ref in required}
    found = await units.org_units(org_id, list(set(wanted.values())))
    invalid = [ref for ref, unit_id in wanted.items() if unit_id not in found or found[unit_id].status != "active"]
    if invalid:
        raise TemplateTeamInvalidError(invalid)
    return wanted


async def install_template(
    session: AsyncSession, units: UnitDirectory, org_id: uuid.UUID, template_code: str, data: WorkflowTemplateInstall
) -> WorkflowDefinitionResponse:
    """
    The template as the company's own task workflow, published as version 1, its teams' stages
    owned by the units mapped to them (409 when its code is taken). Everything is checked before
    anything is written, and the caller commits once: nothing half-installed is left behind.
    """
    template = _BY_CODE.get(template_code)
    if template is None:
        raise WorkflowTemplateNotFoundError(template_code)
    team_map = await _checked_team_map(units, org_id, template, data.team_map)
    code = data.code or template.code
    await create_workflow_definition(
        session, org_id, WorkflowDefinitionCreate(code=code, name=data.name or template.name, subject_type=TASK_SUBJECT)
    )
    await create_workflow_version(session, org_id, code, template.content(team_map))
    await publish_workflow_version(session, org_id, code, 1, '"1"', units)
    return await definition_response(session, await get_definition_by_code(session, org_id, code))
