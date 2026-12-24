"""The website reader treats every site as hostile: addresses, redirects, DNS rebinding, size, time, robots.txt."""

import asyncio
import gzip
import logging
import ssl
import time

import httpx
import pytest

from services import website_reader
from services.website_reader import WebsiteReader, is_public_address

pytestmark = pytest.mark.asyncio

PUBLIC = "93.184.216.34"
UA = "TestReader/1.0"


def page(body: str, title: str = "Acme Plumbing Pune") -> str:
    filler = "We repair pipes, fit bathrooms and service boilers for homes and shops across the city. " * 3
    return f"<html><head><title>{title}</title></head><body><p>{filler}</p>{body}</body></html>"


def html(body: str, **kw) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/html; charset=utf-8"}, content=page(body, **kw).encode())


class _Unread(httpx.AsyncBaseTransport):
    """Hands the response back as the wire would: unread, still packed, so the reader's own limits are tested."""

    def __init__(self, handler) -> None:
        self._handler = handler

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = self._handler(request)
        if response.is_stream_consumed:  # built from bytes: plain content, no encoding
            return httpx.Response(response.status_code, headers=response.headers, stream=httpx.ByteStream(response.content))
        return response


def packed(data: bytes, encoding: str) -> httpx.Response:
    return httpx.Response(200, headers={"content-type": "text/html", "content-encoding": encoding}, stream=httpx.ByteStream(data))


class Net:
    """A fake internet: what each host answers, which addresses each name resolves to, and every request seen."""

    def __init__(self) -> None:
        self.sites: dict[str, dict[str, object]] = {}  # host -> path -> Response | callable(request)
        self.dns: dict[str, list[list[str]]] = {}  # host -> answers, one per lookup (the last repeats)
        self.lookups: list[str] = []
        self.requests: list[httpx.Request] = []

    async def resolve(self, host: str, port: int) -> list[str]:
        self.lookups.append(host)
        if host not in self.dns and host not in self.sites:
            return []  # a name nobody serves does not resolve
        answers = self.dns.get(host, [[PUBLIC]])
        return answers[min(self.lookups.count(host) - 1, len(answers) - 1)]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.headers["host"].split(":")[0]
        answer = self.sites.get(host, {}).get(request.url.path)
        if answer is None:
            return httpx.Response(404, text="not found") if request.url.path != "/robots.txt" else httpx.Response(404)
        return answer(request) if callable(answer) else answer

    def reader(self, **kw) -> WebsiteReader:
        return WebsiteReader(user_agent=UA, resolver=self.resolve, transport=_Unread(self.handler), **kw)

    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


@pytest.fixture
def net() -> Net:
    return Net()


# ---------------------------------------------------------------- which addresses are public


@pytest.mark.parametrize("address", [
    "10.0.0.1", "127.0.0.1", "127.1.2.3", "169.254.169.254", "100.64.0.1", "100.127.255.255", "192.168.1.1", "172.16.0.1",
    "172.31.255.255", "0.0.0.0", "224.0.0.1", "239.255.255.255", "240.0.0.1", "255.255.255.255", "192.0.2.1", "198.51.100.7",
    "203.0.113.9", "198.18.0.1", "::1", "::", "fe80::1", "fc00::1", "fd12:3456::1", "ff02::1", "::ffff:8.8.8.8",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "64:ff9b::808:808", "64:ff9b::7f00:1", "64:ff9b:1::1", "2002:808:808::1",
    "2002:7f00:1::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2", "2001:db8::1", "fe80::1%eth0", "not an address", "",
])
async def test_non_public_addresses_are_refused(address):
    assert not is_public_address(address)


@pytest.mark.parametrize("address", ["8.8.8.8", "93.184.216.34", "1.1.1.1", "2606:4700:4700::1111", "2a00:1450:4009:81f::200e"])
async def test_public_addresses_are_accepted(address):
    assert is_public_address(address)


# ---------------------------------------------------------------- a normal site


