"""Phone numbers in E.164 (+<country code><number>), the form SMS and WhatsApp providers take."""

import re
from typing import Optional

_NOT_DIGITS = re.compile(r"[\s().\-]")
DEFAULT_COUNTRY_CODE = "91"
# How many digits a local (national) number has, for the countries FBOS companies are most likely in.
# A country not listed takes any local number of 6 to 12 digits.
NATIONAL_LENGTHS: dict[str, frozenset[int]] = {
    "91": frozenset({10}),        # India
    "1": frozenset({10}),         # USA, Canada
    "44": frozenset({10}),        # United Kingdom
    "971": frozenset({8, 9}),     # United Arab Emirates
    "966": frozenset({9}),        # Saudi Arabia
    "974": frozenset({8}),        # Qatar
    "965": frozenset({8}),        # Kuwait
    "968": frozenset({8}),        # Oman
    "973": frozenset({8}),        # Bahrain
    "65": frozenset({8}),         # Singapore
    "61": frozenset({9}),         # Australia
    "977": frozenset({10}),       # Nepal
    "880": frozenset({10}),       # Bangladesh
    "94": frozenset({9}),         # Sri Lanka
}
_E164 = re.compile(r"^\+[1-9][0-9]{7,14}$")


def normalize_phone(raw: Optional[str], default_country_code: Optional[str] = None) -> Optional[str]:
    """
    '+91 98765-43210' -> '+919876543210'. A number with no country code is taken to be in the
    organization's home country (its notification defaults, 91 unless set): '9876543210' and
    '09876543210' become '+919876543210'. Returns None when no valid number can be made.
    """
    if not raw:
        return None
    cleaned = _NOT_DIGITS.sub("", raw.strip())
    country = (default_country_code or DEFAULT_COUNTRY_CODE).lstrip("+")
    if cleaned.startswith("00"):
        cleaned = "+" + cleaned[2:]
    if not cleaned.startswith("+"):
        if not cleaned.isdigit():
            return None
        if cleaned.startswith("0"):
            cleaned = cleaned[1:]
        lengths = NATIONAL_LENGTHS.get(country)
        if not (len(cleaned) in lengths if lengths else 6 <= len(cleaned) <= 12):
            return None
        cleaned = f"+{country}{cleaned}"
    return cleaned if _E164.match(cleaned) else None
