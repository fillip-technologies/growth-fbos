"""
A small explicit list of countries by the names Apollo uses (no library): ISO-2 to its name for the
search location, and the names (and common alternatives) back to ISO-2 for what Apollo answers.
A country not listed here comes back as unknown, which is blocked.
"""

from typing import Optional

COUNTRY_NAMES = {
    "AE": "United Arab Emirates", "AR": "Argentina", "AT": "Austria", "AU": "Australia", "BD": "Bangladesh",
    "BE": "Belgium", "BR": "Brazil", "CA": "Canada", "CH": "Switzerland", "CL": "Chile", "CN": "China",
    "CO": "Colombia", "CZ": "Czechia", "DE": "Germany", "DK": "Denmark", "EG": "Egypt", "ES": "Spain",
    "FI": "Finland", "FR": "France", "GB": "United Kingdom", "GR": "Greece", "HK": "Hong Kong",
    "ID": "Indonesia", "IE": "Ireland", "IL": "Israel", "IN": "India", "IT": "Italy", "JP": "Japan",
    "KE": "Kenya", "KR": "South Korea", "LK": "Sri Lanka", "MX": "Mexico", "MY": "Malaysia",
    "NG": "Nigeria", "NL": "Netherlands", "NO": "Norway", "NP": "Nepal", "NZ": "New Zealand",
    "PH": "Philippines", "PK": "Pakistan", "PL": "Poland", "PT": "Portugal", "QA": "Qatar",
    "SA": "Saudi Arabia", "SE": "Sweden", "SG": "Singapore", "TH": "Thailand", "TR": "Turkey",
    "US": "United States", "VN": "Vietnam", "ZA": "South Africa",
}

_ALTERNATIVE_NAMES = {
    "usa": "US", "united states of america": "US", "u.s.": "US", "u.s.a.": "US", "america": "US",
    "uk": "GB", "great britain": "GB", "england": "GB", "scotland": "GB", "wales": "GB",
    "northern ireland": "GB", "uae": "AE", "korea": "KR", "republic of korea": "KR", "czech republic": "CZ",
    "viet nam": "VN", "turkiye": "TR", "türkiye": "TR", "holland": "NL",
}

_ISO_BY_NAME = {name.lower(): iso for iso, name in COUNTRY_NAMES.items()} | _ALTERNATIVE_NAMES


def iso_from_name(name: Optional[str]) -> Optional[str]:
    """`India` -> `IN`; a name not in the list (or blank) -> None."""
    return _ISO_BY_NAME.get((name or "").strip().lower())


def name_of(iso: str) -> Optional[str]:
    return COUNTRY_NAMES.get(iso)
