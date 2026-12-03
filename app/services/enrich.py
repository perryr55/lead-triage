"""Live enrichment: DNS/MX and website checks 

Every check is real network traffic and Every failure becomes a
readable entry in enrichment_errors
"""

import asyncio
import html
import ipaddress
import re
import socket
from urllib.parse import urljoin, urlsplit

import dns.asyncresolver
import dns.exception
import dns.resolver
import httpx

from app.schemas import EnrichmentResult, ExtractedLead

# A short list on purpose: mainstream free providers only. A niche free
# provider passes as a business domain -- an accepted trade-off, since real
# clients use either a mainstream provider or their own domain.
FREE_EMAIL_PROVIDERS = frozenset({
    "gmail.com", "googlemail.com",
    "yahoo.com", "yahoo.co.in", "yahoo.co.uk", "ymail.com", "rocketmail.com",
    "outlook.com", "hotmail.com", "hotmail.co.uk", "live.com", "msn.com",
    "icloud.com", "me.com", "mac.com", "aol.com",
    "protonmail.com", "proton.me", "pm.me",
    "zoho.com", "zohomail.com", "zohomail.in",
    "yandex.com", "yandex.ru", "mail.ru",
    "gmx.com", "gmx.net", "gmx.de", "web.de", "mail.com",
    "tutanota.com", "tuta.io", "fastmail.com", "hey.com", "hushmail.com",
    "rediffmail.com", "qq.com", "163.com", "126.com", "naver.com",
    "mailinator.com",
})

DNS_TIMEOUT = 3.0         # seconds for the MX lookup and its A fallback
WEBSITE_BUDGET = 5.0      # the spec's strict timeout, covering every redirect hop
MAX_REDIRECTS = 3
MAX_BODY_BYTES = 64_000   # enough to find <title>; never download a whole page
ALLOWED_PORTS = {None, 80, 443}
USER_AGENT = "lead-triage-enrichment/1.0 (+https://lead-triage-16qp.onrender.com)"

