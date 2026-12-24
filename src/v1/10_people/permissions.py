"""
People (HCM & ATS) service permission codes, matching identity catalog naming (`people.<entity>.<action>`).
"""

# Recruitment & ATS
RECRUITMENT_READ = "people.recruitment.read"
RECRUITMENT_MANAGE = "people.recruitment.manage"
# An interviewer: sees the interviews assigned to them and gives feedback on those only.
RECRUITMENT_INTERVIEW = "people.recruitment.interview"

# Core Employee Management
EMPLOYEE_READ = "people.employee.read"
EMPLOYEE_MANAGE = "people.employee.manage"
WORKER_IMPORT = "people.worker.import"

# Job descriptions: `write` drafts them (HR, department heads); `manage` publishes and retires them, edits
# designations, links people to them, sees who accepted and switches job descriptions on for the company.
# Published job descriptions are read with EMPLOYEE_READ or RECRUITMENT_READ; drafts only with these two.
JOB_DESCRIPTION_WRITE = "people.job_description.write"
JOB_DESCRIPTION_MANAGE = "people.job_description.manage"

# Attendance & Shifts
ATTENDANCE_READ = "people.attendance.read"
ATTENDANCE_MANAGE = "people.attendance.manage"

# Leaves & Time Off
LEAVE_APPLY = "people.leave.apply"
LEAVE_APPROVE = "people.leave.approve"

# Compensation, Payroll & Expenses
COMPENSATION_READ = "people.compensation.read"
COMPENSATION_MANAGE = "people.compensation.manage"

# Promotions, demotions and transfers: anyone who manages employees may request one;
# approving needs this separate permission (and never the requester).
ROLE_CHANGE_APPROVE = "people.role_change.approve"
# Setup: who the standing approvers (HR head, finance) are.
ROLE_CHANGE_MANAGE = "people.role_change.manage"

# Appraisals. Everyone holds `read` for their own records (Identity's EVERYONE_HOLDS): the appraisals they
# are the employee, manager or second-level reviewer of. A full `read` (HR) sees all of them. `manage`
# sets up cycles, does the HR step, calibrates ratings and turns a result into a pay change.
APPRAISAL_READ = "people.appraisal.read"
APPRAISAL_MANAGE = "people.appraisal.manage"

# Training: courses, sessions, enrolments, certificates and training needs. Everyone holds `read` for
# their own records (and managers nominate direct reports and raise needs for them); `manage` sets up
# courses and sessions, records attendance/completion/certificates, and sees everyone's training.
TRAINING_READ = "people.training.read"
TRAINING_MANAGE = "people.training.manage"

# HR letters (increment and other letters). A letter that shows pay also needs the matching compensation
# code, and a discipline letter also needs the matching discipline code. Everyone reads their own issued
# letters under /workers/me without any of these.
LETTER_READ = "people.letter.read"
LETTER_MANAGE = "people.letter.manage"

# Disciplinary cases and warnings. Granted only by an administrator, never automatically.
DISCIPLINE_READ = "people.discipline.read"
DISCIPLINE_MANAGE = "people.discipline.manage"

# Education, certificates and additional documents. Reading one's own needs none; writing one's own
# needs submit_own (members hold it at first).
EMPLOYEE_FILE_SUBMIT_OWN = "people.employee_file.submit_own"
EMPLOYEE_FILE_READ = "people.employee_file.read"
EMPLOYEE_FILE_MANAGE = "people.employee_file.manage"
EMPLOYEE_FILE_VERIFY = "people.employee_file.verify"

# Employee background verification. Employees give or withdraw their own consent under /workers/me
# without any of these, and never see notes, details, proofs or mismatch results.
VERIFICATION_READ = "people.verification.read"
VERIFICATION_MANAGE = "people.verification.manage"

# Separation & Offboarding
SEPARATION_MANAGE = "people.separation.manage"

# Identity's own code for applying a role to a user: needed to decide which jobs bring which roles.
IDENTITY_ROLE_ASSIGNMENT_CREATE = "identity.role_assignment.create"

# The business summary (CEO Command Center): company-wide headcount, leave today and payroll total.
SUMMARY_READ = "people.summary.read"
