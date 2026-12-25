"""
The global permission catalog (`<service>.<entity>.<action>`) and the presets wired to it.

Shared by the seed script, org bootstrap and tests so the catalog has one definition.
"""

from datetime import datetime, timezone
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.organization import Organization
from models.rbac import Permission, Role, RoleAssignment, RolePermission
from models.user_permission import UserPermission

PERMISSION_CATALOG: list[tuple[str, str, str]] = [
    # Users
    ("identity.user.read", "identity", "Read user profiles"),
    ("identity.user.create", "identity", "Invite users and resend invitations"),
    ("identity.user.update", "identity", "Update user profiles"),
    ("identity.user.deactivate", "identity", "Deactivate users"),
    # Per-user access
    ("identity.user_permission.read", "identity", "View the permissions granted to users"),
    ("identity.user_permission.manage", "identity", "Grant and revoke user permissions"),
    # Roles (permission presets)
    ("identity.role.read", "identity", "Read roles and the permission catalog"),
    ("identity.role.create", "identity", "Create custom roles"),
    ("identity.role.update", "identity", "Change a custom role's permissions"),
    ("identity.role_assignment.read", "identity", "List roles applied to users"),
    ("identity.role_assignment.create", "identity", "Apply a role preset to a user"),
    ("identity.role_assignment.delete", "identity", "Remove a role preset from a user"),
    # Company structure (branches, departments, teams)
    ("identity.org_unit.read", "identity", "View the company structure"),
    ("identity.org_unit.create", "identity", "Add branches, departments and teams"),
    ("identity.org_unit.update", "identity", "Edit branches, departments and teams"),
    ("identity.org_unit.move", "identity", "Move departments and teams"),
    ("identity.org_unit.import", "identity", "Import branches, departments and teams from a CSV file (administrators)"),
    ("identity.calendar.read", "identity", "Read working calendars"),
    ("identity.calendar.create", "identity", "Create working calendars"),
    ("identity.calendar.update", "identity", "Update working calendars"),
    ("identity.field_definition.read", "identity", "Read custom field schemas"),
    ("identity.field_definition.create", "identity", "Create custom field schemas"),
    ("identity.field_definition.publish", "identity", "Publish custom field schemas"),
    ("identity.vertical.manage", "identity", "Create, rename and archive the client's verticals"),
    ("identity.vertical_pack.manage", "identity", "Design vertical packs and publish their versions"),
    ("identity.vertical_pack.install", "identity", "Install vertical packs in the organization"),
    ("identity.session.read", "identity", "View where users are signed in"),
    ("identity.session.revoke", "identity", "Sign users out of their sessions"),
    ("identity.audit_log.read", "identity", "Read the security audit log"),
    # Other services
    ("revenue.deal.read", "revenue", "View deals"),
    ("revenue.deal.create", "revenue", "Create deals"),
    ("revenue.lead.read", "revenue", "View leads"),
    ("revenue.lead.write", "revenue", "Add leads, claim them and work the ones you handle: log calls, qualify, disqualify, pass them on"),
    ("revenue.lead.assign", "revenue", "Hand anyone's lead to someone else, and work on any lead (sales managers)"),
    ("revenue.lead.import", "revenue", "Import leads from a CSV file of an earlier system (administrators)"),
    ("revenue.opportunity.read", "revenue", "View opportunities and their quotations"),
    ("revenue.opportunity.write", "revenue", "Work opportunities and prepare, send and close quotations"),
    ("revenue.quotation.approve", "revenue", "Approve quotations held for a large discount"),
    ("revenue.contract.read", "revenue", "View contracts"),
    ("revenue.contract.write", "revenue", "Create and activate contracts"),
    ("revenue.offering.read", "revenue", "View the offerings catalog"),
    ("revenue.offering.write", "revenue", "Add offerings to the catalog"),
    ("revenue.activity.read", "revenue", "View calls, meetings and notes logged on sales records"),
    ("revenue.activity.write", "revenue", "Log calls, meetings and notes on sales records"),
    ("revenue.invoice.read", "revenue", "View invoices and credit notes"),
    ("revenue.invoice.write", "revenue", "Draft and issue invoices and raise credit notes"),
    ("revenue.payment.read", "revenue", "View payments received"),
    ("revenue.payment.write", "revenue", "Record payments and allocate them to invoices"),
    ("revenue.collection.read", "revenue", "View collection cases for overdue invoices"),
    ("revenue.collection.write", "revenue", "Log collection follow-ups and refresh overdue cases"),
    ("revenue.client.read", "revenue", "View customers and their contacts"),
    ("revenue.client.write", "revenue", "Add and edit customers and their contacts"),
    ("revenue.client.import", "revenue", "Import customers and contacts from a CSV file (administrators)"),
    ("revenue.client_service.read", "revenue", "View the outside services clients use"),
    ("revenue.client_service.write", "revenue", "Add, edit and delete client services, providers and categories"),
    ("revenue.tax.read", "revenue", "View tax setup: registrations, rates and rules, packs, numbering, billing settings and tax reports"),
    ("revenue.tax.manage", "revenue", "Change tax setup: registrations, rates and rules, packs, numbering and billing settings"),
    ("revenue.billing_schedule.read", "revenue", "View contract billing schedules and what is ready to bill"),
    ("revenue.billing_schedule.write", "revenue", "Mark milestones reached and invoice billing schedule lines"),
    ("revenue.invoice.write_off", "revenue", "Write off invoice balances customers will not pay"),
    ("revenue.tds_receivable.read", "revenue", "View TDS customers withheld from their payments"),
    ("revenue.tds_receivable.write", "revenue", "Track TDS certificates and reconcile TDS against Form 26AS"),
    ("revenue.tender.read", "revenue", "View tenders, bid checklists, document packs, EMD tracking and win rates"),
    ("revenue.tender.write", "revenue", "Create and manage tenders, bid/no-bid decisions, checklists, bids, EMD and award status"),
    ("revenue.campaign.read", "revenue", "View marketing campaigns, daily ad results and lead performance"),
    ("revenue.campaign.manage", "revenue", "Create, edit, import daily results for, launch and manage marketing campaigns"),
    ("revenue.summary.read", "revenue", "View company-wide revenue, receivables, pipeline and AMC totals (CEO Command Center)"),
    ("revenue.amc.read", "revenue", "View AMCs, coverage, usage, declines and AMC settings"),
    ("revenue.amc.write", "revenue", "Choose AMCs at onboarding, add and edit AMCs, covered items and manual usage"),
    ("revenue.amc_plan.manage", "revenue", "Set up AMC settings, AMC plans and AMC options on offerings"),
    ("revenue.key_account.manage", "revenue", "Mark key accounts, pick account managers and edit any account plan"),
    ("revenue.market_segment.manage", "revenue", "Create, edit and archive market segments"),
    ("revenue.prospect.read", "revenue", "View prospects (new businesses found through Apollo, registries and new domains), saved searches, country rules and credit use"),
    ("revenue.prospect.write", "revenue", "Search Apollo, save, shortlist, reject and assign prospects, and add them as leads"),
    ("revenue.prospect.spend_credits", "revenue", "Reveal a prospect's email, or find a lead's contact, using Apollo credits"),
    ("revenue.prospect.reveal_mobile", "revenue", "Reveal a prospect's mobile number using Apollo credits (sales managers)"),
    ("revenue.prospect.manage", "revenue", "Set which countries may be emailed or only called, and remove do-not-contact entries"),
    # Delivery: projects (work units), tasks, time, handovers and workflows
    ("delivery.work_unit.read", "delivery", "View projects with their milestones, team, risks and change requests (own records only: the projects you manage, are on or have tasks in)"),
    ("delivery.work_unit.write", "delivery", "Create and update projects, milestones, team, risks and change requests"),
    ("delivery.work_unit.install_template", "delivery", "Set up a project from its team's template: milestones, stage boards and tasks with their people and dates (as the head of the project's team or its manager)"),
    ("delivery.work_unit.import", "delivery", "Import projects and milestones from CSV files (administrators)"),
    ("delivery.change_request.approve", "delivery", "Approve or reject project change requests"),
    ("delivery.task.read", "delivery", "View tasks and work on the ones assigned to you (own records only: just the tasks you're assigned, review or created)"),
    ("delivery.task.write", "delivery", "Create, edit, assign, block and cancel tasks and set up recurring tasks"),
    ("delivery.task.review", "delivery", "Review submitted tasks even when you aren't the named reviewer"),
    ("delivery.task.request", "delivery", "Ask other teams for work they take requests for, and follow your own requests"),
    ("delivery.task.personal", "delivery", "Add, edit and cancel your own tasks that belong to no team (a personal to-do list)"),
    ("delivery.performance.read", "delivery", "View other people's and teams' performance figures and activity: tasks finished, on time, reworked and review ratings (everyone sees their own without it)"),
    ("delivery.time_entry.read", "delivery", "View the time everyone has logged"),
    ("delivery.handover.read", "delivery", "View handovers of work between teams"),
    ("delivery.handover.write", "delivery", "Request, accept and reject handovers of work between teams"),
    ("delivery.template.manage", "delivery", "Manage delivery setup: its settings, project types, project templates, task types and task templates"),
    ("delivery.workflow.read", "delivery", "View workflows and where each project is in them"),
    ("delivery.workflow.manage", "delivery", "Design workflows and publish their versions"),
    ("delivery.workflow.operate", "delivery", "Start workflows and move them between stages"),
    ("delivery.workflow.approve", "delivery", "Approve or reject workflow steps that need approval"),
    ("delivery.support.read", "delivery", "View customer support tickets, SLAs and satisfaction scores"),
    ("delivery.support.write", "delivery", "Create, assign, escalate, resolve and close support tickets"),
    ("delivery.knowledge.read", "delivery", "View published knowledge base articles and categories"),
    ("delivery.knowledge.write", "delivery", "Write draft knowledge base articles, edit your own articles and link articles to support tickets"),
    ("delivery.knowledge.manage", "delivery", "Publish, archive and edit any knowledge base article, and manage categories"),
    ("delivery.dev.read", "delivery", "View software requirements, sprints, releases and PR links"),
    ("delivery.dev.write", "delivery", "Create and manage software sprints, backlog requirements, PR links and releases"),
    ("delivery.qa.read", "delivery", "View QA test cases, test runs, defects and release sign-offs"),
    ("delivery.qa.write", "delivery", "Create and execute QA test cases, test runs, defects and release sign-offs"),
    ("delivery.summary.read", "delivery", "View company-wide project counts and project costs by category (CEO Command Center)"),
    ("control.approval.read", "control", "View approval requests and policies, decide the requests waiting for you and delegate your own approvals (own records only: just the requests you raised or are asked to decide)"),
    ("control.approval.write", "control", "Raise approval requests and cancel the ones you raised"),
    ("control.approval.manage", "control", "Set up approval policies and cancel anyone's approval request"),
    ("control.sla.read", "control", "View SLA policies, clocks and escalations"),
    ("control.sla.write", "control", "Request SLA exceptions and acknowledge escalations"),
    ("control.sla.manage", "control", "Set up SLA policies"),
    ("document.read", "documents", "Read documents"),
    ("document.upload", "documents", "Upload documents and attach them to records"),
    ("document.share", "documents", "Share documents with people outside FBOS"),
    ("document.category.manage", "documents", "Set up the organization's document categories"),
    # Inventory (the Fixly backend): field hardware from purchase to disposal
    ("inventory.device.read", "inventory", "View devices, where they are, their history, installations and stock (grant per site for customer staff)"),
    ("inventory.device.write", "inventory", "Edit devices, install and remove them in zones and log their daily status"),
    ("inventory.setup.manage", "inventory", "Set up inventory customers, sites, zones and stock locations"),
    ("inventory.catalog.read", "inventory", "View device models and vendors"),
    ("inventory.catalog.write", "inventory", "Add and edit device models and vendors"),
    ("inventory.cost.read", "inventory", "See prices and costs on devices, purchase orders and repairs"),
    ("inventory.purchase_order.read", "inventory", "View purchase orders and goods receipts, with vendor prices"),
    ("inventory.purchase_order.write", "inventory", "Draft, submit and cancel purchase orders"),
    ("inventory.purchase_order.approve", "inventory", "Approve purchase orders"),
    ("inventory.goods_receipt.write", "inventory", "Receive goods against a purchase order and register the devices"),
    ("inventory.stock_transfer.read", "inventory", "View stock transfers between stores"),
    ("inventory.stock_transfer.write", "inventory", "Create and cancel stock transfers"),
    ("inventory.stock_transfer.approve", "inventory", "Approve stock transfers"),
    ("inventory.stock_transfer.dispatch", "inventory", "Dispatch approved stock transfers"),
    ("inventory.stock_transfer.receive", "inventory", "Receive stock transfers at a store"),
    ("inventory.warranty.read", "inventory", "View warranties and AMC cover"),
    ("inventory.warranty.write", "inventory", "Add and edit warranties"),
    ("inventory.issue.read", "inventory", "View device issues, site visits and replacements (own records only: the issues you raised or are assigned)"),
    ("inventory.issue.write", "inventory", "Raise and update device issues and log site visits"),
    ("inventory.issue.assign", "inventory", "Assign technicians to device issues"),
    ("inventory.replacement.write", "inventory", "Request device replacements"),
    ("inventory.replacement.approve", "inventory", "Approve device replacements"),
    ("inventory.repair_order.read", "inventory", "View repair orders and RMAs, with their costs"),
    ("inventory.repair_order.write", "inventory", "Create, dispatch and close repair orders"),
    ("inventory.repair_order.approve", "inventory", "Approve repair costs"),
    ("inventory.disposal.read", "inventory", "View retired and disposed devices and their certificates"),
    ("inventory.disposal.write", "inventory", "Record device disposals"),
    ("inventory.disposal.approve", "inventory", "Approve device disposals"),
    ("inventory.maintenance_plan.read", "inventory", "View preventive maintenance plans"),
    ("inventory.maintenance_plan.write", "inventory", "Set up preventive maintenance plans"),
    ("inventory.report.read", "inventory", "View inventory reports across every customer"),
    # Assets (company fixed assets, hardware, software licenses, custody, maintenance, lifecycle)
    ("assets.asset.read", "assets", "View company fixed and digital assets, custody and lifecycle"),
    ("assets.asset.write", "assets", "Register and update company assets"),
    ("assets.asset.assign", "assets", "Assign and transfer asset custody or return to stock"),
    ("assets.asset.maintain", "assets", "Schedule and complete asset maintenance and repairs"),
    ("assets.asset.dispose", "assets", "Decommission and dispose of company assets"),
    ("assets.setup.manage", "assets", "Manage asset categories, types, vendors and accounts"),
    ("assets.credential.reveal", "assets", "Decrypt and reveal stored asset credentials"),
    ("assets.infra.read", "assets", "View IT infrastructure resources, expiry alerts and IT help-desk tickets"),
    ("assets.infra.request", "assets", "Raise internal IT help-desk tickets"),
    ("assets.infra.write", "assets", "Manage domains, SSL certificates, hosting, servers and resolve IT tickets"),
    ("assets.summary.read", "assets", "View company-wide software and asset costs (CEO Command Center)"),
    (
        "assets.vault.read",
        "assets",
        "Open the vault and see and reveal the secrets that are shared with you",
    ),
    (
        "assets.vault.write",
        "assets",
        "Add secrets to the vault and change the ones you can edit",
    ),
    (
        "assets.vault.manage",
        "assets",
        "See every secret in the vault (without values), manage who can see each one, read access logs, and do logged break-glass reveals",
    ),
    # Management (planning, KPIs and scorecards, budgets, scenarios, resources and capacity)
    ("management.fiscal_year.read", "management", "View fiscal years"),
    ("management.fiscal_year.manage", "management", "Create, change and close fiscal years"),
    ("management.period.read", "management", "View planning periods (quarters, months, sprints)"),
    ("management.period.manage", "management", "Create and change planning periods"),
    ("management.goal.read", "management", "View strategic goals and their owners' check-ins"),
    ("management.goal.manage", "management", "Create and change strategic goals, and link the KPIs that measure them"),
    ("management.initiative.read", "management", "View initiatives, milestones and the roadmap"),
    ("management.initiative.manage", "management", "Create and change initiatives, milestones and roadmap items"),
    ("management.check_in.write", "management", "Check in on goals and initiatives you own (confidence and narrative)"),
    ("management.budget.read", "management", "View budgets, their lines, actuals and variance"),
    ("management.budget.manage", "management", "Prepare and submit budgets, allocate them to initiatives and post actuals"),
    ("management.budget.approve", "management", "Approve or reject budgets sent for approval (after the unit head, or when no unit is set)"),
    ("management.scenario.read", "management", "View what-if scenarios"),
    ("management.scenario.manage", "management", "Create and change what-if scenarios"),
    ("management.kpi.read", "management", "View KPI definitions, sources and thresholds"),
    ("management.kpi.manage", "management", "Define KPIs, their sources and thresholds, and recalculate results"),
    ("management.measurement.create", "management", "Record and correct manual KPI measurements"),
    ("management.result.read", "management", "View KPI results, the scorecard and measurements (own records only: those scoped to you and your goals)"),
    ("management.period_close.manage", "management", "Close planning periods, freezing their KPI results, and restate closed results"),
    ("management.kpi_target.read", "management", "View KPI targets (own records only: those scoped to you and your goals)"),
    ("management.kpi_target.manage", "management", "Set, revise and submit KPI targets for approval"),
    ("management.kpi_target.approve", "management", "Approve or reject KPI targets when their unit has no head"),
    ("management.corrective_action.read", "management", "View corrective actions, and update those you own"),
    ("management.corrective_action.manage", "management", "Raise, reassign and close corrective actions"),
    ("management.resource.read", "management", "View resources, their skills and time off"),
    ("management.resource.manage", "management", "Add and change resources, skill levels and availability exceptions"),
    ("management.skill.read", "management", "View the skills catalog"),
    ("management.skill.manage", "management", "Manage the skills catalog"),
    ("management.capacity.read", "management", "View everyone's capacity, workload, utilization and bench status"),
    ("management.requirement.manage", "management", "Raise and change resource requirements, and calculate capacity gaps"),
    ("management.allocation.read", "management", "View resource requirements, bookings and their history"),
    ("management.allocation.manage", "management", "Book people's time (soft and hard), change and cancel bookings"),
    ("management.allocation.override", "management", "Book someone past their capacity, giving a reason"),
    ("management.cost.read", "management", "View and set internal cost rates (rate cards)"),
    ("management.summary.read", "management", "View business health from the scorecard and budget vs actual (CEO Command Center)"),
    (
        "management.meeting.read",
        "management",
        "View meetings you are part of, and write proceedings and minutes for those you take minutes in",
    ),
    (
        "management.meeting.write",
        "management",
        "Schedule meetings, and edit the meetings you organize",
    ),
    (
        "management.meeting.manage",
        "management",
        "See and edit every meeting in the company (approving minutes stays with each meeting's chair)",
    ),
    ("management.committee.read", "management", "View committees, their mandates and their members"),
    ("management.committee.manage", "management", "Create and edit committees and manage their members"),
    # People (HCM & ATS: recruitment, employee directory, shifts, attendance, overtime, leaves, compensation, separation)
    ("people.recruitment.read", "people", "View job requisitions, candidate pipeline and applications"),
    ("people.recruitment.manage", "people", "Manage job postings, schedule interviews, and issue offers"),
    ("people.recruitment.interview", "people", "See interviews assigned to you and give feedback on them"),
    ("people.employee.read", "people", "View employee directory, org chart and profiles"),
    ("people.employee.manage", "people", "Manage employee records, historical data, designations and promotions"),
    ("people.worker.import", "people", "Import employees, leave balances, salary structures and bank details from CSV files (administrators)"),
    ("people.attendance.read", "people", "View attendance, clock-in/out logs and overtime records"),
    ("people.attendance.manage", "people", "Manage work shifts, approve regularizations and overtime claims"),
    ("people.leave.apply", "people", "Apply for leaves and view personal balance ledger"),
    ("people.leave.approve", "people", "Approve or reject team leave requests"),
    ("people.compensation.read", "people", "View salary structures, payslips and reimbursement claims"),
    ("people.compensation.manage", "people", "Manage payroll runs, salary hikes, bonuses and expense claims"),
    ("people.role_change.approve", "people", "Approve or reject promotions, demotions and transfers that someone else requested"),
    ("people.role_change.manage", "people", "Choose the standing approvers for role changes (HR head, finance)"),
    ("people.separation.manage", "people", "Manage employee resignations, clearances, and full-and-final settlements"),
    ("people.summary.read", "people", "View headcount by employment type, who is on leave and the payroll total (CEO Command Center)"),
    ("people.job_description.write", "people", "Write draft job descriptions for designations (HR publishes them)"),
    (
        "people.job_description.manage",
        "people",
        "Publish and retire job descriptions, edit designations, link people to them, see who accepted, and switch job descriptions on for the company",
    ),
    (
        "people.appraisal.read",
        "people",
        "See everyone's appraisals (without it, people see only the appraisals they are the employee, manager or reviewer of)",
    ),
    (
        "people.appraisal.manage",
        "people",
        "Set up appraisal cycles, do the HR step, calibrate ratings and turn a finished appraisal into a pay change",
    ),
    (
        "people.training.read",
        "people",
        "Browse courses and open sessions, and see your own enrolments, certificates and training needs (without it, everyone sees only their own)",
    ),
    (
        "people.training.manage",
        "people",
        "Set up courses and sessions, enrol anyone, record attendance, completion and certificates, and see everyone's training",
    ),
    ("people.letter.read", "people", "See HR letters and drafts (letters that show pay also need access to salaries)"),
    ("people.letter.manage", "people", "Write, issue, replace and cancel HR letters, and edit their templates"),
    ("people.discipline.read", "people", "See disciplinary cases and warning letters"),
    ("people.discipline.manage", "people", "Open, handle and decide disciplinary cases and warning letters"),
    ("people.employee_file.submit_own", "people", "Add, change and upload your own education, certificates and additional documents"),
    ("people.employee_file.read", "people", "See employees' education, certificates and additional documents"),
    ("people.employee_file.manage", "people", "Add, change, remove and manage employees' education, certificates and additional documents"),
    ("people.employee_file.verify", "people", "Verify or reject employees' education, certificates and additional documents"),
    ("people.verification.read", "people", "See employees' background verification consent, checks and results"),
    ("people.verification.manage", "people", "Record employee background verification consent, checks, proof and consent requests"),
    # Finance: operating expenses (rent, travel, marketing...), investments and income outside sales.
    ("finance.expense.read", "finance", "View company operating expenses, their categories and approval status"),
    ("finance.expense.write", "finance", "Record, edit and delete operating expenses"),
    ("finance.expense.approve", "finance", "Approve or reject expenses above the approval threshold that someone else recorded"),
    ("finance.investment.read", "finance", "View company investments (FDs, funds, equity, property) and income from them"),
    ("finance.investment.write", "finance", "Record and update investments and income such as interest, dividends and rent"),
    ("finance.setup.manage", "finance", "Manage expense categories and the expense approval threshold"),
    ("finance.summary.read", "finance", "View company-wide expenses, other income, investments, cash, payables and profit (CEO Command Center)"),
    # Finance: the company's books (Money plan phase 1).
    ("finance.ledger.read", "finance", "View the chart of accounts, journal entries, account balances, the trial balance and opening balances"),
    ("finance.ledger.manage", "finance", "Add and change accounts, set opening balances and the default bank or cash account"),
    ("finance.journal.write", "finance", "Make and reverse manual journal entries (an accountant's corrections)"),
    ("finance.journal.approve", "finance", "Approve or reject manual journal entries that wait for approval (never one's own)"),
    ("finance.period.close", "finance", "Close an accounting month so nothing dated in it can change, and open it again with a reason"),
    ("finance.period.lock", "finance", "Lock the books up to a day, or move that day back with a reason"),
    # Finance: banking and reconciliation (Money plan phase 3).
    ("finance.bank.read", "finance", "View bank, cash, card and payment gateway accounts, statement lines, rules and reconciliations"),
    ("finance.bank.write", "finance", "Import statements, categorize or match lines, record transfers and manage banking rules"),
    ("finance.bank.reconcile", "finance", "Start, finish and undo bank reconciliations"),
    # Finance: payables (Money plan phase 4).
    ("finance.vendor.read", "finance", "View vendors, their tax details, balances owed and advances"),
    ("finance.vendor.write", "finance", "Add, edit and deactivate vendors"),
    ("finance.bill.read", "finance", "View vendor bills, their taxes, TDS, approval status and aging"),
    ("finance.bill.write", "finance", "Create, edit, submit and void vendor bills"),
    ("finance.bill.approve", "finance", "Approve or reject vendor bills above the approval threshold that someone else recorded"),
    ("finance.bill.pay", "finance", "Record bill payments, vendor advances and vendor credits"),
    ("finance.statutory.write", "finance", "Record and delete statutory tax and payroll payments (TDS, PF, ESI, PT)"),
    # Finance: recurring engine (Money plan phase 5).
    ("finance.subscription.read", "finance", "View subscriptions, renewals, MRR and recurring schedules"),
    ("finance.subscription.write", "finance", "Add, edit, pause, cancel, renew and add charges to subscriptions"),
    # Finance: online payment gateways (Money plan phase 7).
    ("finance.gateway.manage", "finance", "Connect and test online payment gateways and manage their webhook secrets"),
    ("finance.payment.import", "finance", "Import received payments from a CSV file of an earlier system (administrators)"),
    ("finance.expense.import", "finance", "Import other project costs from a CSV file of an earlier system (administrators)"),
    # The CEO Command Center screen (gateway). In no preset but admin: the administrator grants them.
    ("insight.ceo_dashboard.read", "insight", "Open the CEO Command Center and see its non-financial cards"),
    (
        "insight.ceo_dashboard.financials",
        "insight",
        "See sensitive figures on the CEO Command Center: payroll, expenses, profit, margins, budgets, investments",
    ),
    (
        "insight.retainers.read",
        "insight",
        "Open the Retainers page: every ongoing contract's monthly fee, MRR and how it moved, billing and delivery",
    ),
    (
        "insight.project_profit.read",
        "insight",
        "See a project's money month by month: fees billed, ad spend, costs, expenses and profit",
    ),
    # Insight: the audit trail, analytics dashboards and metric series, and reports.
    ("insight.audit.read", "insight", "Search, verify and export the audit trail of what everyone did"),
    ("insight.analytics.read", "insight", "View analytics dashboards, metric series and report runs"),
    ("insight.report.run", "insight", "Run analytics reports"),
    ("insight.report.read", "insight", "Run reports and view or download report results"),
    ("insight.report.manage", "insight", "Create, edit and delete custom report definitions"),
    ("insight.alert.manage", "insight", "Create, manage, evaluate and resolve analytics alert rules"),
    ("insight.policy.read", "insight", "View company policies, SOPs and revision history"),
    ("insight.policy.acknowledge", "insight", "Acknowledge published policies and SOPs"),
    ("insight.policy.manage", "insight", "Create, revise, publish and retire company policies and SOPs"),
    ("insight.compliance.read", "insight", "View company risk register, compliance calendar and internal audit findings"),
    ("insight.compliance.manage", "insight", "Manage enterprise risks, compliance evidence and internal audits"),
    # Communication: SMTP mail accounts and sending email
    (
        "communication.mail_account.manage",
        "communication",
        "Set up the company's SMTP mail accounts, test them and choose who may send from each",
    ),
    (
        "communication.mail.send",
        "communication",
        "Send email from the mail accounts assigned to you, and see the email you sent",
    ),
    (
        "communication.mail_log.read",
        "communication",
        "See every email sent from the company's mail accounts, by anyone",
    ),
    (
        "communication.notification.manage",
        "communication",
        "Choose which events send notices, on which channels and to whom; connect channels and edit templates",
    ),
    (
        "communication.announcement.post",
        "communication",
        "Post company announcements to the departments your access covers (the whole company only with company-wide access)",
    ),
    (
        "communication.announcement.manage",
        "communication",
        "See, edit, end, withdraw and view read lists for anyone's announcements in the company",
    ),
]