async def test_it_reads_a_business_site_and_connects_to_the_address_it_checked(net):
    net.sites["acme.in"] = {
        "/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /admin\n"),
        "/": html('<a href="/contact-us">Contact</a><a href="/about">About us</a><a href="https://other.example/contact">x</a><a href="/blog/post-1">Blog</a>'),
        "/contact-us": html('<address>12 MG Road, Pune, India</address><a href="mailto:Info@Acme.in?subject=hi">mail</a><a href="tel:+91 98765 43210">call</a>'),
        "/about": html("<p>Founded in 2026. Write to sales@acme.in</p>"),
    }
    reading = await net.reader().read("https://www.Acme.in/some/path")

    assert reading.ok, reading.failure
    assert reading.emails == ["info@acme.in", "sales@acme.in"]
    assert reading.phones == ["+919876543210"] and reading.country == "IN"
    assert reading.business_name == "Acme Plumbing Pune" and reading.pages_read == 3
    # robots.txt first, then the pages; the connection went to the checked IP with the site's name in Host and the TLS name.
    assert net.paths()[0] == "/robots.txt" and net.paths()[1:] == ["/", "/contact-us", "/about"]
    first = net.requests[1]
    assert first.url.host == PUBLIC and first.headers["host"] == "acme.in" and first.extensions["sni_hostname"] == "acme.in"
    assert first.headers["user-agent"] == UA and first.headers["accept-encoding"] == "gzip"
    assert "cookie" not in first.headers and "authorization" not in first.headers


async def test_at_most_three_extra_pages_of_the_same_site_are_read(net):
    links = "".join(f'<a href="/contact-{n}">Contact {n}</a>' for n in range(6)) + '<a href="/about">About</a>'
    net.sites["acme.in"] = {"/": html(links)} | {f"/contact-{n}": html("<p>x</p>") for n in range(6)} | {"/about": html("<p>y</p>")}
    reading = await net.reader().read("acme.in")
    assert reading.pages_read == 4 and len([p for p in net.paths() if p != "/robots.txt"]) == 4


async def test_no_cookie_survives_a_request_and_nothing_is_read_from_the_environment(net, monkeypatch):
    seen = {}
    real = httpx.AsyncClient

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(website_reader.httpx, "AsyncClient", spy)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    net.sites["acme.in"] = {"/": lambda r: httpx.Response(200, headers={"content-type": "text/html", "set-cookie": "session=abc"}, content=page('<a href="/contact">Contact</a>').encode()), "/contact": html("<p>hi</p>")}
    await net.reader().read("acme.in")
    contact = next(r for r in net.requests if r.url.path == "/contact")
    assert "cookie" not in contact.headers
    assert seen["trust_env"] is False and seen["follow_redirects"] is False


async def test_the_certificate_is_checked_against_the_site_not_the_address():
    context = WebsiteReader(user_agent=UA)._ssl
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED


# ---------------------------------------------------------------- addresses and DNS


@pytest.mark.parametrize("answer", [["127.0.0.1"], ["10.1.2.3"], ["169.254.169.254"], ["::1"], ["::ffff:7f00:1"], [PUBLIC, "192.168.0.5"]])
async def test_a_name_that_resolves_to_a_private_address_is_never_connected_to(net, answer):
    net.sites["evil.in"] = {"/": html("x")}
    net.dns["evil.in"] = [answer]
    reading = await net.reader().read("evil.in")
    assert (reading.ok, reading.failure, reading.transient) == (False, "blocked_address", False)
    assert net.requests == []


async def test_an_address_literal_domain_and_odd_forms_are_refused_before_any_request(net):
    for domain in ("127.0.0.1", "0x7f.1", "2130706433", "localhost", "a_b.in", "", "-x.in"):
        reading = await net.reader().read(domain)
        assert not reading.ok and reading.failure in ("bad_address", "blocked_address"), domain
    assert net.requests == []


async def test_a_redirect_to_127_0_0_1_is_refused_and_nothing_connects_there(net):
    net.sites["acme.in"] = {"/": httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})}
    reading = await net.reader().read("acme.in")
    assert (reading.failure, reading.transient) == ("redirected_elsewhere", False)
    assert all(r.url.host == PUBLIC for r in net.requests)


