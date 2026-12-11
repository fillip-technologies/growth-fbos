"""
Starter job descriptions a company can copy into a draft and then edit ("Start from a template").

Plain, general wording for common jobs in an Indian small or mid-sized company. They are only a start:
nothing here is published until HR edits and publishes the draft.
"""

from typing import Optional

from schemas.job_description import JobDescriptionTemplate


def _r(area: str, text: str, frequency: str, measure: Optional[str] = None, weight: Optional[float] = None) -> dict:
    return {"area": area, "text": text, "frequency": frequency, "measure": measure, "weight_pct": weight}


def _q(kind: str, text: str, years: Optional[int] = None, required: bool = True) -> dict:
    return {"kind": kind, "text": text, "years": years, "required": required}


_TEMPLATES: list[dict] = [
    {
        "code": "SALES_EXECUTIVE", "title": "Sales Executive", "job_family": "Sales", "job_level": "L2",
        "purpose": "Finds and converts new customers and grows sales from assigned leads and accounts.",
        "responsibilities": [
            _r("Leads", "Call or visit every new lead within one working day and log the outcome", "daily", "Leads contacted within 1 day", 25),
            _r("Pipeline", "Follow up open opportunities on their scheduled dates", "daily", "Follow-ups done on time", 20),
            _r("Quotations", "Prepare and send quotations, and follow them up until a decision", "weekly", "Quotations sent and closed", 20),
            _r("Targets", "Achieve the monthly sales target", "monthly", "Sales against target", 25),
            _r("Reporting", "Send a weekly report of activities, pipeline and forecast", "weekly", "Report sent on time", 10),
        ],
        "requirements": [
            _q("education", "Graduate in any discipline"),
            _q("experience", "Field or inside sales", 1),
            _q("skill", "Clear spoken and written communication; negotiation"),
            _q("language", "Hindi and English", required=False),
        ],
    },
    {
        "code": "BDM", "title": "Business Development Manager", "job_family": "Sales", "job_level": "L4",
        "purpose": "Opens new markets and large accounts and leads the sales team to its targets.",
        "responsibilities": [
            _r("Growth", "Identify new markets, segments and large accounts and plan how to win them", "monthly", "New accounts won", 25),
            _r("Team", "Set targets for the sales team and review their pipeline every week", "weekly", "Team target achievement", 25),
            _r("Deals", "Lead negotiations and proposals for large deals", "as_needed", "Large deals closed", 20),
            _r("Partners", "Build relationships with key customers and channel partners", "monthly", None, 15),
            _r("Reporting", "Present the monthly sales forecast and results to management", "monthly", "Forecast accuracy", 15),
        ],
        "requirements": [
            _q("education", "Graduate; MBA preferred"),
            _q("experience", "B2B sales, including leading a team", 5),
            _q("skill", "Negotiation, planning and presentation"),
        ],
    },
    {
        "code": "ACCOUNTANT", "title": "Accountant", "job_family": "Finance", "job_level": "L2",
        "purpose": "Keeps the books accurate and up to date and makes statutory filings on time.",
        "responsibilities": [
            _r("Books", "Record sales, purchases, expenses and bank entries", "daily", "Books up to date", 30),
            _r("Bank", "Reconcile bank accounts", "weekly", "Reconciliation done each week", 15),
            _r("Tax", "Prepare GST and TDS returns and payments", "monthly", "Filings on time, no penalties", 25),
            _r("Payables", "Check and process vendor bills and payments", "weekly", "Bills paid on due date", 15),
            _r("Reporting", "Prepare the monthly profit and loss and receivables report", "monthly", "Report by the 7th", 15),
        ],
        "requirements": [
            _q("education", "B.Com or equivalent"),
            _q("experience", "Accounting and GST", 2),
            _q("skill", "Tally or similar accounting software; Excel"),
        ],
    },
    {
        "code": "HR_EXECUTIVE", "title": "HR Executive", "job_family": "Human Resources", "job_level": "L2",
        "purpose": "Runs hiring, joining, attendance and employee records so people matters are handled on time.",
        "responsibilities": [
            _r("Hiring", "Source and screen candidates and schedule interviews for open positions", "daily", "Positions filled on time", 25),
            _r("Joining", "Complete joining formalities, documents and the onboarding checklist", "as_needed", "Onboarding completed in the first week", 20),
            _r("Attendance", "Maintain attendance and leave records and resolve gaps", "daily", "Attendance ready for payroll", 20),
            _r("Payroll", "Share attendance and changes for the monthly payroll", "monthly", "Inputs sent before the cut-off", 20),
            _r("Records", "Keep employee files and policies up to date", "monthly", None, 15),
        ],
        "requirements": [
            _q("education", "Graduate; MBA (HR) preferred"),
            _q("experience", "HR operations or recruitment", 1),
            _q("skill", "Communication, confidentiality, Excel"),
        ],
    },
    {
        "code": "SOFTWARE_DEVELOPER", "title": "Software Developer", "job_family": "Engineering", "job_level": "L2",
        "purpose": "Builds and maintains the company's software so that it works reliably for its users.",
        "responsibilities": [
            _r("Development", "Build features from the agreed requirements, with tests", "daily", "Tasks delivered on estimate", 40),
            _r("Quality", "Review teammates' code and fix reported defects", "daily", "Defects fixed within the agreed time", 20),
            _r("Releases", "Prepare, deploy and check releases", "as_needed", "Releases without rollback", 15),
            _r("Planning", "Estimate work and take part in sprint planning and reviews", "weekly", None, 15),
            _r("Documentation", "Keep technical notes and API documentation current", "monthly", None, 10),
        ],
        "requirements": [
            _q("education", "B.Tech / BCA / MCA or equivalent"),
            _q("experience", "Software development", 1),
            _q("skill", "The company's languages and frameworks; Git"),
        ],
    },
    {
        "code": "FIELD_TECHNICIAN", "title": "Field Technician", "job_family": "Service", "job_level": "L1",
        "purpose": "Installs, maintains and repairs equipment at customer sites, safely and on time.",
        "responsibilities": [
            _r("Service calls", "Attend assigned service calls on the scheduled day", "daily", "Calls closed on the same day", 35),
            _r("Installation", "Install and test new equipment at customer sites", "as_needed", "Installations without repeat visits", 25),
            _r("Maintenance", "Carry out planned preventive maintenance", "monthly", "Maintenance visits done as planned", 20),
            _r("Reporting", "Update each job with work done, parts used and customer sign-off", "daily", "Job sheets complete", 15),
            _r("Safety", "Follow safety rules and keep tools in good order", "daily", None, 5),
        ],
        "requirements": [
            _q("education", "ITI or diploma in the relevant trade"),
            _q("experience", "Field service", 1, required=False),
            _q("other", "Two-wheeler and driving licence", required=False),
        ],
    },
    {
        "code": "STORE_KEEPER", "title": "Store Keeper", "job_family": "Operations", "job_level": "L1",
        "purpose": "Receives, stores and issues stock and keeps stock records accurate.",
        "responsibilities": [
            _r("Receiving", "Check incoming goods against the purchase order and record the receipt", "daily", "Receipts recorded the same day", 25),
            _r("Issuing", "Issue material against approved requests and record it", "daily", "Issues recorded", 25),
            _r("Stock", "Count stock and reconcile with the records", "monthly", "Stock difference", 25),
            _r("Reorder", "Raise requests when stock reaches the reorder level", "weekly", "No stock-outs", 15),
            _r("Upkeep", "Keep the store clean, labelled and safe", "daily", None, 10),
        ],
        "requirements": [
            _q("education", "12th pass or graduate"),
            _q("experience", "Stores or warehouse", 1, required=False),
            _q("skill", "Basic computer and record keeping"),
        ],
    },
    {
        "code": "OFFICE_ASSISTANT", "title": "Office Assistant", "job_family": "Administration", "job_level": "L1",
        "purpose": "Keeps the office running day to day: supplies, mail, visitors and small errands.",
        "responsibilities": [
            _r("Office", "Open and close the office and keep it clean and ready", "daily", None, 30),
            _r("Supplies", "Keep stationery and pantry supplies stocked", "weekly", "No shortages", 20),
            _r("Mail", "Receive, record and deliver couriers and documents", "daily", "Nothing lost or late", 20),
            _r("Visitors", "Receive visitors and direct them", "daily", None, 15),
            _r("Errands", "Run bank, post-office and other errands as asked", "as_needed", None, 15),
        ],
        "requirements": [
            _q("education", "10th or 12th pass"),
            _q("other", "Two-wheeler", required=False),
        ],
    },
    {
        "code": "TEAM_LEAD", "title": "Team Lead", "job_family": "Management", "job_level": "L3",
        "purpose": "Leads a team to deliver its work on time and to standard, and develops its people.",
        "responsibilities": [
            _r("Planning", "Plan and assign the team's work and check progress every day", "daily", "Work delivered on time", 30),
            _r("Quality", "Review the team's output before it goes out", "daily", "Rework rate", 20),
            _r("People", "Hold one-to-ones, give feedback and approve leave", "weekly", "Team attendance and retention", 20),
            _r("Reporting", "Report progress, risks and needs to the manager", "weekly", "Report on time", 15),
            _r("Improvement", "Find and fix recurring problems in the team's way of working", "monthly", None, 15),
        ],
        "requirements": [
            _q("experience", "In the team's field, including guiding others", 3),
            _q("skill", "Planning, communication, problem solving"),
        ],
    },
    {
        "code": "BRANCH_MANAGER", "title": "Branch Manager", "job_family": "Management", "job_level": "L5",
        "purpose": "Runs a branch profitably: its sales, service, people and compliance.",
        "responsibilities": [
            _r("Business", "Achieve the branch's sales and collection targets", "monthly", "Targets met", 30),
            _r("Operations", "Make sure service and delivery meet the agreed standards", "weekly", "Customer complaints", 20),
            _r("People", "Hire, lead and review the branch staff", "monthly", "Attrition", 20),
            _r("Cost", "Control branch expenses against the budget", "monthly", "Spend within budget", 15),
            _r("Compliance", "Keep licences, records and audits in order", "quarterly", "Audit findings closed", 15),
        ],
        "requirements": [
            _q("education", "Graduate; MBA preferred"),
            _q("experience", "Including running a team or a branch", 7),
            _q("skill", "Leadership, sales, cost control"),
        ],
    },
    {
        "code": "CUSTOMER_SUPPORT", "title": "Customer Support Executive", "job_family": "Service", "job_level": "L1",
        "purpose": "Answers customers' questions and complaints quickly and gets them resolved.",
        "responsibilities": [
            _r("Tickets", "Answer calls, emails and chats and log each one as a ticket", "daily", "First response time", 35),
            _r("Resolution", "Resolve or route each ticket and follow it until it is closed", "daily", "Tickets closed within the service level", 30),
            _r("Feedback", "Ask closed customers for feedback and record it", "daily", "Customer satisfaction score", 15),
            _r("Knowledge", "Keep answers to common questions up to date", "monthly", None, 10),
            _r("Reporting", "Report recurring problems to the team lead", "weekly", None, 10),
        ],
        "requirements": [
            _q("education", "12th pass or graduate"),
            _q("skill", "Patient, clear communication; basic computer"),
            _q("language", "Hindi and English"),
        ],
    },
    {
        "code": "DIGITAL_MARKETING_EXECUTIVE", "title": "Digital Marketing Executive", "job_family": "Marketing", "job_level": "L2",
        "purpose": "Brings in leads online through ads, search, social media and the website.",
        "responsibilities": [
            _r("Ads", "Run and optimise paid campaigns within the budget", "daily", "Cost per lead", 30),
            _r("Search", "Improve the website's search ranking and content", "weekly", "Organic traffic", 20),
            _r("Social", "Plan and publish posts on the company's social media", "weekly", "Engagement", 20),
            _r("Leads", "Make sure every online lead reaches sales the same day", "daily", "Leads passed on the same day", 15),
            _r("Reporting", "Report spend, leads and results for each campaign", "monthly", "Report on time", 15),
        ],
        "requirements": [
            _q("education", "Graduate"),
            _q("experience", "Running online ads", 1),
            _q("skill", "Google Ads, Meta Ads, Analytics, basic design tools"),
        ],
    },
    {
        "code": "PROJECT_MANAGER", "title": "Project Manager", "job_family": "Management", "job_level": "L4",
        "purpose": "Delivers customer projects on time, within budget and to the agreed scope.",
        "responsibilities": [
            _r("Planning", "Plan each project's scope, schedule, people and budget", "as_needed", "Plans approved before start", 20),
            _r("Tracking", "Track progress against the plan and act on delays", "weekly", "Milestones on time", 30),
            _r("Customer", "Keep the customer informed and manage change requests", "weekly", "Customer satisfaction", 20),
            _r("Risk", "Find risks early and agree how to handle them", "weekly", None, 15),
            _r("Closure", "Close projects with sign-off, billing and lessons learned", "as_needed", "Billing raised on completion", 15),
        ],
        "requirements": [
            _q("education", "Graduate; PMP or similar preferred"),
            _q("experience", "Running projects", 4),
            _q("skill", "Planning, communication, budgeting"),
        ],
    },
    {
        "code": "DRIVER", "title": "Driver", "job_family": "Administration", "job_level": "L1",
        "purpose": "Drives the company's vehicle safely and keeps it in good condition.",
        "responsibilities": [
            _r("Driving", "Drive staff, goods or guests safely and on time", "daily", "Trips on time", 50),
            _r("Vehicle", "Check fuel, tyres and cleanliness before each trip", "daily", None, 20),
            _r("Logbook", "Record every trip and fuel fill in the logbook", "daily", "Logbook complete", 20),
            _r("Servicing", "Take the vehicle for servicing on schedule", "quarterly", None, 10),
        ],
        "requirements": [
            _q("other", "Valid driving licence for the vehicle class"),
            _q("experience", "Driving", 2),
        ],
    },
    {
        "code": "RECEPTIONIST", "title": "Receptionist", "job_family": "Administration", "job_level": "L1",
        "purpose": "Is the first point of contact for visitors and callers.",
        "responsibilities": [
            _r("Front desk", "Receive visitors, record them in the visitor log and inform the host", "daily", None, 35),
            _r("Calls", "Answer and transfer calls and take messages", "daily", "Calls answered", 30),
            _r("Meetings", "Book meeting rooms and arrange refreshments", "daily", None, 20),
            _r("Couriers", "Receive and dispatch couriers", "daily", None, 15),
        ],
        "requirements": [
            _q("education", "12th pass or graduate"),
            _q("skill", "Polite, clear communication"),
            _q("language", "Hindi and English"),
        ],
    },
]

TEMPLATES: dict[str, JobDescriptionTemplate] = {t["code"]: JobDescriptionTemplate.model_validate(t) for t in _TEMPLATES}


def list_templates() -> list[JobDescriptionTemplate]:
    return list(TEMPLATES.values())


def get_template(code: str) -> Optional[JobDescriptionTemplate]:
    return TEMPLATES.get(code.strip().upper())