ADMIN_ROLE_CODE = "admin"
MEMBER_ROLE_CODE = "member"
# A preset for the company's accountant or CA: all of finance, and reading the sales side's money
# (invoices, payments, collections, tax, TDS), with no HR or other areas. An ordinary role the
# administrator may change or delete; made once per organization.
ACCOUNTANT_ROLE_CODE = "accountant"
ACCOUNTANT_ROLE_NAME = "Accountant"
ACCOUNTANT_EXTRA_CODES = (
    "revenue.invoice.read",
    "revenue.payment.read",
    "revenue.collection.read",
    "revenue.tax.read",
    "revenue.billing_schedule.read",
    "revenue.tds_receivable.read",
)
# Admin-only, never in the Accountant preset: live payment gateway credentials, the books lock
# date (the accountant closes months; the company decides what is locked for good), and bulk payment and cost imports.
ACCOUNTANT_EXCLUDED_CODES = {"finance.gateway.manage", "finance.period.lock", "finance.payment.import", "finance.expense.import"}
# When this code first enters the catalog, every existing organization gets the accountant preset.
ACCOUNTANT_ARRIVES_WITH = "finance.ledger.read"
# Codes added after the preset: each joins existing accountant roles, and their holders, when it first arrives.
ACCOUNTANT_LATER_CODES = ("finance.subscription.read", "finance.journal.approve")