async def test_a_redirect_on_the_same_site_to_a_name_that_now_resolves_privately_is_refused(net):
    net.sites["acme.in"] = {"/": httpx.Response(301, headers={"location": "https://www.acme.in/home"})}
    net.dns["www.acme.in"] = [["10.0.0.9"]]
    reading = await net.reader().read("acme.in")
    assert reading.failure == "blocked_address"
    assert all(r.url.host == PUBLIC for r in net.requests)


async def test_dns_rebinding_cannot_bypass_the_check(net):
    """The name answers a public address to the check and a private one to any second lookup."""
    net.sites["rebind.in"] = {"/": html("<p>hello</p>"), "/robots.txt": httpx.Response(404)}
    net.dns["rebind.in"] = [[PUBLIC], ["127.0.0.1"]]
    reading = await net.reader().read("rebind.in")
    # Every lookup is checked on its own, and each request went to the address its own lookup gave.
    assert net.requests and all(r.url.host == PUBLIC for r in net.requests if r.url.path == "/robots.txt")
    assert net.lookups[0] == "rebind.in"
    assert all(r.url.host in (PUBLIC,) for r in net.requests)
    assert not any(r.url.host == "127.0.0.1" for r in net.requests)
    assert reading.failure in (None, "blocked_address")


async def test_one_lookup_serves_both_the_check_and_the_connection(net):
    net.sites["once.in"] = {"/": html("<p>hello</p>")}
    reader = net.reader()
    await reader._request(reader._parse_url("https://once.in/"), PUBLIC, 10_000)
    assert net.lookups == []  # the request itself resolves nothing: it is given the checked address


async def test_only_ports_80_and_443_without_a_user_name(net):
    for url in ("http://acme.in:8080/", "https://acme.in:22/", "https://user:pw@acme.in/"):
        net.sites["acme.in"] = {"/": httpx.Response(302, headers={"location": url})}
        reading = await net.reader().read("acme.in")
        assert not reading.ok and reading.failure in ("blocked_port", "bad_address", "redirected_elsewhere")
    net.sites["acme.in"] = {"/": httpx.Response(302, headers={"location": "https://acme.in:443/home"}), "/home": html("<p>fine</p>")}
    assert (await net.reader().read("acme.in")).ok


async def test_at_most_three_redirects_and_only_within_the_site(net):
    net.sites["acme.in"] = {"/": httpx.Response(302, headers={"location": "/a"}), "/a": httpx.Response(302, headers={"location": "/b"}), "/b": httpx.Response(302, headers={"location": "/c"}), "/c": httpx.Response(302, headers={"location": "/d"}), "/d": html("<p>x</p>")}
    assert (await net.reader().read("acme.in")).failure == "too_many_redirects"
    net.sites["acme.in"] = {"/": httpx.Response(302, headers={"location": "/a"}), "/a": httpx.Response(302, headers={"location": "/b"}), "/b": httpx.Response(302, headers={"location": "/c"}), "/c": html("<p>x</p>")}
    assert (await net.reader().read("acme.in")).ok
    net.sites["acme.in"] = {"/": httpx.Response(302, headers={"location": "https://parked-ads.example/landing"})}
    net.sites["parked-ads.example"] = {"/landing": html("<p>x</p>")}
    reading = await net.reader().read("acme.in")
    assert reading.failure == "redirected_elsewhere" and not any(r.headers["host"] == "parked-ads.example" for r in net.requests)


async def test_the_bare_domain_then_www_then_plain_http_are_tried_when_a_site_cannot_be_reached(net):
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    net.sites["acme.in"] = {"/robots.txt": refuse, "/": refuse}
    net.sites["www.acme.in"] = {"/robots.txt": httpx.Response(404), "/": html("<p>hello world</p>")}
    reading = await net.reader().read("acme.in")
    assert reading.ok and {r.headers["host"] for r in net.requests} == {"acme.in", "www.acme.in"}


