"""Deterministic triage routing 

A pure function: no I/O and no model calls, so the same inputs always give
the same status. The LLM supplies what it read from the text; only this
code decides what happens to the lead.
"""

from app.schemas import EnrichmentResult, ExtractedLead, Status

CONFIDENCE_THRESHOLD = 0.75
QUALIFYING_INTENTS = {"SALES", "PARTNERSHIP"}
REJECTABLE_INTENTS = {"SPAM", "UNKNOWN"}


def _sentence(parts: list[str]) -> str:
    text = "; ".join(parts)
    return text[0].upper() + text[1:] + "."


def route(
    lead: ExtractedLead, enrichment: EnrichmentResult, extraction_ok: bool
) -> tuple[Status, str]:
    """Return the lead's status and a reason a person can read."""
    confidence = lead.confidence_score

    # A failed extraction tells us nothing about the lead, so a person decides
    if not extraction_ok:
        return "NEEDS_REVIEW", "Automatic extraction failed, so a person needs to read the raw text."

    # Rejection is as final as auto-qualification -- nobody reviews either --
    # so it needs the same confidence. A real lead should not get rejected
    # unseen while spam if wrongly sent to review costs a reviewer a few seconds
    if lead.intent in REJECTABLE_INTENTS:
        if confidence >= CONFIDENCE_THRESHOLD:
            return "REJECTED", f"Classified as {lead.intent} with confidence {confidence:.2f}."
        return "NEEDS_REVIEW", (
            f"Possibly {lead.intent}, but confidence {confidence:.2f} is below "
            f"{CONFIDENCE_THRESHOLD}, so a person should confirm."
        )

    has_contact = lead.email is not None
    business_email = enrichment.domain_valid and not enrichment.is_free_email
    verified = business_email or enrichment.website_live

    failures = []
    if lead.intent not in QUALIFYING_INTENTS:
        failures.append(f"intent is {lead.intent}, not SALES or PARTNERSHIP")
    if confidence < CONFIDENCE_THRESHOLD:
        failures.append(f"confidence {confidence:.2f} is below {CONFIDENCE_THRESHOLD}")
    if not has_contact:
        failures.append("no contact email")
    if not verified:
        if enrichment.is_free_email:
            failures.append("free email provider and no live company website")
        else:
            failures.append("no valid business email domain or live company website was verified")

    if failures:
        return "NEEDS_REVIEW", _sentence(failures)
    evidence = "valid business email domain" if business_email else "live company website"
    return "AUTO_QUALIFIED", (
        f"{lead.intent} enquiry, confidence {confidence:.2f}, contact present, {evidence} verified."
    )