def accountant_permission_codes(catalog_codes) -> list[str]:
    return sorted(
        code
        for code in catalog_codes
        if (code.startswith("finance.") and code not in ACCOUNTANT_EXCLUDED_CODES)
        or code in ACCOUNTANT_EXTRA_CODES
    )


# Reads the `member` preset leaves out: other people's security data (sign-in places, IP
# addresses), and approval requests, which show deals, discounts and costs across the
# company (grant that one per person, "own records only" for people who just decide).
# Inventory reads that show prices, vendor terms, repair costs, disposals or every
# customer's figures are granted per person too.
SENSITIVE_READ_CODES = {
    "identity.session.read",
    "identity.audit_log.read",
    "control.approval.read",
    "inventory.cost.read",
    "inventory.purchase_order.read",
    "inventory.repair_order.read",
    "inventory.disposal.read",
    "inventory.report.read",
    # Management: company-wide budgets, cost rates (effectively pay bands), unannounced plans,
    # individual targets and achievement, and everyone's workload.
    "management.budget.read",
    "management.cost.read",
    "management.scenario.read",
    "management.kpi_target.read",
    "management.result.read",
    "management.capacity.read",
    # Company-wide totals for the CEO Command Center: money, payroll and costs.
    "revenue.summary.read",
    "delivery.summary.read",
    "people.summary.read",
    "management.summary.read",
    "assets.summary.read",
    "finance.summary.read",
    "insight.ceo_dashboard.read",
    # A project's fees, costs and profit (retainer plan B5).
    "insight.project_profit.read",
    "insight.retainers.read",
    # Delivery: how well other people and teams work (everyone sees their own without it).
    "delivery.performance.read",
    # People: everyone's appraisals and training (everyone sees their own without it).
    "people.appraisal.read",
    "people.training.read",
    # People: everyone's HR letters (everyone reads their own through /workers/me/letters without it).
    "people.letter.read",
    # People: disciplinary cases and warning letters (granted only by an admin, never automatically).
    "people.discipline.read",
    # People: employees' education, certificates and additional documents (members see their own without it).
    "people.employee_file.read",
    # People: employees' background verification checks and results (employees see only their consent and stage).
    "people.verification.read",
    # Insight: everyone's actions, and company-wide metrics.
    "insight.audit.read",
    "insight.analytics.read",
    "insight.report.read",
    "insight.compliance.read",
    # Finance: every operating expense and the company's investments are company-wide money.
    "finance.expense.read",
    "finance.investment.read",
    # Finance: the company's books and banking.
    "finance.ledger.read",
    "finance.bank.read",
    # Finance: payables.
    "finance.vendor.read",
    "finance.bill.read",
    # Finance: recurring engine.
    "finance.subscription.read",
    # People: every pay run, payslip and salary structure. Everyone reads their own pay through
    # /workers/me/payslips and /workers/me/salary-structure without it.
    "people.compensation.read",
    # Prospects: names and contacts of people who have not agreed to be contacted.
    "revenue.prospect.read",
    # Communication: reading the organization's sent-email log exposes other people's email.
    "communication.mail_log.read",
}