async def test_a_site_that_cannot_be_reached_is_a_transient_failure(net):
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    net.sites["acme.in"] = {"/robots.txt": refuse}
    net.sites["www.acme.in"] = {"/robots.txt": refuse}
    reading = await net.reader().read("acme.in")
    assert (reading.failure, reading.transient) == ("unreachable", True)
    net.dns["gone.in"] = [[]]
    gone = await net.reader().read("gone.in")
    assert (gone.failure, gone.transient) == ("dns_failed", True)


# ---------------------------------------------------------------- size, time and kind


async def test_a_gzip_bomb_stops_at_the_cap_on_the_unpacked_size(net):
    bomb = gzip.compress(b"<html>" + b"A" * 200_000_000, 9)  # 200 MB unpacked, about 200 KB packed
    assert len(bomb) < 400_000
    net.sites["acme.in"] = {"/": packed(bomb, "gzip")}
    started = time.monotonic()
    reading = await net.reader(max_bytes=1_000_000).read("acme.in")
    assert (reading.failure, reading.transient) == ("too_large", False)
    assert time.monotonic() - started < 5


async def test_a_plain_body_over_the_cap_and_an_unknown_encoding_are_refused(net):
    net.sites["acme.in"] = {"/": httpx.Response(200, headers={"content-type": "text/html"}, content=b"x" * 2000)}
    assert (await net.reader(max_bytes=1000).read("acme.in")).failure == "too_large"
    net.sites["acme.in"] = {"/": packed(b"zzz", "br")}
    assert (await net.reader().read("acme.in")).failure == "unsupported_encoding"
    net.sites["acme.in"] = {"/": packed(b"not gzip at all", "gzip")}
    assert (await net.reader().read("acme.in")).failure == "bad_encoding"


async def test_gzip_pages_are_read(net):
    net.sites["acme.in"] = {"/": packed(gzip.compress(page('<a href="mailto:info@acme.in">m</a>').encode()), "gzip")}
    assert (await net.reader().read("acme.in")).emails == ["info@acme.in"]


async def test_a_slow_body_runs_into_the_overall_time_limit(net):
    class Slow(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"<html><body>"
            await asyncio.sleep(30)
            yield b"</body></html>"

    net.sites["acme.in"] = {"/": httpx.Response(200, headers={"content-type": "text/html"}, stream=Slow())}
    started = time.monotonic()
    reading = await net.reader(total_seconds=0.4).read("acme.in")
    assert (reading.failure, reading.transient) == ("timeout", True)
    assert time.monotonic() - started < 3


@pytest.mark.parametrize("content_type", ["application/pdf", "application/json", "image/png", "text/plain", ""])
async def test_only_html_is_read(net, content_type):
    headers = {"content-type": content_type} if content_type else {}
    net.sites["acme.in"] = {"/": httpx.Response(200, headers=headers, content=b"<html><body>hello</body></html>")}
    assert (await net.reader().read("acme.in")).failure == "not_html"


async def test_error_statuses(net):
    net.sites["acme.in"] = {"/": httpx.Response(404)}
    assert (await net.reader().read("acme.in")).failure == "http_error"
    net.sites["acme.in"] = {"/": httpx.Response(503)}
    reading = await net.reader().read("acme.in")
    assert (reading.failure, reading.transient) == ("server_error", True)


# ---------------------------------------------------------------- robots.txt


async def test_a_site_that_refuses_us_in_robots_txt_is_not_read(net):
    net.sites["acme.in"] = {"/robots.txt": httpx.Response(200, text=f"User-agent: TestReader\nDisallow: /\n"), "/": html("<p>x</p>")}
    reading = await net.reader().read("acme.in")
    assert (reading.failure, reading.transient) == ("robots_disallowed", False)
    assert net.paths() == ["/robots.txt"]


async def test_robots_rules_for_other_agents_do_not_apply_and_a_whole_site_ban_does(net):
    net.sites["acme.in"] = {"/robots.txt": httpx.Response(200, text="User-agent: Googlebot\nDisallow: /\n"), "/": html("<p>hi</p>")}
    assert (await net.reader().read("acme.in")).ok
    net.sites["acme.in"] = {"/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /\n"), "/": html("<p>hi</p>")}
    assert (await net.reader().read("acme.in")).failure == "robots_disallowed"


