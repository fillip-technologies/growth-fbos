"""
Message text from a template: `{{variable}}` is replaced by the event's value, and nothing else is
ever evaluated (no expressions, no filters, no code, no lookups into objects).

A value is inserted once and never read again, so a value that itself contains `{{x}}` stays as
written. A variable the event did not send becomes empty text.
"""

import re
from collections.abc import Mapping
from typing import Any, Optional

_VARIABLE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_LINE_BREAKS = re.compile(r"[\r\n]+")


def variables_in(template: str) -> list[str]:
    """The variable names a template uses, once each, in order."""
    return list(dict.fromkeys(_VARIABLE.findall(template)))


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def render(template: str, values: Mapping[str, Any]) -> str:
    return _VARIABLE.sub(lambda match: _text(values.get(match.group(1))), template)


def render_subject(template: str, values: Mapping[str, Any]) -> str:
    """A subject is one line: line breaks in a value can't start a new mail header."""
    return _LINE_BREAKS.sub(" ", render(template, values)).strip()[:255]


def event_values(
    data: Optional[Mapping[str, Any]], *, title: str, body: str, customer: Optional[Mapping[str, Any]] = None
) -> dict[str, Any]:
    """What a template can use: the event's own variables, plus `title`, `body` and the customer's name."""
    values: dict[str, Any] = {"title": title, "body": body}
    if customer:
        values["customer_name"] = customer.get("name")
    values.update(data or {})
    return values


def one_line(text: str) -> str:
    """Text with its line breaks turned into spaces, for a subject made without a template."""
    return _LINE_BREAKS.sub(" ", text).strip()[:255]
