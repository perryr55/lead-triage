"""Outbound webhook : delivery, the delivery log and manual retry.

Each attempt is sent inside the request with a short timeout and saved as
its own Delivery row before the response goes out, so the log is complete
the moment anyone looks. There is no login screen, so any visitor can change
the destination: it must be https (lead data includes names and emails) and
pass the same SSRF guard as enrichment, checked on save and before every send.
"""

#dependencies
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Delivery, Event, Lead, Setting
from app.services.enrich import SiteError, _assert_public

WEBHOOK_KEY = "webhook_url"
SENDABLE = {"AUTO_QUALIFIED", "APPROVED"}
TIMEOUT = httpx.Timeout(5.0)
MAX_URL_LENGTH = 2000
MAX_RESPONSE_BYTES = 2000


class WebhookURLError(ValueError):
    """A destination URL that can't be accepted; the message says why."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def validate_url(raw: str) -> str:
    url = raw.strip()
    if len(url) > MAX_URL_LENGTH:
        raise WebhookURLError(f"The URL is longer than {MAX_URL_LENGTH} characters.")
    if urlsplit(url).scheme != "https":
        raise WebhookURLError(
            "Only https URLs are accepted: lead data includes names and email "
            "addresses, so it is never sent unencrypted."
        )
    try:
        await _assert_public(url)
    except SiteError as exc:
        raise WebhookURLError(f"That URL can't be used: {exc}.") from exc
    return url


async def get_url(session: AsyncSession) -> str | None:
    setting = await session.get(Setting, WEBHOOK_KEY)
    return setting.value if setting else None


async def set_url(session: AsyncSession, url: str | None) -> None:
    setting = await session.get(Setting, WEBHOOK_KEY)
    if url is None:
        if setting is not None:
            await session.delete(setting)
    elif setting is None:
        session.add(Setting(key=WEBHOOK_KEY, value=url))
    else:
        setting.value = url
    await session.commit()


def _summary(lead: Lead, event: str) -> str:
    """A readable message for chat destinations, which can't take raw JSON."""
    headline = "New qualified lead" if event == "lead.auto_qualified" else "Lead approved by a reviewer"
    who = lead.contact_name or "Unknown contact"
    if lead.company_name:
        who += f" · {lead.company_name}"
    details = f"Intent {lead.intent}, urgency {lead.urgency}"
    if lead.budget:
        details += f", budget {lead.budget}"
    lines = [
        f"{headline} (sender identity not verified)",
        f"{who} · {lead.email or 'no email'}",
        details,
        lead.summary,
        f"Lead id: {lead.id}",
    ]
    return "\n".join(line for line in lines if line)


def _structured(lead: Lead, event: str) -> dict:
    # Imported here rather than at the top: pipeline imports this module to
    # send webhooks, so a top-level import would be circular.
    from app.services.pipeline import to_response

    body = to_response(lead, duplicate=False).model_dump()
    body.pop("duplicate")
    return {
        "event": event,
        "sent_at": _now().isoformat(),
        **body,
        # Enrichment proves a domain exists, not that the sender belongs to it.
        "sender_verified": False,
    }


def _payload_for(url: str, lead: Lead, event: str) -> dict:
    host = (urlsplit(url).hostname or "").lower()
    if host in {"discord.com", "discordapp.com"} or host.endswith(".discord.com"):
        # Discord accepts only a message, and rejects arbitrary JSON with a 400.
        return {"content": _summary(lead, event)[:2000]}
    if host == "hooks.slack.com":
        # The same for Slack incoming webhooks: they need a "text" field.
        return {"text": _summary(lead, event)}
    return _structured(lead, event)


async def deliver(
    session: AsyncSession, client: httpx.AsyncClient, lead: Lead, event: str
) -> Delivery | None:
    """Send one attempt and log it. Never raises; returns None if no destination is set."""
    url = await get_url(session)
    if url is None:
        session.add(Event(lead_id=lead.id, stage="webhook_skipped", created_at=_now(),
                          detail={"event": event, "reason": "no destination configured"}))
        await session.commit()
        return None

    previous = await session.scalar(
        select(func.count()).select_from(Delivery).where(Delivery.lead_id == lead.id)
    )
    attempt = (previous or 0) + 1
    started = time.monotonic()
    status_code: int | None = None
    response_body: str | None = None
    error: str | None = None
    try:
        # Checked again before every send: the DNS may have changed since the URL was saved.
        await _assert_public(url)
        async with client.stream(
            "POST", url, json=_payload_for(url, lead, event), timeout=TIMEOUT
        ) as response:
            status_code = response.status_code
            raw = b""
            async for chunk in response.aiter_bytes():
                raw += chunk
                if len(raw) >= MAX_RESPONSE_BYTES:
                    break  # a huge reply must not fill our memory or our rows
            response_body = raw[:MAX_RESPONSE_BYTES].decode("utf-8", errors="replace")
        if not 200 <= status_code < 300:
            # Redirects are not followed, so a 3xx counts as a failure too.
            error = f"destination answered HTTP {status_code}"
    except SiteError as exc:
        error = f"blocked: {exc}"
    except httpx.TimeoutException:
        error = "destination did not answer within 5 s"
    except httpx.HTTPError as exc:
        error = f"could not reach the destination ({type(exc).__name__})"

    delivery = Delivery(lead_id=lead.id, url=url, attempt=attempt, status_code=status_code,
                        response_body=response_body, error=error, created_at=_now())
    session.add(delivery)
    session.add(Event(
        lead_id=lead.id, stage="webhook", ok=error is None,
        duration_ms=int((time.monotonic() - started) * 1000), created_at=_now(),
        detail={"event": event, "attempt": attempt, "status_code": status_code, "error": error},
    ))
    await session.commit()
    return delivery


async def retry(session: AsyncSession, client: httpx.AsyncClient, lead_id: str) -> bool:
    """The manual Retry button: one more attempt, logged as a new row."""
    lead = await session.get(Lead, lead_id)
    if lead is None or lead.status not in SENDABLE:
        return False
    event = "lead.approved" if lead.status == "APPROVED" else "lead.auto_qualified"
    await deliver(session, client, lead, event)
    return True