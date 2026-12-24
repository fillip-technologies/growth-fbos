"""
What a business website says about itself, read from its HTML with the standard library only.

The page is hostile input. Nothing here uses a regular expression that can backtrack on it: text is
scanned character by character with fixed limits (an address is cut out around each `@`, a number
around each `+`). The HTML parser sees at most the reader's byte cap, and the result keeps a few facts,
never the page's text.
"""

from dataclasses import dataclass, field
from html.parser import HTMLParser
import json
from typing import Optional
from urllib.parse import unquote, urlsplit

from services.countries import COUNTRY_NAMES, iso_from_name
from services.prospect_rules import is_free_mail, normalize_domain, normalize_email, normalize_phone

MAX_TEXT_CHARS = 200_000
MAX_LINKS = 400
MAX_JSON_LD_CHARS = 100_000
MAX_CANDIDATES = 200

ROLE_MAILBOXES = (
    "info", "sales", "contact", "hello", "enquiries", "enquiry", "office", "mail", "support", "admin", "care", "team",
    "business", "hi", "service", "customercare",
)
# Addresses that are a sample or a tracker, not a business's.
PLACEHOLDER_LOCALS = frozenset({
    "example", "test", "name", "yourname", "your-name", "your.name", "email", "you", "user", "username", "someone",
    "john.doe", "johndoe", "jane.doe", "janedoe", "firstname", "lastname", "first.last", "firstname.lastname",
    "foo", "bar", "sample", "demo", "noreply", "no-reply", "donotreply", "do-not-reply", "abuse", "postmaster",
    "webmaster", "hostmaster", "privacy", "dpo", "legal",
})
PLACEHOLDER_DOMAINS = frozenset({
    "example.com", "example.org", "example.net", "example.in", "example.co.uk", "domain.com", "yourdomain.com",
    "yoursite.com", "yourcompany.com", "company.com", "email.com", "test.com", "mysite.com", "website.com",
    "sentry.io", "sentry-next.wixpress.com", "wixpress.com", "godaddy.com", "domainsbyproxy.com",
})
NOT_AN_ADDRESS_ENDINGS = frozenset({
    "png", "jpg", "jpeg", "gif", "svg", "webp", "bmp", "ico", "css", "js", "json", "woff", "woff2", "ttf", "eot",
    "pdf", "mp4", "map", "html", "php",
})

_LOCAL_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._%+-'")
_DOMAIN_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-")
_PHONE_CHARS = frozenset("0123456789 ().-")

CONTACT_WORDS = ("contact", "reach", "get-in-touch", "getintouch", "enquir", "inquir")
ABOUT_WORDS = ("about", "who-we-are", "company", "our-story", "team")

# Phrases of pages that are not a business: parked, for sale, coming soon, a server's default page.
NOT_A_BUSINESS = (
    ("for_sale", ("this domain is for sale", "domain is for sale", "domain may be for sale", "buy this domain",
                  "this domain name is for sale", "make an offer on this domain", "is available for purchase")),
    ("parked", ("parked free", "domain parking", "this domain is parked", "this web page is parked", "parked domain",
                "this domain has been registered", "domain registered at", "hugedomains", "sedoparking", "afternic",
                "the domain owner may be")),
    ("coming_soon", ("website under maintenance", "site is under construction", "future home of")),
    ("default_page", ("welcome to nginx", "apache2 ubuntu default page", "apache2 debian default page",
                      "test page for the apache", "it works!", "iis windows server", "default web site page",
                      "index of /", "web server's default page", "plesk default page", "cpanel default page",
                      "account suspended", "site not found", "this site can't be reached")),
)
# Phrases real businesses also use ("new store coming soon", "builders: under construction"): they count only
# in the title, or on a page with little text.
WEAK_NOT_A_BUSINESS = (
    ("parked", ("related searches",)),
    ("coming_soon", ("coming soon", "launching soon", "under construction", "stay tuned", "opening soon")),
)
LITTLE_TEXT_CHARS = 600
MIN_BUSINESS_TEXT_CHARS = 120

# Calling code (digits) -> country; +1 and the shared +7 are shared, so they say nothing alone.
CALLING_CODES = {
    "91": "IN", "44": "GB", "971": "AE", "61": "AU", "49": "DE", "33": "FR", "39": "IT", "34": "ES", "31": "NL",
    "65": "SG", "86": "CN", "81": "JP", "82": "KR", "92": "PK", "880": "BD", "94": "LK", "977": "NP", "60": "MY",
    "62": "ID", "63": "PH", "66": "TH", "84": "VN", "852": "HK", "966": "SA", "974": "QA", "972": "IL", "27": "ZA",
    "234": "NG", "254": "KE", "20": "EG", "90": "TR", "55": "BR", "52": "MX", "54": "AR", "56": "CL", "57": "CO",
    "353": "IE", "64": "NZ", "46": "SE", "47": "NO", "45": "DK", "358": "FI", "41": "CH", "43": "AT", "32": "BE",
    "351": "PT", "30": "GR", "48": "PL", "420": "CZ",
}
# Domain endings that are not a country's in practice.
GENERIC_COUNTRY_ENDINGS = frozenset({"CO", "IO", "AI", "TV", "ME", "CC", "AC", "FM", "AM", "DJ", "SO", "WS", "TO"})


