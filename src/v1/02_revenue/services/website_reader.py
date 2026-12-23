"""
Reads a business website for its name, email, phone and country. Every site is treated as hostile.

What is enforced, and where:

- Only http and https, on port 80 or 443, with no user name in the address (`_parse_url`).
- The name is resolved here, every address it gives must be public (`is_public_address`: not private,
  loopback, link-local, carrier-grade NAT, multicast, reserved, and no IPv4-mapped, NAT64, 6to4 or
  Teredo form), and the connection goes to the address that was checked: the request is made to the
  IP itself with the site's name in `Host` and in the TLS server name, so the certificate is still
  checked against the site and a second lookup (DNS rebinding) never happens.
- Each redirect is validated again from the start (at most 3) and may only stay on the same site
  (the same host, with or without `www.`).
- No cookies (a client for each request, thrown away), no proxy or settings from the environment.
- One overall time limit for the whole site; the body is capped on its DECOMPRESSED size (gzip is
  unpacked here, in steps, so a compression bomb stops at the cap); only text/html is read.
- robots.txt of each origin is read first and obeyed; the agent name is honest and configurable.
- The home page plus at most 3 contact or about pages of the same site; the HTML is parsed in a thread
  with the standard library (services/site_extract.py). Page content is never logged.
"""

import asyncio
from dataclasses import dataclass, field
import ipaddress
import logging
import socket
import ssl
from typing import Awaitable, Callable, Optional
from urllib.parse import SplitResult, urljoin, urlparse, urlsplit
from urllib.robotparser import RobotFileParser
import zlib

import httpx

from services import site_extract
from services.prospect_rules import normalize_domain

logger = logging.getLogger("revenue.website_reader")

ALLOWED_PORTS = (80, 443)
ROBOTS_MAX_BYTES = 512 * 1024
ROBOTS_MAX_LINES = 10_000
# The only character sets a page is decoded with. Python knows many exotic codecs (punycode, idna, ...) that
# are slow on purpose-built input or are not text encodings at all; any other name is read as UTF-8.
WEB_CHARSETS = frozenset({
    "utf-8", "utf8", "us-ascii", "ascii", "utf-16", "utf-16le", "utf-16be", "shift_jis", "shift-jis", "sjis", "euc-jp",
    "euc-kr", "gb2312", "gbk", "gb18030", "big5", "koi8-r", "koi8-u", "latin1", "latin-1", "cp1252",
    *(f"iso-8859-{n}" for n in range(1, 17) if n != 12), *(f"windows-125{n}" for n in range(10)),
})
MAX_EXTRA_PAGES = 3

Resolver = Callable[[str, int], Awaitable[list[str]]]

_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))


