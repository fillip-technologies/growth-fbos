"""
Delivery's permission codes, as identity's catalog names them (`delivery.<entity>.<action>`).

Routes are guarded with them (`require_permission`), and services use them for decisions
that also depend on who is asking: an assignee may tick their own checklist, anyone else
needs TASK_WRITE.
"""

WORK_UNIT_READ = "delivery.work_unit.read"
WORK_UNIT_WRITE = "delivery.work_unit.write"
# Install a project template on a project: its milestones, stage boards and tasks (T5).
WORK_UNIT_INSTALL_TEMPLATE = "delivery.work_unit.install_template"
WORK_UNIT_IMPORT = "delivery.work_unit.import"
# Insight's code, held on the same actor: whoever may see a project's money may see and set its agreed price.
PROJECT_PROFIT_READ = "insight.project_profit.read"
CHANGE_REQUEST_APPROVE = "delivery.change_request.approve"

TASK_READ = "delivery.task.read"
TASK_WRITE = "delivery.task.write"
TASK_REVIEW = "delivery.task.review"
TASK_REQUEST = "delivery.task.request"
# Your own tasks with no team (a personal to-do list): create, edit and cancel them.
TASK_PERSONAL = "delivery.task.personal"
TIME_ENTRY_READ = "delivery.time_entry.read"
# Other people's and teams' performance figures and activity; everyone reads their own without it.
PERFORMANCE_READ = "delivery.performance.read"

HANDOVER_READ = "delivery.handover.read"
HANDOVER_WRITE = "delivery.handover.write"

TEMPLATE_MANAGE = "delivery.template.manage"

WORKFLOW_READ = "delivery.workflow.read"
WORKFLOW_MANAGE = "delivery.workflow.manage"
WORKFLOW_OPERATE = "delivery.workflow.operate"
WORKFLOW_APPROVE = "delivery.workflow.approve"

# Support desk (M6).
SUPPORT_READ = "delivery.support.read"
SUPPORT_WRITE = "delivery.support.write"

# Knowledge base (C1).
KNOWLEDGE_READ = "delivery.knowledge.read"
KNOWLEDGE_WRITE = "delivery.knowledge.write"
KNOWLEDGE_MANAGE = "delivery.knowledge.manage"

# Software development (M7).
DEV_READ = "delivery.dev.read"
DEV_WRITE = "delivery.dev.write"

# QA & testing (M8).
QA_READ = "delivery.qa.read"
QA_WRITE = "delivery.qa.write"

# The business summary (CEO Command Center): company-wide project counts and costs, totals only.
SUMMARY_READ = "delivery.summary.read"