# A plain DNS hostname. IP literals fail it on purpose (the last label must
# start with a letter), so "169.254.169.254" is never even attempted.
_HOSTNAME = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$"
)
_TITLE = re.compile(rb"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

_resolver = dns.asyncresolver.Resolver()
_resolver.lifetime = DNS_TIMEOUT


class SiteError(Exception):
    """A website check that could not, or must not, go ahead."""


def _valid_hostname(value: str | None) -> bool:
    return bool(value) and bool(_HOSTNAME.match(value))


def _email_domain(email: str | None) -> str | None:
    if not email or "@" not in email:
        return None
    return email.rsplit("@", 1)[1].strip().lower() or None


def _website_domain(company_domain: str | None, email_domain: str | None, is_free: bool) -> str | None:
    """The company's own domain if the lead gives one; otherwise the email's
    domain, unless that belongs to a free provider (gmail.com is not the lead's company)."""
    if company_domain and company_domain not in FREE_EMAIL_PROVIDERS:
        return company_domain
    if email_domain and not is_free:
        return email_domain
    return None


async def _accepts_mail(domain: str, errors: list[str]) -> bool:
    """True if the domain can receive email: it has MX records, or an A
    record, which mail servers fall back to when there is no MX (RFC 5321)."""
    try:
        answer = await _resolver.resolve(domain, "MX")
        if {str(record.exchange) for record in answer} == {"."}:
            # "Null MX" (RFC 7505): the domain declares it accepts no email.
            errors.append(f"dns: {domain} declares that it accepts no email")
            return False
        return True
    except dns.resolver.NXDOMAIN:
        errors.append(f"dns: {domain} does not exist")
        return False
    except dns.resolver.NoAnswer:
        try:
            await _resolver.resolve(domain, "A")
            return True
        except dns.exception.DNSException:
            errors.append(f"dns: {domain} has no MX or A record")
            return False
    except dns.exception.Timeout:
        errors.append(f"dns: lookup for {domain} timed out after {DNS_TIMEOUT:.0f} s")
        return False
    except dns.exception.DNSException as exc:
        errors.append(f"dns: lookup for {domain} failed ({type(exc).__name__})")
        return False


async def _assert_public(url: str) -> None:
    """The SSRF guard. Refuses unless the URL's host resolves only to public
    addresses. It uses the system resolver -- the same one the HTTP client
    connects with -- and runs on every redirect hop, not just the first."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise SiteError(f"blocked {url}: only http and https are allowed")
    try:
        port = parts.port
    except ValueError as exc:
        raise SiteError(f"blocked {url}: invalid port") from exc
    if port not in ALLOWED_PORTS:
        raise SiteError(f"blocked {url}: only ports 80 and 443 are allowed")
    host = parts.hostname
    if not host:
        raise SiteError(f"blocked {url}: no host")
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(host, port or 443, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise SiteError(f"{host} does not resolve") from exc
        addresses = [ipaddress.ip_address(info[4][0].split("%")[0]) for info in infos]
    for address in addresses:
        # is_global is False for private, loopback, link-local (including
        # 169.254.169.254, the cloud metadata address), reserved and
        # shared ranges, in both IPv4 and IPv6.
        if not address.is_global:
            raise SiteError(f"blocked {host}: it resolves to non-public address {address}")


async def _read_title(response: httpx.Response) -> str | None:
    body = b""
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) >= MAX_BODY_BYTES:
            break
    match = _TITLE.search(body)
    if not match:
        return None
    raw = match.group(1)
    try:
        text = raw.decode(response.encoding or "utf-8", errors="replace")
    except LookupError:  # the page declared a charset Python doesn't know
        text = raw.decode("utf-8", errors="replace")
    text = " ".join(html.unescape(text).split())
    return text[:500] or None


async def _check_website(
    domain: str, client: httpx.AsyncClient, errors: list[str]
) -> tuple[bool, int | None, str | None]:
    """Live means a 2xx answer, after following up to MAX_REDIRECTS redirects
    by hand so that every hop passes the SSRF guard first."""
    url = f"https://{domain}/"
    try:
        async with asyncio.timeout(WEBSITE_BUDGET):
            for _ in range(MAX_REDIRECTS + 1):
                await _assert_public(url)
                async with client.stream(
                    "GET", url, headers={"User-Agent": USER_AGENT}, timeout=WEBSITE_BUDGET
                ) as response:
                    if response.is_redirect:
                        url = urljoin(url, response.headers["location"])
                        continue
                    status = response.status_code
                    if 200 <= status < 300:
                        return True, status, await _read_title(response)
                    errors.append(f"website: {url} answered HTTP {status}")
                    return False, status, None
            errors.append(f"website: more than {MAX_REDIRECTS} redirects starting from {domain}")
    except TimeoutError:
        errors.append(f"website: the check for {domain} took longer than {WEBSITE_BUDGET:.0f} s (DNS lookup or HTTP request)")
    except SiteError as exc:
        errors.append(f"website: {exc}")
    except (httpx.HTTPError, httpx.InvalidURL) as exc:
        errors.append(f"website: {domain} unreachable ({type(exc).__name__})")
    return False, None, None


async def enrich(lead: ExtractedLead, client: httpx.AsyncClient) -> EnrichmentResult:
    """Run the DNS and website checks for one lead, at the same time. Never raises."""
    errors: list[str] = []
    email_domain = _email_domain(lead.email)
    is_free = email_domain in FREE_EMAIL_PROVIDERS if email_domain else False
    site = _website_domain(lead.company_domain, email_domain, is_free)

    async def check_email() -> bool:
        if email_domain is None:
            errors.append("email: none extracted, so there is no domain to verify")
            return False
        if not _valid_hostname(email_domain):
            errors.append(f"email: '{email_domain}' is not a valid domain")
            return False
        return await _accepts_mail(email_domain, errors)

    async def check_site() -> tuple[bool, int | None, str | None]:
        if site is None:
            errors.append("website: no company domain to check")
            return False, None, None
        if not _valid_hostname(site):
            errors.append(f"website: '{site}' is not a valid domain")
            return False, None, None
        return await _check_website(site, client, errors)

    try:
        domain_valid, (live, status, title) = await asyncio.gather(check_email(), check_site())
    except Exception as exc:  # last line of defence: enrichment must never break the pipeline
        errors.append(f"enrichment: unexpected {type(exc).__name__}")
        domain_valid, live, status, title = False, False, None, None

    return EnrichmentResult(
        domain_valid=domain_valid,
        is_free_email=is_free,
        website_live=live,
        website_status_code=status,
        website_title=title,
        enrichment_errors=errors,
    )