# Beyond reading, what every member may do: ask another team for work (delivery routes it), and
# keep their own tasks that belong to no team.
MEMBER_ACTION_CODES = {
    "delivery.task.request",
    "delivery.task.personal",
    "insight.policy.acknowledge",
    "assets.infra.request",
    "communication.mail.send",
    "people.employee_file.submit_own",
}


# A new code that goes, when it first enters the catalog, to everyone who already holds another one:
# to every role that has the other code, and to every person holding it, in the same scope, with the same
# "own records only" limit and expiry. So a custom "HR" role picks up a power that splits off one it has.
# Only on that first time: a later revocation sticks.
GRANTED_WITH = {
    "people.job_description.write": "people.employee.manage",
    "people.job_description.manage": "people.employee.manage",
    "people.appraisal.read": "people.employee.manage",
    "people.appraisal.manage": "people.employee.manage",
    "people.training.read": "people.employee.manage",
    "people.training.manage": "people.employee.manage",
    "people.letter.read": "people.employee.manage",
    "people.letter.manage": "people.employee.manage",
    "people.employee_file.read": "people.employee.manage",
    "people.employee_file.manage": "people.employee.manage",
    "people.employee_file.verify": "people.employee.manage",
    "people.verification.read": "people.employee.manage",
    "people.verification.manage": "people.employee.manage",
    "management.skill.read": "people.employee.manage",
    "management.resource.read": "people.employee.manage",
    "delivery.knowledge.write": "delivery.support.write",
    "delivery.knowledge.manage": "delivery.support.write",
    "management.committee.manage": "management.meeting.manage",
    "revenue.key_account.manage": "revenue.lead.assign",
    "revenue.prospect.read": "revenue.lead.write",
    "revenue.prospect.write": "revenue.lead.write",
    "revenue.prospect.spend_credits": "revenue.lead.assign",
    "revenue.prospect.reveal_mobile": "revenue.lead.assign",
    "revenue.prospect.manage": "revenue.lead.assign",
    "finance.bank.read": "finance.ledger.read",
    "finance.bank.write": "finance.ledger.manage",
    "finance.bank.reconcile": "finance.period.close",
    "finance.vendor.read": "finance.ledger.read",
    "finance.vendor.write": "finance.ledger.manage",
    "finance.bill.read": "finance.ledger.read",
    "finance.bill.write": "finance.ledger.manage",
    "finance.bill.approve": "finance.expense.approve",
    "finance.bill.pay": "finance.ledger.manage",
    "finance.statutory.write": "finance.ledger.manage",
    "finance.subscription.read": "revenue.client_service.read",
    "finance.subscription.write": "revenue.client_service.write",
}