async def test_robots_status_codes(net):
    net.sites["acme.in"] = {"/robots.txt": httpx.Response(403), "/": html("<p>hi</p>")}
    assert (await net.reader().read("acme.in")).failure == "robots_disallowed"
    net.sites["acme.in"] = {"/robots.txt": httpx.Response(410), "/": html("<p>hi</p>")}
    assert (await net.reader().read("acme.in")).ok
    net.sites["acme.in"] = {"/robots.txt": httpx.Response(500), "/": html("<p>hi</p>")}
    reading = await net.reader().read("acme.in")
    assert (reading.failure, reading.transient) == ("robots_unreachable", True)


async def test_a_page_robots_forbids_is_skipped_but_the_home_page_is_still_read(net):
    net.sites["acme.in"] = {
        "/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /contact\n"),
        "/": html('<a href="/contact">Contact</a><a href="/about">About</a>'),
        "/contact": html('<a href="mailto:secret@acme.in">m</a>'), "/about": html("<p>about</p>"),
    }
    reading = await net.reader().read("acme.in")
    assert reading.ok and reading.emails == [] and "/contact" not in net.paths() and "/about" in net.paths()


async def test_a_huge_robots_file_is_cut_not_read_whole(net):
    net.sites["acme.in"] = {"/robots.txt": httpx.Response(200, content=b"User-agent: *\n" + b"Disallow: /x\n" * 200_000), "/": html("<p>hi</p>")}
    assert (await net.reader().read("acme.in")).failure == "too_large"


# ---------------------------------------------------------------- what is read from a page


async def test_emails_prefer_the_sites_own_role_mailboxes_and_ignore_samples_and_images(net):
    body = (
        "<p>Mail you@example.com, name@domain.com, logo@2x.png, noreply@acme.in, asha@gmail.com, owner@acme.in, "
        "info@acme.in, test@test.com, user@sentry.io, hello@partner.biz</p>"
        '<a href="mailto:SALES@ACME.IN">s</a>'
    )
    net.sites["acme.in"] = {"/": html(body)}
    reading = await net.reader().read("acme.in")
    assert reading.emails == ["sales@acme.in", "info@acme.in", "owner@acme.in", "hello@partner.biz", "asha@gmail.com"]


async def test_phones_come_from_tel_links_and_clear_international_numbers_only(net):
    body = '<a href="tel:+44 20 7946 0958">c</a><p>US +1 (415) 555-0132. Order 20261223 and ref 98765 43210 are not phones. Call 09876543211</p>'
    net.sites["acme.co.uk"] = {"/": html(body)}
    reading = await net.reader().read("acme.co.uk")
    assert reading.phones == ["+442079460958", "+14155550132"]
    assert reading.country == "GB"  # the phone code, before anything else
    net.sites["acme.in"] = {"/": html('<a href="tel:098765 43211">c</a>')}
    assert (await net.reader().read("acme.in")).phones == ["+919876543211"]  # a local number is read only on an Indian site
    net.sites["acme.com"] = {"/": html('<a href="tel:098765 43211">c</a>')}
    assert (await net.reader().read("acme.com")).phones == []


async def test_the_country_comes_from_the_phone_then_the_address_then_the_domain_ending(net):
    net.sites["a.com"] = {"/": html('<a href="tel:+971 4 123 4567">c</a><address>1 Some Road, Pune, India</address>')}
    net.sites["a2.com"] = {"/": html('<a href="tel:+971 4 123 4567">c</a><address>1 Some Road, Dubai, United Arab Emirates</address>')}
    assert (await net.reader().read("a2.com")).country == "AE"
    net.sites["a3.de"] = {"/": html('<a href="tel:+44 20 7946 0958">c</a><address>Berlin, Germany</address>')}
    assert (await net.reader().read("a3.de")).country is None
    assert (await net.reader().read("a.com")).country is None  # the phone says AE, the address India: unknown
    net.sites["b.com"] = {"/": html("<address>1 Some Road, Leeds, United Kingdom</address>")}
    assert (await net.reader().read("b.com")).country == "GB"
    net.sites["c.com"] = {"/": html('<script type="application/ld+json">{"@type":"Organization","name":"C Ltd","address":{"addressCountry":"DE"}}</script>')}
    assert (await net.reader().read("c.com")).country == "DE"
    net.sites["d.co.uk"] = {"/": html("<p>hello</p>")}
    assert (await net.reader().read("d.co.uk")).country == "GB"
    net.sites["e.in"] = {"/": html("<p>hello</p>")}
    assert (await net.reader().read("e.in")).country == "IN"
    net.sites["f.com"] = {"/": html("<p>hello</p>")}
    assert (await net.reader().read("f.com")).country is None
    net.sites["g.co"] = {"/": html("<p>hello</p>")}
    assert (await net.reader().read("g.co")).country is None  # .co is used by companies everywhere, not Colombia's