@dataclass
class PageFacts:
    title: str = ""
    site_names: list[str] = field(default_factory=list)  # og:site_name, application-name, ld+json name
    headings: list[str] = field(default_factory=list)
    text: str = ""
    address_text: str = ""
    mailtos: list[str] = field(default_factory=list)
    tels: list[str] = field(default_factory=list)
    links: list[tuple[str, str]] = field(default_factory=list)  # (href, anchor text)
    json_countries: list[str] = field(default_factory=list)
    json_emails: list[str] = field(default_factory=list)
    json_phones: list[str] = field(default_factory=list)


class _PageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.facts = PageFacts()
        self._skip = 0  # inside script/style/noscript/template
        self._in_title = False
        self._in_heading = False
        self._in_address = 0
        self._anchor_href: Optional[str] = None
        self._anchor_text: list[str] = []
        self._ld_json = False
        self._ld_buffer: list[str] = []
        self._text: list[str] = []
        self._text_len = 0
        self._heading: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        values = {name: (value or "") for name, value in attrs}
        self._text.append(" ")  # a tag ends a word: "x@y.com</p><a>s</a>" must not read as "x@y.coms"
        if tag in ("script", "style", "noscript", "template"):
            if tag == "script" and values.get("type", "").lower() == "application/ld+json":
                self._ld_json, self._ld_buffer = True, []
            else:
                self._skip += 1
        elif tag == "title":
            self._in_title = True
        elif tag in ("h1", "h2"):
            self._in_heading, self._heading = True, []
        elif tag == "address":
            self._in_address += 1
        elif tag == "meta":
            self._meta(values)
        elif tag == "a" and "href" in values:
            self._anchor_href, self._anchor_text = values["href"], []
            self._link(values["href"])

    def handle_endtag(self, tag: str) -> None:
        self._text.append(" ")
        if tag in ("script", "style", "noscript", "template"):
            if tag == "script" and self._ld_json:
                self._ld_json = False
                self._read_json_ld("".join(self._ld_buffer))
            elif self._skip:
                self._skip -= 1
        elif tag == "title":
            self._in_title = False
        elif tag in ("h1", "h2") and self._in_heading:
            self._in_heading = False
            heading = " ".join("".join(self._heading).split())
            if heading and len(self.facts.headings) < 10:
                self.facts.headings.append(heading[:200])
        elif tag == "address" and self._in_address:
            self._in_address -= 1
        elif tag == "a" and self._anchor_href is not None:
            if len(self.facts.links) < MAX_LINKS:
                self.facts.links.append((self._anchor_href[:500], " ".join("".join(self._anchor_text).split())[:100]))
            self._anchor_href = None

    def handle_data(self, data: str) -> None:
        if self._ld_json:
            if sum(len(part) for part in self._ld_buffer) < MAX_JSON_LD_CHARS:
                self._ld_buffer.append(data)
            return
        if self._skip:
            return
        if self._in_title:
            self.facts.title = (self.facts.title + data)[:300]
            return
        if self._in_heading:
            self._heading.append(data)
        if self._anchor_href is not None:
            self._anchor_text.append(data)
        if self._text_len < MAX_TEXT_CHARS:
            self._text.append(data)
            self._text_len += len(data)
        if self._in_address and len(self.facts.address_text) < 2000:
            self.facts.address_text += " " + data

    def _meta(self, values: dict[str, str]) -> None:
        key = (values.get("property") or values.get("name") or "").lower()
        content = " ".join(values.get("content", "").split())[:200]
        if content and key in ("og:site_name", "application-name", "apple-mobile-web-app-title") and len(self.facts.site_names) < 5:
            self.facts.site_names.append(content)

    def _link(self, href: str) -> None:
        lowered = href.strip()
        if lowered[:7].lower() == "mailto:" and len(self.facts.mailtos) < MAX_CANDIDATES:
            self.facts.mailtos.append(unquote(lowered[7:].split("?", 1)[0]))
        elif lowered[:4].lower() == "tel:" and len(self.facts.tels) < MAX_CANDIDATES:
            self.facts.tels.append(unquote(lowered[4:]))

    def _read_json_ld(self, raw: str) -> None:
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError):
            return
        stack, visited = [data], 0
        while stack and visited < 500:
            node = stack.pop()
            visited += 1
            if isinstance(node, list):
                stack.extend(node[:50])
            elif isinstance(node, dict):
                self._json_node(node)
                stack.extend(value for value in node.values() if isinstance(value, (dict, list)))

    def _json_node(self, node: dict) -> None:
        for key, bucket in (("email", self.facts.json_emails), ("telephone", self.facts.json_phones)):
            value = node.get(key)
            if isinstance(value, str) and len(bucket) < 20:
                bucket.append(value[:100])
        country = node.get("addressCountry")
        if isinstance(country, dict):
            country = country.get("name")
        if isinstance(country, str) and len(self.facts.json_countries) < 10:
            self.facts.json_countries.append(country[:60])
        name = node.get("name")
        if isinstance(name, str) and node.get("@type") in ("Organization", "LocalBusiness", "Corporation") and len(self.facts.site_names) < 5:
            self.facts.site_names.append(" ".join(name.split())[:200])