def is_public_address(address: str) -> bool:
    """True only for an address on the public internet; every doubtful form is refused."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6:
        if ip.ipv4_mapped is not None or ip.sixtofour is not None or ip.teredo is not None:
            return False
        if any(ip in network for network in _NAT64):
            return False
        if ip.is_site_local:
            return False
    return not (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved
        or ip.is_unspecified or not ip.is_global
    )


async def system_resolver(host: str, port: int) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


class ReadFailure(Exception):
    """Why a site could not be read; `transient` means it may work on a later day."""

    def __init__(self, reason: str, transient: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.transient = transient


@dataclass
class SiteReading:
    domain: str
    ok: bool = False
    failure: Optional[str] = None
    transient: bool = False
    pages_read: int = 0
    business_name: Optional[str] = None
    emails: list[str] = field(default_factory=list)  # best first
    phones: list[str] = field(default_factory=list)  # E.164
    country: Optional[str] = None


@dataclass
class _Response:
    status: int
    headers: httpx.Headers
    body: bytes
    location: Optional[str]


@dataclass
class _Page:
    final_url: str
    html: str


class WebsiteReader:
    def __init__(
        self, *, user_agent: str, total_seconds: float = 20.0, max_bytes: int = 1_000_000, max_redirects: int = 3,
        resolver: Optional[Resolver] = None, transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self._user_agent = user_agent
        self._agent_token = user_agent.split("/", 1)[0].strip() or "*"
        self._total_seconds = total_seconds
        self._max_bytes = max_bytes
        self._max_redirects = max_redirects
        self._resolve = resolver or system_resolver
        self._transport = transport
        self._ssl = ssl.create_default_context()

    # ------------------------------------------------------------ public

    async def read(self, domain_or_url: str) -> SiteReading:
        """Reads the site; never raises for a site's own failure (it is in the reading)."""
        domain = normalize_domain(domain_or_url)
        reading = SiteReading(domain=domain or domain_or_url[:100])
        if domain is None or not plausible_host(domain):
            reading.failure = "bad_address"
            return reading
        try:
            async with asyncio.timeout(self._total_seconds):
                return await self._read(domain, reading)
        except TimeoutError:
            reading.failure, reading.transient = "timeout", True
        except ReadFailure as failure:
            reading.failure, reading.transient = failure.reason, failure.transient
        except Exception as exc:  # noqa: BLE001 - the last barrier: a hostile page must never end the caller's loop
            logger.warning("A website could not be read (%s)", type(exc).__name__)  # the type only, never the page
            reading.failure, reading.transient = "unreadable", False
        return reading

    # ------------------------------------------------------------ the site

    async def _read(self, domain: str, reading: SiteReading) -> SiteReading:
        robots: dict[str, Optional[RobotFileParser]] = {}
        home, home_url = await self._home(domain, robots)
        reading.pages_read = 1
        home_facts = await asyncio.to_thread(site_extract.parse_page, home.html)
        problem = site_extract.not_a_business_reason(home_facts)
        if problem:
            raise ReadFailure(problem)
        pages = [home_facts]
        host = urlsplit(home.final_url).hostname or domain
        for path in site_extract.contact_links(home_facts, host, MAX_EXTRA_PAGES):
            try:
                url = urljoin(home.final_url, path)
                page = await self._page(url, robots, origin_host=host)
            except ReadFailure:
                continue  # a page that cannot be read is skipped; the home page already was
            reading.pages_read += 1
            pages.append(await asyncio.to_thread(site_extract.parse_page, page.html))
        candidates: list[str] = []
        for facts in pages:
            candidates += [*facts.mailtos, *facts.json_emails, *site_extract.emails_in_text(facts.text)]
        reading.emails = site_extract.rank_emails(candidates, domain)
        local_default = "IN" if domain.endswith(".in") else None
        phones: list[str] = []
        for facts in pages:
            phones += [p for p in site_extract.phone_numbers(facts, local_default) if p not in phones]
        reading.phones = phones
        reading.country = site_extract.guess_country(pages, phones, domain)
        reading.business_name = site_extract.business_name(pages, domain)
        reading.ok = True
        return reading

    async def _home(self, domain: str, robots: dict) -> tuple[_Page, str]:
        """The home page: the bare domain over https, then with www, then plain http; the last failure is reported."""
        failure: Optional[ReadFailure] = None
        for url in (f"https://{domain}/", f"https://www.{domain}/", f"http://{domain}/"):
            try:
                return await self._page(url, robots, origin_host=domain), url
            except ReadFailure as exc:
                if not exc.transient:
                    raise
                failure = exc
        assert failure is not None
        raise failure

    async def _page(self, url: str, robots: dict, *, origin_host: str) -> _Page:
        await self._require_robots_allow(url, robots)
        response, final_url = await self._follow(url, max_bytes=self._max_bytes, origin_host=origin_host)
        if 500 <= response.status or response.status in (408, 425, 429):
            raise ReadFailure("server_error", transient=True)
        if not 200 <= response.status < 300:
            raise ReadFailure("http_error")
        content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type not in ("text/html", "application/xhtml+xml"):
            raise ReadFailure("not_html")
        return _Page(final_url, await asyncio.to_thread(_decode, response))

    # ------------------------------------------------------------ robots.txt

    async def _require_robots_allow(self, url: str, robots: dict) -> None:
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{(parts.hostname or '').lower()}"
        if origin not in robots:
            robots[origin] = await self._load_robots(origin)
        rules = robots[origin]
        if rules is not None and not rules.can_fetch(self._agent_token, url):
            raise ReadFailure("robots_disallowed")

    async def _load_robots(self, origin: str) -> Optional[RobotFileParser]:
        """None: no rules (the file is absent). A file that cannot be asked for is a transient failure."""
        host = urlsplit(origin).hostname or ""
        response, _ = await self._follow(f"{origin}/robots.txt", max_bytes=ROBOTS_MAX_BYTES, origin_host=host)
        rules = RobotFileParser()
        if response.status in (401, 403):
            rules.disallow_all = True
            return rules
        if response.status >= 500 or response.status == 429:
            raise ReadFailure("robots_unreachable", transient=True)
        if response.status >= 400:
            return None
        rules.parse(await asyncio.to_thread(_robots_lines, response))
        return rules

    # ------------------------------------------------------------ one address, with its redirects

    async def _follow(self, url: str, *, max_bytes: int, origin_host: str) -> tuple[_Response, str]:
        for hop in range(self._max_redirects + 1):
            parts = self._parse_url(url)
            if not site_extract.same_site(parts.hostname or "", origin_host):
                raise ReadFailure("redirected_elsewhere")
            address = await self._checked_address(parts)
            response = await self._request(parts, address, max_bytes)
            if response.status in (301, 302, 303, 307, 308) and response.location:
                if hop == self._max_redirects:
                    raise ReadFailure("too_many_redirects")
                try:
                    url = urljoin(url, response.location)
                except ValueError:  # a Location such as "//[x"
                    raise ReadFailure("redirected_elsewhere") from None
                continue
            return response, url
        raise ReadFailure("too_many_redirects")

    @staticmethod
    def _parse_url(url: str) -> SplitResult:
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            raise ReadFailure("bad_address") from None
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
            raise ReadFailure("bad_address")
        if port is not None and port not in ALLOWED_PORTS:
            raise ReadFailure("blocked_port")
        return parts

    async def _checked_address(self, parts: SplitResult) -> str:
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
        try:
            addresses = await self._resolve(host, port)
        except (socket.gaierror, UnicodeError):
            raise ReadFailure("dns_failed", transient=True) from None
        if not addresses:
            raise ReadFailure("dns_failed", transient=True)
        if not all(is_public_address(address) for address in addresses):
            raise ReadFailure("blocked_address")
        return addresses[0]

    async def _request(self, parts: SplitResult, address: str, max_bytes: int) -> _Response:
        """One GET to the checked address, the site's name kept in Host and in the TLS name."""
        host = parts.hostname or ""
        literal = f"[{address}]" if ":" in address else address
        target = f"{parts.scheme}://{literal}:{parts.port or (443 if parts.scheme == 'https' else 80)}"
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        headers = {
            "Host": host if parts.port is None else f"{host}:{parts.port}",
            "User-Agent": self._user_agent,
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
            "Accept-Encoding": "gzip",
        }
        transport = self._transport or httpx.AsyncHTTPTransport(verify=self._ssl, retries=0)
        timeout = httpx.Timeout(10.0, connect=8.0)
        extensions = {"sni_hostname": host} if parts.scheme == "https" else {}
        try:
            # A client for this request only, so no cookie outlives it; nothing is read from the environment.
            async with httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False, timeout=timeout) as client:
                async with client.stream("GET", f"{target}{path}", headers=headers, extensions=extensions) as response:
                    location = response.headers.get("location")
                    if 300 <= response.status_code < 400:
                        return _Response(response.status_code, response.headers, b"", location)
                    body = await _read_body(response, max_bytes)
                    return _Response(response.status_code, response.headers, body, location)
        except (httpx.InvalidURL, httpx.UnsupportedProtocol):
            raise ReadFailure("bad_address") from None
        except httpx.HTTPError:  # connecting, TLS, timeouts, a closed connection
            raise ReadFailure("unreachable", transient=True) from None