@pytest.mark.parametrize("text, reason", [
    ("This domain is for sale. Make an offer.", "for_sale"),
    ("Buy this domain today", "for_sale"),
    ("This domain is parked free, courtesy of the registrar", "parked"),
    ("Coming soon - our new website is on its way", "coming_soon"),
    ("Website under construction", "coming_soon"),
    ("Welcome to nginx! If you see this page, the nginx web server is successfully installed", "default_page"),
    ("Apache2 Ubuntu Default Page: It works", "default_page"),
    ("Account suspended", "default_page"),
])
async def test_parked_for_sale_coming_soon_and_default_pages_are_dropped(net, text, reason):
    net.sites["acme.in"] = {"/": html(f"<h1>{text}</h1>", title="Home")}
    assert (await net.reader().read("acme.in")).failure == reason


async def test_a_nearly_empty_page_is_dropped_unless_it_has_a_contact(net):
    net.sites["acme.in"] = {"/": httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html><body><p>Hi</p></body></html>")}
    assert (await net.reader().read("acme.in")).failure == "too_little_content"
    net.sites["acme.in"] = {"/": httpx.Response(200, headers={"content-type": "text/html"}, content=b'<html><body><a href="tel:+919876543210">c</a></body></html>')}
    assert (await net.reader().read("acme.in")).ok


async def test_the_business_name_is_the_site_name_then_the_title_then_the_domain(net):
    net.sites["a.in"] = {"/": html('<meta property="og:site_name" content="Acme Traders">', title="Home | Whatever")}
    assert (await net.reader().read("a.in")).business_name == "Acme Traders"
    net.sites["b.in"] = {"/": html("<p>x</p>", title="Home | Bright Dental Clinic | Pune")}
    assert (await net.reader().read("b.in")).business_name == "Bright Dental Clinic"
    net.sites["c-d.in"] = {"/": html("<p>x</p>", title="")}
    assert (await net.reader().read("c-d.in")).business_name == "C D"


async def test_hostile_pages_are_parsed_quickly(net):
    nasty = "<" * 300_000 + "<a href='" * 20_000 + "@" * 100_000 + "+" * 50_000 + "<!--" * 20_000 + "x@" + "a" * 500_000
    net.sites["acme.in"] = {"/": httpx.Response(200, headers={"content-type": "text/html"}, content=("<html><body>" + page("") + nasty).encode())}
    started = time.monotonic()
    reading = await net.reader(max_bytes=2_000_000).read("acme.in")
    assert time.monotonic() - started < 10
    assert reading.failure in (None, "too_large", "too_little_content", "parked", "coming_soon", "default_page", "for_sale")


async def test_page_content_is_never_logged(net, caplog):
    secret = "UNIQUE-PAGE-MARKER-4821"
    net.sites["acme.in"] = {"/": html(f'<p>{secret}</p><a href="mailto:info@acme.in">m</a>')}
    with caplog.at_level(logging.DEBUG):
        await net.reader().read("acme.in")
    assert secret not in caplog.text and "info@acme.in" not in caplog.text


# ---------------------------------------------------------------- hostile input must come back as a failure or a reading, never raise


@pytest.mark.parametrize("content_type", ["text/html; charset=undefined", "text/html; charset=idna", "text/html; charset=punycode", "text/html; charset=rot13", "text/html; charset=utf-7"])
async def test_an_unknown_or_exotic_character_set_is_read_as_utf8(net, content_type):
    body = "a" * 150_000 + "-" + "b9" * 75_000 if "punycode" in content_type else None
    page_bytes = (body or page('<a href="mailto:info@acme.in">m</a>')).encode()
    net.sites["acme.in"] = {"/": httpx.Response(200, headers={"content-type": content_type}, content=page_bytes)}
    started = time.monotonic()
    reading = await net.reader(max_bytes=2_000_000).read("acme.in")
    assert time.monotonic() - started < 2  # punycode on this input takes seconds if it is used
    assert reading.failure is None or reading.failure == "too_little_content"
    if "punycode" not in content_type:
        assert reading.emails == ["info@acme.in"]


async def test_an_ordinary_web_character_set_is_used(net):
    text = page("<p>Caf\xe9 Zürich</p>", title="Café Bar")
    net.sites["acme.in"] = {"/": httpx.Response(200, headers={"content-type": "text/html; charset=iso-8859-1"}, content=text.encode("latin-1", errors="replace"))}
    assert (await net.reader().read("acme.in")).business_name == "Café Bar"


async def test_a_malformed_link_is_skipped_but_the_page_and_the_good_links_are_kept(net):
    net.sites["acme.in"] = {"/": html('<a href="http://[x">Contact</a><a href="/contact">Contact us</a>'), "/contact": html('<a href="mailto:info@acme.in">m</a>')}
    reading = await net.reader().read("acme.in")
    assert reading.ok and reading.emails == ["info@acme.in"]


async def test_a_malformed_redirect_target_is_a_failure_not_an_exception(net):
    net.sites["acme.in"] = {"/": httpx.Response(302, headers={"location": "//[x"})}
    reading = await net.reader().read("acme.in")
    assert (reading.ok, reading.failure) == (False, "redirected_elsewhere")


async def test_a_robots_rule_that_cannot_be_parsed_is_ignored_and_the_others_still_apply(net):
    net.sites["acme.in"] = {"/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: //[x\nDisallow: /contact\n"), "/": html('<a href="/contact">Contact</a>'), "/contact": html('<a href="mailto:a@acme.in">m</a>')}
    reading = await net.reader().read("acme.in")
    assert reading.ok and "/contact" not in net.paths()