def parse_page(html: str) -> PageFacts:
    parser = _PageParser()
    parser.feed(html)
    parser.close()
    facts = parser.facts
    facts.text = " ".join("".join(parser._text).split())[:MAX_TEXT_CHARS]
    facts.address_text = " ".join(facts.address_text.split())
    return facts


# ---------------------------------------------------------------- emails and phones


def emails_in_text(text: str) -> list[str]:
    """Addresses around each `@`, found by scanning outward over the characters an address may hold."""
    found: list[str] = []
    position = 0
    while len(found) < MAX_CANDIDATES:
        at = text.find("@", position)
        if at < 0:
            break
        position = at + 1
        start = at
        while start > 0 and at - start < 64 and text[start - 1] in _LOCAL_CHARS:
            start -= 1
        end = at + 1
        while end < len(text) and end - at < 255 and text[end] in _DOMAIN_CHARS:
            end += 1
        candidate = text[start:end].strip(".-_%+'")
        local, _, domain = candidate.partition("@")
        if local and domain:
            found.append(f"{local.strip('.')}@{domain.strip('.-')}")
    return found


def _clean_email(raw: str) -> Optional[str]:
    email = normalize_email(raw)
    if email is None:
        return None
    local, domain = email.split("@", 1)
    ending = domain.rsplit(".", 1)[-1]
    if ending in NOT_AN_ADDRESS_ENDINGS or domain in PLACEHOLDER_DOMAINS or local in PLACEHOLDER_LOCALS:
        return None
    if domain.startswith("example.") or domain.endswith(".example") or any(ch.isdigit() for ch in ending):
        return None
    if local.startswith(("u00", "x0")) and len(local) > 12:  # an escaped character, not a name
        return None
    return email


def rank_emails(candidates: list[str], site_domain: Optional[str]) -> list[str]:
    """Distinct usable addresses, best first: on the site's own domain and a role mailbox (info@, sales@...) lead."""
    own = normalize_domain(site_domain)
    ranked: dict[str, tuple[int, int]] = {}
    for position, raw in enumerate(candidates):
        email = _clean_email(raw)
        if email is None or email in ranked:
            continue
        local, domain = email.split("@", 1)
        on_site = bool(own) and (domain == own or domain.endswith("." + own))
        role = local.split(".", 1)[0].split("+", 1)[0] in ROLE_MAILBOXES
        score = (0 if on_site and role else 1 if on_site else 2 if role and not is_free_mail(domain) else 3 if role else 4)
        ranked[email] = (score, position)
    return sorted(ranked, key=ranked.__getitem__)


def phones_in_text(text: str) -> list[str]:
    """Numbers that start with + and a country code, scanned around each `+` (no local numbers are guessed)."""
    found: list[str] = []
    position = 0
    while len(found) < MAX_CANDIDATES:
        plus = text.find("+", position)
        if plus < 0:
            break
        position = plus + 1
        end = plus + 1
        while end < len(text) and end - plus <= 24 and text[end] in _PHONE_CHARS:
            end += 1
        phone = normalize_phone(text[plus:end].strip(" .-"))
        if phone is not None and phone.startswith("+91") and len(phone) > 13:
            phone = phone[:13]  # an Indian number is 12 digits: what follows it in the text is not part of it
        if phone is not None:
            found.append(phone)
    return found


def phone_numbers(facts: PageFacts, default_country: Optional[str]) -> list[str]:
    """Phones from tel: links (a local Indian one is read as +91 on an Indian site), JSON-LD, then clear international ones in text."""
    numbers: list[str] = []
    for raw in [*facts.tels, *facts.json_phones]:
        phone = normalize_phone(raw, default_country)
        if phone is not None and phone not in numbers:
            numbers.append(phone)
    for phone in phones_in_text(facts.text):
        if phone not in numbers:
            numbers.append(phone)
    return numbers


# ---------------------------------------------------------------- country, name, kind of page


