"""
The kinds of HR letter, the built-in wording, and filling a letter's text from its fields.

Adding a letter FBOS can write means one entry with `subject` and `body`. The other kinds can only be
filed: old letters kept as a scan.
"""

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
import re
from typing import Mapping, Optional

from exceptions import ValidationFailedError

# Known only when the letter is drawn, so a draft may still show it.
COMPANY_NAME = "company_name"

COMMON_FIELDS = {
    "employee_name": "Employee's full name",
    "employee_code": "Employee code",
    "designation": "Designation",
    COMPANY_NAME: "Company name",
}
INCREMENT_FIELDS = {
    "effective_date": "Date the new salary starts",
    "old_ctc": "Annual salary before",
    "new_ctc": "Annual salary now",
    "increment_amount": "Yearly increase",
    "increment_percent": "Increase in percent",
}
EXPLANATION_NOTICE_FIELDS = {
    "case_code": "Case code",
    "category": "Category",
    "incident_date": "Date of incident",
    "incident_details": "Incident description",
    "reply_due_date": "Reply due date",
}
WARNING_FIELDS = {
    "case_code": "Case code",
    "category": "Category",
    "incident_date": "Date of incident",
    "incident_details": "Incident description",
    "warning_level": "Warning level",
    "decision_reason": "Reason for decision",
    "active_months": "Active period",
}

SAMPLE_VALUES = {
    "employee_name": "Asha Verma",
    "employee_code": "EMP-2026-0001",
    "designation": "Software Engineer",
    "effective_date": "01 April 2026",
    "old_ctc": "₹6,00,000",
    "new_ctc": "₹6,90,000",
    "increment_amount": "₹90,000",
    "increment_percent": "15%",
    "case_code": "CASE-2026-0001",
    "category": "Attendance",
    "incident_date": "15 March 2026",
    "incident_details": "Late arrival on three consecutive working days without prior notice.",
    "reply_due_date": "25 March 2026",
    "warning_level": "Written warning",
    "decision_reason": "Repeated unexcused late arrivals after prior discussion.",
    "active_months": "12 months",
}

_INCREMENT_BODY = """Dear {{employee_name}},

We are pleased to inform you that your salary has been revised with effect from {{effective_date}}.

Your annual cost to company (CTC) changes from {{old_ctc}} to {{new_ctc}}, an increase of {{increment_amount}} ({{increment_percent}}).

All other terms and conditions of your employment remain unchanged. Please treat the details of this letter as confidential.

We thank you for your contribution and look forward to your continued success with us.

Yours sincerely,

Human Resources
{{company_name}}"""

_EXPLANATION_NOTICE_BODY = """Dear {{employee_name}},

An incident has been recorded under reference {{case_code}} ({{category}}, dated {{incident_date}}):

{{incident_details}}

Please submit your written explanation by {{reply_due_date}}.

No decision has been made on this matter. Your explanation will be considered before any action is taken.

Yours sincerely,

Human Resources
{{company_name}}"""

_WARNING_BODY = """Dear {{employee_name}},

Following review of reference {{case_code}} ({{category}}, dated {{incident_date}}), this {{warning_level}} is issued to you.

Incident: {{incident_details}}

Reason: {{decision_reason}}

This warning will remain active for {{active_months}} from the date of this letter.

Please acknowledge receipt of this letter. Acknowledging receipt confirms only that you received this letter, not that you agree with it.

Yours sincerely,

Human Resources
{{company_name}}"""


@dataclass(frozen=True)
class LetterType:
    code: str
    label: str
    prefix: str = ""  # of its number: INC/2026/0001
    shows_pay: bool = False  # also needs the compensation permission
    shows_discipline: bool = False  # also needs the discipline permission
    subject: Optional[str] = None  # the built-in wording; None when FBOS does not write this kind
    body: Optional[str] = None
    fields: Mapping[str, str] = None  # type: ignore[assignment]

    @property
    def is_written(self) -> bool:
        return self.body is not None