async def test_anything_unexpected_while_reading_is_a_failure_that_is_not_retried_and_logs_no_content(net, monkeypatch, caplog):
    def explode(html_text):
        raise RuntimeError("SECRET-PAGE-TEXT " + html_text[:20])

    monkeypatch.setattr(website_reader.site_extract, "parse_page", explode)
    net.sites["acme.in"] = {"/": html("<p>x</p>")}
    with caplog.at_level(logging.DEBUG):
        reading = await net.reader().read("acme.in")
    assert (reading.ok, reading.failure, reading.transient) == (False, "unreadable", False)
    assert "SECRET-PAGE-TEXT" not in caplog.text and "RuntimeError" in caplog.text


@pytest.mark.parametrize("phrase", ["New store coming soon in Pune", "Stay tuned for our spring offers", "Roads under construction: we are builders", "Related searches: plumbers"])
async def test_weak_phrases_do_not_drop_a_page_with_real_content(net, phrase):
    net.sites["acme.in"] = {"/": html(f"<p>{phrase}</p>" + "<p>We design, build and renovate houses and offices for families and shops across Pune. </p>" * 12)}
    assert (await net.reader().read("acme.in")).ok


@pytest.mark.parametrize("title, body", [("Coming soon", "<p>hello</p>"), ("Home", "<h1>Under construction</h1>"), ("Home", "<h1>Related searches</h1>")])
async def test_weak_phrases_still_count_in_the_title_or_on_a_thin_page(net, title, body):
    net.sites["acme.in"] = {"/": httpx.Response(200, headers={"content-type": "text/html"}, content=f"<html><title>{title}</title><body>{body}</body></html>".encode())}
    assert not (await net.reader().read("acme.in")).ok
