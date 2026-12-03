"""The lead pipeline: the one function every intake channel calls.

received -> dedupe -> extract -> enrich -> route -> store with trace.
The web form, the CSV upload and POST /api/ingest all go through
process_lead, so the three channels can't drift apart in behaviour.
"""

import hashlib
import time
from datetime import datetime, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Event, Lead
from app.schemas import EnrichmentResult, ExtractedLead, IngestResponse
from app.services.enrich import enrich
from app.services.extract import extract
from app.services.routing import route
from app.services import webhook


def dedupe_hash(raw_text: str, external_id: str | None = None) -> str:
    """A lead's identity for deduplication.

    The text is lowercased and its whitespace collapsed, so trivial
    formatting differences still match. Source is deliberately left out:
    the same lead arriving by form, CSV and API is one lead. A caller's
    external_id narrows identity (text AND id must match) but never
    replaces it, so two uploaders numbering their rows 1, 2, 3 can't collide.
    """
    normalised = " ".join(raw_text.lower().split())
    basis = f"{external_id}|{normalised}" if external_id else normalised
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _now() -> datetime:
    # Timestamps come from Python as each stage finishes. Postgres now()
    # returns the transaction's start time, so every event saved in one
    # commit would share a timestamp and the trace would lose its order.
    return datetime.now(timezone.utc)


async def _record_repeat(
    session: AsyncSession, lead_id: str, source: str, *, race: bool = False
) -> None:
    detail = {"source": source}
    if race:
        detail["note"] = "arrived simultaneously with an identical lead; caught by the unique index"
    session.add(Event(lead_id=lead_id, stage="duplicate", detail=detail, created_at=_now()))
    await session.commit()


async def process_lead(
    session: AsyncSession,
    client: httpx.AsyncClient,
    *,
    raw_text: str,
    source: str,
    external_id: str | None = None,
    batch_id: str | None = None,
    background: bool = False
) -> tuple[Lead, bool]:
    """Run one lead through the pipeline. Returns (lead, was_duplicate)."""
    received_at = _now()
    digest = dedupe_hash(raw_text, external_id)

    # Checked before the LLM call: a repeat costs one indexed lookup and no quota.
    existing = await session.scalar(select(Lead).where(Lead.dedupe_hash == digest))
    if existing is not None:
        await _record_repeat(session, existing.id, source)
        return existing, True

    extraction = await extract(raw_text, client, background=background)
    extracted_at = _now()

    started = time.monotonic()
    enrichment = await enrich(extraction.lead, client)
    enrich_ms = int((time.monotonic() - started) * 1000)
    enriched_at = _now()

    status, reason = route(extraction.lead, enrichment, extraction.ok)

    lead = Lead(
        source=source,
        raw_text=raw_text,
        external_id=external_id,
        dedupe_hash=digest,
        batch_id=batch_id,
        **extraction.lead.model_dump(),
        **enrichment.model_dump(),
        status=status,
        routing_reason=reason,
    )
    lead.events = [
        Event(stage="received", created_at=received_at,
              detail={"source": source, "chars": len(raw_text)}),
                Event(stage="extracted", ok=extraction.ok, duration_ms=extraction.duration_ms,
              created_at=extracted_at,
              detail={"attempts": extraction.attempts, "error": extraction.error,
                      "output": extraction.lead.model_dump(),
                      "agreement": extraction.agreement,
                      "runs": extraction.runs}),
        Event(stage="enriched", ok=not enrichment.enrichment_errors, duration_ms=enrich_ms,
              created_at=enriched_at, detail=enrichment.model_dump()),
        Event(stage="routed", created_at=_now(),
              detail={"status": status, "reason": reason}),
    ]
    session.add(lead)
    try:
        await session.commit()
    except IntegrityError:
        # The race the lookup above can't see: an identical lead was saved
        # between our check and our insert, and the unique index caught it.
        await session.rollback()
        existing = await session.scalar(select(Lead).where(Lead.dedupe_hash == digest))
        if existing is None:  # the integrity error was about something else
            raise
        await _record_repeat(session, existing.id, source, race=True)
        return existing, True
    if lead.status == "AUTO_QUALIFIED":
        await webhook.deliver(session, client, lead, "lead.auto_qualified")
    return lead, False


def to_response(lead: Lead, duplicate: bool) -> IngestResponse:
    """The spec §2.1 response shape, built from a stored lead."""
    return IngestResponse(
        lead_id=lead.id,
        status=lead.status,
        extracted=ExtractedLead(
            contact_name=lead.contact_name,
            email=lead.email,
            company_name=lead.company_name,
            company_domain=lead.company_domain,
            intent=lead.intent,
            urgency=lead.urgency,
            budget=lead.budget,
            summary=lead.summary,
            confidence_score=lead.confidence_score,
            missing_fields=lead.missing_fields,
        ),
        enrichment=EnrichmentResult(
            domain_valid=bool(lead.domain_valid),
            is_free_email=bool(lead.is_free_email),
            website_live=bool(lead.website_live),
            website_status_code=lead.website_status_code,
            website_title=lead.website_title,
            enrichment_errors=lead.enrichment_errors,
        ),
        routing_reason=lead.routing_reason,
        duplicate=duplicate,
    )