LETTER_TYPES: dict[str, LetterType] = {
    t.code: t
    for t in (
        LetterType(
            "increment", "Increment letter", "INC", shows_pay=True, subject="Salary revision",
            body=_INCREMENT_BODY, fields={**COMMON_FIELDS, **INCREMENT_FIELDS},
        ),
        LetterType(
            "explanation_notice", "Request for explanation", "SCN", shows_discipline=True,
            subject="Request for explanation ({{case_code}})",
            body=_EXPLANATION_NOTICE_BODY, fields={**COMMON_FIELDS, **EXPLANATION_NOTICE_FIELDS},
        ),
        LetterType(
            "warning", "Warning letter", "WRN", shows_discipline=True,
            subject="{{warning_level}} ({{case_code}})",
            body=_WARNING_BODY, fields={**COMMON_FIELDS, **WARNING_FIELDS},
        ),
        # Filed only. An old offer, appointment or promotion letter normally states the salary.
        LetterType("offer", "Offer letter", shows_pay=True),
        LetterType("appointment", "Appointment letter", shows_pay=True),
        LetterType("promotion", "Promotion letter", shows_pay=True),
        LetterType("confirmation", "Confirmation letter"),
        LetterType("experience", "Experience letter"),
        LetterType("relieving", "Relieving letter"),
        LetterType("other", "Other letter"),
    )
}
PAY_TYPES = tuple(code for code, t in LETTER_TYPES.items() if t.shows_pay)
DISCIPLINE_TYPES = tuple(code for code, t in LETTER_TYPES.items() if t.shows_discipline)

_PLACEHOLDER = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}")


def get_letter_type(code: str) -> LetterType:
    letter_type = LETTER_TYPES.get(code)
    if letter_type is None:
        raise ValidationFailedError("letter_type", f"Unknown letter type '{code}'")
    return letter_type


def written_type(code: str) -> LetterType:
    letter_type = get_letter_type(code)
    if not letter_type.is_written:
        raise ValidationFailedError("letter_type", f"FBOS does not write a {letter_type.label.lower()}; an old one can be filed")
    return letter_type


def placeholders(text: str) -> list[str]:
    return list(dict.fromkeys(_PLACEHOLDER.findall(text)))


def fill(text: str, values: Mapping[str, Optional[str]]) -> str:
    """The text with every known, non-empty field filled in; the others stay visible as {{field}}."""
    return _PLACEHOLDER.sub(lambda m: values.get(m[1]) or m[0], text)


def missing_fields(*texts: str) -> list[str]:
    """Fields a draft still shows unfilled, apart from the company name (added when it is drawn)."""
    return [name for name in dict.fromkeys(n for t in texts for n in placeholders(t)) if name != COMPANY_NAME]


def check_template(letter_type: LetterType, subject: str, body: str) -> None:
    for field, text in (("subject", subject), ("body", body)):
        unknown = [name for name in placeholders(text) if name not in letter_type.fields]
        if unknown:
            raise ValidationFailedError(field, f"Unknown field '{{{{{unknown[0]}}}}}'")


def format_date(value: date) -> str:
    return f"{value:%d %B %Y}"


def format_percent(value: Decimal) -> str:
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    return f"{text}%"


def format_money(amount: Decimal, currency: str) -> str:
    """₹12,34,567 in rupees (lakh grouping); USD 1,234,567 otherwise. Paise only when there are any."""
    whole, _, decimals = f"{amount:.2f}".partition(".")
    tail = "" if decimals == "00" else f".{decimals}"
    if currency.upper() != "INR":
        return f"{currency.upper()} {int(whole):,}{tail}"
    head, last = whole[:-3], whole[-3:]
    groups = []
    while head:
        groups.insert(0, head[-2:])
        head = head[:-2]
    return f"₹{','.join([*groups, last])}{tail}"