# What every signed-in person holds whatever they were granted, as (code, own records only):
# keeping their own tasks that belong to no team, reading their own tasks (assigned to them,
# to review, or created by them) so they can work them, reading the appraisals they are the
# employee, manager or reviewer of, their own training, and applying for their own leave. A grant
# of the same code given to the person replaces it (services/access_control.py, load_grants).
EVERYONE_HOLDS = (
    ("delivery.task.personal", False),
    ("delivery.task.read", True),
    ("people.appraisal.read", True),
    ("people.training.read", True),
    ("people.leave.apply", True),
)


def member_permission_codes(catalog_codes: list[str]) -> list[str]:
    """The `member` preset is read access (minus other people's security data), plus sending requests."""
    return [
        code for code in catalog_codes
        if (code.endswith(".read") and code not in SENSITIVE_READ_CODES) or code in MEMBER_ACTION_CODES
    ]


async def ensure_permission_catalog(session: AsyncSession) -> list[str]:
    """
    Insert missing catalog entries, keep descriptions as worded here, and keep every org's
    `admin` preset at the full catalog.

    Codes added by this call are also granted (organization-wide) to users who hold the
    `admin` preset, so existing org admins keep full access when the catalog grows; the
    added member codes (reads, sending requests) likewise join every `member` preset (see
    `_top_up_member_presets`).
    Codes that already existed are never re-granted, so individual revocations stick.
    Returns the newly added codes.
    """
    existing = {p.code: p for p in (await session.execute(select(Permission))).scalars().all()}
    added = [code for code, _, _ in PERMISSION_CATALOG if code not in existing]
    for code, service, description in PERMISSION_CATALOG:
        if code in added:
            session.add(Permission(code=code, service=service, description=description))
        elif existing[code].description != description:
            existing[code].description = description
    await session.flush()

    catalog_codes = set(existing) | set(added)
    admin_roles = (
        await session.execute(select(Role).where(Role.code == ADMIN_ROLE_CODE, Role.is_system.is_(True)))
    ).scalars().all()
    for role in admin_roles:
        held = {rp.permission_code for rp in role.role_permissions}
        for code in sorted(catalog_codes - held):
            session.add(RolePermission(role_id=role.id, permission_code=code))
    await session.flush()

    if added and admin_roles:
        admin_holders = (
            await session.execute(
                select(RoleAssignment.user_id, RoleAssignment.organization_id).where(
                    RoleAssignment.role_id.in_([r.id for r in admin_roles]),
                    RoleAssignment.scope_unit_id.is_(None),
                )
            )
        ).all()
        for user_id, organization_id in set(admin_holders):
            for code in added:
                session.add(UserPermission(
                    organization_id=organization_id, user_id=user_id, permission_code=code,
                    source_role_id=None, self_only=False,
                ))
        await session.flush()

    await _top_up_member_presets(session, member_permission_codes(added))
    await _top_up_granted_with(session, added)
    await _top_up_preset(session, ACCOUNTANT_ROLE_CODE, [code for code in ACCOUNTANT_LATER_CODES if code in added])
    if ACCOUNTANT_ARRIVES_WITH in added:
        await _add_accountant_presets(session, catalog_codes)
    return added