async def _read_body(response: httpx.Response, max_bytes: int) -> bytes:
    """The body, unpacked from gzip in steps, stopping with `too_large` when it passes `max_bytes` unpacked."""
    encoding = response.headers.get("content-encoding", "identity").strip().lower() or "identity"
    if encoding not in ("identity", "gzip", "x-gzip"):
        raise ReadFailure("unsupported_encoding")
    unpacker = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding != "identity" else None
    out = bytearray()
    raw_total = 0
    async for chunk in response.aiter_raw():
        raw_total += len(chunk)
        if raw_total > max_bytes:
            raise ReadFailure("too_large")
        pending = chunk
        if unpacker is None:
            out += pending
        else:
            while pending:
                try:
                    out += unpacker.decompress(pending, max_bytes - len(out) + 1)  # never 0, which would mean no limit
                except zlib.error:
                    raise ReadFailure("bad_encoding") from None
                if len(out) > max_bytes:
                    raise ReadFailure("too_large")
                pending = unpacker.unconsumed_tail
                if unpacker.eof:
                    break
        if len(out) > max_bytes:
            raise ReadFailure("too_large")
    return bytes(out)


def _decode(response: _Response) -> str:
    """The body as text, with the page's own character set when it is an ordinary web one, else UTF-8."""
    charset = "utf-8"
    for part in response.headers.get("content-type", "").split(";")[1:]:
        name, _, value = part.strip().partition("=")
        if name.lower() == "charset" and value:
            charset = value.strip("\"' ").lower()
    if charset not in WEB_CHARSETS:
        charset = "utf-8"
    try:
        return response.body.decode(charset, errors="replace")
    except (LookupError, UnicodeError):
        return response.body.decode("utf-8", errors="replace")


def _robots_lines(response: _Response) -> list[str]:
    """The lines robots.txt's parser can take: a rule whose path cannot be parsed (`Disallow: //[x`) is skipped."""
    lines = []
    for line in _decode(response).splitlines()[:ROBOTS_MAX_LINES]:
        _, _, value = line.partition(":")
        try:
            urlparse(value.strip())
        except ValueError:
            continue
        lines.append(line)
    return lines


def plausible_host(domain: str) -> bool:
    labels = domain.split(".")
    return (
        len(domain) <= 253 and len(labels) >= 2
        and all(label and len(label) <= 63 and label[0] != "-" and label[-1] != "-" and all((ch.isascii() and ch.isalnum()) or ch == "-" for ch in label) for label in labels)
        and not domain.replace(".", "").isdigit() and not labels[-1].isdigit()
    )
