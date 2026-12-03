"""Exercise enrichment against real domains, including SSRF attempts.
Makes no LLM calls, so it doesnt cost no Gemini quota.

    python -m scripts.try_enrich
"""

import asyncio

import httpx

from app.schemas import ExtractedLead
from app.services.enrich import SiteError, _assert_public, enrich

# The guard applied directly, as it is to every redirect target.
GUARD_CASES = [
    "https://127.0.0.1/",
    "https://169.254.169.254/latest/meta-data/",
    "https://10.0.0.5/",
    "https://[::1]/",
    "http://example.com:8080/",
    "file:///etc/passwd",
    "https://example.com/",  # control case: must be allowed
]

# (what the case tests, email, company_domain)
CASES = [
    ("redirect followed (google.com -> www)", "hello@google.com", "google.com"),
    ("free email, no company domain", "doc.rahul99@gmail.com", None),
    ("documentation domain", "jane@example.com", "example.com"),
    ("domain that does not exist", "x@this-domain-does-not-exist-7f3k2q.com", None),
    ("SSRF: public name that resolves to 127.0.0.1", None, "localtest.me"),
    ("SSRF: name that resolves to the cloud metadata IP", None, "169.254.169.254.nip.io"),
    ("SSRF: raw metadata IP given as the domain", None, "169.254.169.254"),
    ("no email and no domain", None, None),
]


async def guard_checks() -> None:
    print("SSRF guard, as applied to every redirect target:")
    for url in GUARD_CASES:
        try:
            await _assert_public(url)
            print(f"    allowed  {url}")
        except SiteError as exc:
            print(f"    BLOCKED  {url}  ({exc})")
    print()


async def main() -> None:
    await guard_checks()
    async with httpx.AsyncClient(follow_redirects=False) as client:
        for label, email, domain in CASES:
            lead = ExtractedLead(
                contact_name=None, email=email, company_name=None, company_domain=domain,
                intent="SALES", urgency="LOW", budget=None, summary="",
                confidence_score=0.9, missing_fields=[],
            )
            result = await enrich(lead, client)
            print(label)
            print(f"    domain_valid={result.domain_valid} free={result.is_free_email} "
                  f"live={result.website_live} status={result.website_status_code} "
                  f"title={result.website_title!r}")
            for error in result.enrichment_errors:
                print(f"    - {error}")
            print()


if __name__ == "__main__":
    asyncio.run(main())