async def _add_accountant_presets(session: AsyncSession, catalog_codes: set[str]) -> None:
    """Every organization without an `accountant` role gets one (only when the ledger codes first arrive)."""
    organization_ids = (await session.execute(select(Organization.id))).scalars().all()
    having = set(
        (await session.execute(select(Role.organization_id).where(Role.code == ACCOUNTANT_ROLE_CODE))).scalars().all()
    )
    codes = accountant_permission_codes(catalog_codes)
    for organization_id in organization_ids:
        if organization_id in having:
            continue
        role = Role(
            id=uuid.uuid4(), organization_id=organization_id, code=ACCOUNTANT_ROLE_CODE, name=ACCOUNTANT_ROLE_NAME,
            is_system=False, version=1,
        )
        session.add(role)
        await session.flush()
        for code in codes:
            session.add(RolePermission(role_id=role.id, permission_code=code))
    await session.flush()


async def _top_up_granted_with(session: AsyncSession, added: list[str]) -> None:
    """New codes in `GRANTED_WITH` reach the roles and the people that hold the code they go with."""
    pairs = [(code, GRANTED_WITH[code]) for code in added if code in GRANTED_WITH]
    if not pairs:
        return
    now = datetime.now(timezone.utc).replace(tzinfo=None)  # naive UTC, like the column
    for new_code, base_code in pairs:
        roles = (
            await session.execute(select(RolePermission.role_id).where(RolePermission.permission_code == base_code))
        ).scalars().all()
        roles_with_new = set(
            (
                await session.execute(select(RolePermission.role_id).where(RolePermission.permission_code == new_code))
            ).scalars().all()
        )
        for role_id in set(roles) - roles_with_new:
            session.add(RolePermission(role_id=role_id, permission_code=new_code))

        holders = (
            await session.execute(
                select(UserPermission).where(
                    UserPermission.permission_code == base_code,
                    UserPermission.valid_to.is_(None) | (UserPermission.valid_to > now),
                )
            )
        ).scalars().all()
        granted = set(
            (
                await session.execute(
                    select(UserPermission.user_id, UserPermission.scope_unit_id).where(
                        UserPermission.permission_code == new_code
                    )
                )
            ).all()
        )
        for grant in holders:
            if (grant.user_id, grant.scope_unit_id) in granted:
                continue
            granted.add((grant.user_id, grant.scope_unit_id))
            session.add(UserPermission(
                organization_id=grant.organization_id,
                user_id=grant.user_id,
                permission_code=new_code,
                scope_unit_id=grant.scope_unit_id,
                self_only=grant.self_only,
                source_role_id=grant.source_role_id,
                valid_to=grant.valid_to,
            ))
    await session.flush()


