"""
Who may be approached: country rules and the do-not-contact list, and the normal forms (email,
E.164 phone, domain) both are matched on.
"""

import re
import uuid
from dataclasses import dataclass
from typing import Iterable, Optional

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from exceptions import CountryBlockedError, DoNotContactError, InvalidCountryError
from models.prospect import ProspectCountryRule, ProspectDoNotContact

EMAIL_ALLOWED = "email_allowed"
CALL_ONLY = "call_only"
BLOCKED = "blocked"
RULES = (EMAIL_ALLOWED, CALL_ONLY, BLOCKED)

# Starting rules, to be confirmed by a lawyer (plan "Contacting people"). Every other country, and a
# prospect whose country is unknown, starts blocked until someone reviews it.
# email_allowed: email and mobile may both be revealed; call_only: mobile only; blocked: nothing.
DEFAULT_COUNTRY_RULES = {"US": EMAIL_ALLOWED, "GB": EMAIL_ALLOWED, "IN": EMAIL_ALLOWED}

# Providers whose domain says nothing about the business: never matched on, never listed as a domain.
FREE_MAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.in", "yahoo.co.in", "yahoo.co.uk", "ymail.com",
    "outlook.com", "outlook.in", "hotmail.com", "hotmail.co.uk", "live.com", "msn.com", "icloud.com",
    "me.com", "mac.com", "aol.com", "proton.me", "protonmail.com", "rediffmail.com", "gmx.com", "gmx.net",
    "mail.com", "yandex.com", "yandex.ru", "qq.com", "163.com", "126.com", "zoho.com", "rocketmail.com",
})


def is_free_mail(domain: Optional[str]) -> bool:
    return (domain or "").lower() in FREE_MAIL_DOMAINS

_COUNTRY = re.compile(r"^[A-Za-z]{2}$")


def normalize_country(value: Optional[str]) -> Optional[str]:
    """ISO-2 in capitals; blank is unknown (None)."""
    text = (value or "").strip()
    if not text:
        return None
    if not _COUNTRY.match(text):
        raise InvalidCountryError(text)
    return text.upper()


_EMAIL = re.compile(
    r"^[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)


def normalize_email(value: Optional[str]) -> Optional[str]:
    """Lower-cased when it has the shape of an address (a dotted local part, a domain with a TLD); else None."""
    text = (value or "").strip().lower()
    if len(text) > 254 or not _EMAIL.match(text) or len(text.split("@", 1)[0]) > 64:
        return None
    return text


def normalize_phone(value: Optional[str], default_country: Optional[str] = None) -> Optional[str]:
    """
    E.164 (+ and digits). A number with its country code (a leading + or 00) is read as it is. A local
    one is read only for India (`default_country` "IN"): 10 digits starting 6-9, optionally with a
    leading 0, or 91 and 10 digits. Anything else is None, so nothing is guessed.
    """
    text = (value or "").strip()
    if text.startswith("00"):
        text = "+" + text[2:]
    digits = re.sub(r"\D", "", text)
    if text.startswith("+"):
        return f"+{digits}" if 8 <= len(digits) <= 15 else None
    if (default_country or "").upper() != "IN":
        return None
    if re.fullmatch(r"0?[6-9]\d{9}", digits):
        return f"+91{digits[-10:]}"
    if re.fullmatch(r"91[6-9]\d{9}", digits):
        return f"+{digits}"
    return None


def normalize_domain(value: Optional[str]) -> Optional[str]:
    """`https://www.Acme.com/contact` -> `acme.com`."""
    text = (value or "").strip().lower()
    if not text:
        return None
    text = re.sub(r"^[a-z][a-z0-9+.-]*://", "", text)
    text = text.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].rsplit("@", 1)[-1].split(":", 1)[0]
    text = text.removeprefix("www.").strip(".")
    return text if "." in text else None


def email_domain(email: Optional[str]) -> Optional[str]:
    normal = normalize_email(email)
    return normalize_domain(normal.rsplit("@", 1)[1]) if normal else None


@dataclass(frozen=True)
class EffectiveRule:
    country: Optional[str]
    rule: str
    # default: the built-in starting rule; reviewed: set by a person for this organization.
    origin: str


async def country_overrides(session: AsyncSession, org_id: uuid.UUID) -> dict[str, ProspectCountryRule]:
    rows = (await session.execute(select(ProspectCountryRule).where(ProspectCountryRule.organization_id == org_id))).scalars()
    return {row.country: row for row in rows}


def effective_rule(country: Optional[str], overrides: dict[str, ProspectCountryRule]) -> EffectiveRule:
    """An unknown country is always blocked; a known one by a person's review, else the default, else blocked."""
    if country is None:
        return EffectiveRule(None, BLOCKED, "default")
    reviewed = overrides.get(country)
    if reviewed is not None:
        return EffectiveRule(country, reviewed.rule, "reviewed")
    return EffectiveRule(country, DEFAULT_COUNTRY_RULES.get(country, BLOCKED), "default")


def require_rule_allows(rule: EffectiveRule, channel: str) -> None:
    """`channel` is `email`, `phone` or `lead`; raises 409 COUNTRY_BLOCKED unless the rule clears it."""
    if not rule_allows(rule, channel):
        raise CountryBlockedError(
            rule.country, rule.rule, {"email": "reveal an email", "phone": "reveal a mobile", "lead": "add as a lead"}[channel]
        )


def rule_allows(rule: EffectiveRule, channel: str) -> bool:
    """email_allowed clears every channel; call_only the phone and adding as a lead; blocked none."""
    if rule.rule == EMAIL_ALLOWED:
        return True
    return rule.rule == CALL_ONLY and channel in ("phone", "lead")


async def do_not_contact_entries(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    emails: Iterable[Optional[str]] = (),
    phones: Iterable[Optional[str]] = (),
    domains: Iterable[Optional[str]] = (),
    phone_country: Optional[str] = "IN",
) -> list[ProspectDoNotContact]:
    """
    The list's entries matching any email, phone or domain (an email's own domain counts, a free
    mail provider's does not). Local phone numbers are read as `phone_country`'s (India by default).
    """
    wanted_emails = {e for e in (normalize_email(v) for v in emails) if e}
    wanted_phones = {p for p in (normalize_phone(v, phone_country) for v in phones) if p}
    wanted_domains = {
        d
        for d in ({normalize_domain(v) for v in domains} | {email_domain(e) for e in wanted_emails})
        if d and not is_free_mail(d)
    }
    clauses = []
    for kind, values in (("email", wanted_emails), ("phone", wanted_phones), ("domain", wanted_domains)):
        if values:
            clauses.append((ProspectDoNotContact.kind == kind) & ProspectDoNotContact.value.in_(values))
    if not clauses:
        return []
    return list(
        (
            await session.execute(
                select(ProspectDoNotContact).where(ProspectDoNotContact.organization_id == org_id, or_(*clauses))
            )
        ).scalars()
    )


def entries_meta(entries: Iterable[ProspectDoNotContact]) -> list[dict]:
    return [{"id": str(entry.id), "kind": entry.kind, "value": entry.value} for entry in entries]


async def require_not_do_not_contact(
    session: AsyncSession,
    org_id: uuid.UUID,
    *,
    emails: Iterable[Optional[str]] = (),
    phones: Iterable[Optional[str]] = (),
    domains: Iterable[Optional[str]] = (),
    phone_country: Optional[str] = "IN",
) -> None:
    entries = await do_not_contact_entries(
        session, org_id, emails=emails, phones=phones, domains=domains, phone_country=phone_country
    )
    if entries:
        raise DoNotContactError(entries_meta(entries))
