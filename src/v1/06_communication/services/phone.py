"""Phone numbers in E.164 (+<country code><number>), the form SMS and WhatsApp providers take."""

import re
from typing import Optional

from config import settings

_NOT_DIGITS = re.compile(r"[\s().\-]")
_E164 = re.compile(r"^\+[1-9][0-9]{7,14}$")


def normalize_phone(raw: Optional[str], default_country_code: Optional[str] = None) -> Optional[str]:
    """
    '+91 98765-43210' -> '+919876543210'. A number with no country code is taken to be in the
    organization's home country (`DEFAULT_PHONE_COUNTRY_CODE`, 91 unless set): '9876543210' and
    '09876543210' become '+919876543210'. Returns None when no valid number can be made.
    """
    if not raw:
        return None
    cleaned = _NOT_DIGITS.sub("", raw.strip())
    country = (default_country_code or settings.default_phone_country_code).lstrip("+")
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    if not cleaned.startswith("+"):
        if not cleaned.isdigit():
            return None
        if cleaned.startswith("0"):
            cleaned = cleaned[1:]
        if len(cleaned) == 10:
            cleaned = f"+{country}{cleaned}"
        else:
            return None
    return cleaned if _E164.match(cleaned) else None