async def _top_up_member_presets(session: AsyncSession, new_member_codes: list[str]) -> None:
    """
    New member codes (`member_permission_codes`) join every org's `member` preset and its holders.
    Organizations get their `member` preset when they are created, so without this a service whose
    permissions arrive later would stay closed to every existing member.
    """
    await _top_up_preset(session, MEMBER_ROLE_CODE, new_member_codes)


async def _top_up_preset(session: AsyncSession, role_code: str, new_codes: list[str]) -> None:
    """
    New codes join every org's `role_code` preset and reach the users holding it, in the scope (and
    with the self-only limit and expiry) each was given it. A role change alone would not reach them:
    permissions are read from each user's own grants.
    """
    if not new_codes:
        return
    role_ids = (
        await session.execute(select(Role.id).where(Role.code == role_code))
    ).scalars().all()
    if not role_ids:
        return

    for role_id in role_ids:
        for code in new_codes:
            session.add(RolePermission(role_id=role_id, permission_code=code))

    now = datetime.now(timezone.utc).replace(tzinfo=None)  # naive UTC, like the column
    current_assignments = (
        await session.execute(
            select(
                RoleAssignment.organization_id,
                RoleAssignment.user_id,
                RoleAssignment.role_id,
                RoleAssignment.scope_unit_id,
                RoleAssignment.self_only,
                RoleAssignment.valid_to,
            ).where(
                RoleAssignment.role_id.in_(role_ids),
                RoleAssignment.valid_to.is_(None) | (RoleAssignment.valid_to > now),
            )
        )
    ).all()

    # A user may already hold one of these codes in the same scope: from the admin top-up
    # above, or from the `member` preset applied twice. Grants are unique per scope.
    granted = set(
        (
            await session.execute(
                select(UserPermission.user_id, UserPermission.permission_code, UserPermission.scope_unit_id).where(
                    UserPermission.permission_code.in_(new_codes)
                )
            )
        ).all()
    )
    for assignment in current_assignments:
        for code in new_codes:
            grant_key = (assignment.user_id, code, assignment.scope_unit_id)
            if grant_key in granted:
                continue
            granted.add(grant_key)
            session.add(UserPermission(
                organization_id=assignment.organization_id,
                user_id=assignment.user_id,
                permission_code=code,
                scope_unit_id=assignment.scope_unit_id,
                self_only=assignment.self_only,
                source_role_id=assignment.role_id,
                valid_to=assignment.valid_to,
            ))
    await session.flush()