def country_of_phone(phone: str) -> Optional[str]:
    digits = phone.lstrip("+")
    for length in (3, 2, 1):
        country = CALLING_CODES.get(digits[:length])
        if country:
            return country
    return None


def _word_set(text: str) -> str:
    cleaned = "".join(ch.lower() if ch.isalnum() else " " for ch in text)
    return f" {' '.join(cleaned.split())} "


def country_of_text(text: str) -> Optional[str]:
    """The one country an address names; two different ones say nothing."""
    padded = _word_set(text)
    from services.countries import _ISO_BY_NAME  # the names Apollo uses, plus the common alternatives

    hits = {iso for name, iso in _ISO_BY_NAME.items() if f" {' '.join(name.split())} " in padded}
    return next(iter(hits)) if len(hits) == 1 else None


def country_of_domain(domain: str) -> Optional[str]:
    ending = domain.rsplit(".", 1)[-1].upper()
    if len(ending) != 2:
        return None
    iso = "GB" if ending == "UK" else ending
    return iso if iso in COUNTRY_NAMES and iso not in GENERIC_COUNTRY_ENDINGS else None


def guess_country(facts: list[PageFacts], phones: list[str], domain: str) -> Optional[str]:
    """
    The one country the phone codes, the address (or JSON-LD) and the domain's ending all agree on. Where
    they name different countries, or none names one, the answer is None (unknown): the country decides
    who may be contacted, so a guess that could allow an email must not be made on one signal alone.
    """
    named: set[str] = set()
    for phone in phones:
        country = country_of_phone(phone)
        if country:
            named.add(country)
    for page in facts:
        for text in (*page.json_countries, page.address_text):
            code = text.strip().upper()
            country = code if len(code) == 2 and code in COUNTRY_NAMES else None  # schema.org allows an ISO code
            country = country or (iso_from_name(text.strip()) if text and len(text) < 60 else None)
            country = country or (country_of_text(text) if text else None)
            if country:
                named.add(country)
    ending = country_of_domain(domain)
    if ending:
        named.add(ending)
    return next(iter(named)) if len(named) == 1 else None


def business_name(pages: list[PageFacts], domain: str) -> str:
    for page in pages:
        for name in page.site_names:
            if name:
                return name[:255]
    generic = ("home", "welcome", "homepage", "index")
    for page in pages:
        for piece in _split_title(page.title):
            if piece.strip() and piece.strip().lower() not in generic:
                return piece.strip()[:255]
    for page in pages:
        if page.headings:
            return page.headings[0][:255]
    label = domain.split(".", 1)[0]
    return label.replace("-", " ").title()[:255]


def _split_title(title: str) -> list[str]:
    parts = [title]
    for separator in ("|", " - ", " – ", " — ", "•", "::", " : "):
        parts = [piece for part in parts for piece in part.split(separator)]
    return [part for part in parts if part.strip()]


def not_a_business_reason(page: PageFacts) -> Optional[str]:
    """parked | for_sale | coming_soon | default_page, from the title and the start of the text; thin pages too."""
    head = f"{page.title} {page.text[:4000]}".lower()
    for reason, phrases in NOT_A_BUSINESS:
        if any(phrase in head for phrase in phrases):
            return reason
    weak_where = head if len(page.text) < LITTLE_TEXT_CHARS else page.title.lower()
    for reason, phrases in WEAK_NOT_A_BUSINESS:
        if any(phrase in weak_where for phrase in phrases):
            return reason
    if len(page.text) < MIN_BUSINESS_TEXT_CHARS and not (page.mailtos or page.tels):
        return "too_little_content"
    return None


def contact_links(page: PageFacts, host: str, limit: int = 3) -> list[str]:
    """Up to `limit` same-site paths worth reading: contact pages first, then about pages."""
    scored: dict[str, int] = {}
    for href, text in page.links:
        try:
            parts = urlsplit(href)
        except ValueError:  # one malformed link (`http://[x`) is skipped, not the page
            continue
        if parts.scheme not in ("", "http", "https") or (parts.netloc and not same_site(parts.netloc, host)):
            continue
        path = parts.path or "/"
        if path == "/" or not path.startswith("/"):
            if not parts.netloc and not path.startswith("/") and path:
                path = "/" + path  # a relative link from the home page
            else:
                continue
        haystack = f"{path} {text}".lower()
        score = 2 if any(word in haystack for word in CONTACT_WORDS) else 1 if any(word in haystack for word in ABOUT_WORDS) else 0
        if score and len(path) <= 120:
            scored[path] = max(score, scored.get(path, 0))
    return [path for path, _ in sorted(scored.items(), key=lambda item: (-item[1], len(item[0])))[:limit]]


def same_site(first: str, second: str) -> bool:
    def bare(host: str) -> str:
        return host.lower().split(":", 1)[0].removeprefix("www.")

    return bare(first) == bare(second)
