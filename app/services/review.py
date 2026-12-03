"""Reviewer actions: approve, reject and edit

Reviewers can act on NEEDS_REVIEW and REJECTED leads. AUTO_QUALIFIED and
APPROVED are final
Rescuing a REJECTED lead is the human override for the costly mistake -- a real lead rejected
with nobody watching.
"""

#dependencies

import time
from datetime import datetime, timezone

import httpx
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Event, Lead
from app.schemas import LeadEdit
from app.services.enrich import enrich
from app.services.extract import NULLABLE_FIELDS, _normalise_domain
from app.services.pipeline import to_response
from app.services import webhook

APPROVABLE = {"NEEDS_REVIEW", "REJECTED"}
REJECTABLE = {"NEEDS_REVIEW"}
EDITABLE = {"NEEDS_REVIEW", "REJECTED"}

_ACTIONS = {
    "approve": (APPROVABLE, "APPROVED"),
    "reject": (REJECTABLE, "REJECTED"),
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def decide(session: AsyncSession, client: httpx.AsyncClient, lead_id: str, action: str) -> bool:
    """Approve or reject. Returns False if the lead's status no longer allows it."""
    allowed, new_status = _ACTIONS[action]
    lead = await session.get(Lead, lead_id)
    if lead is None or lead.status not in allowed:
        return False
    old_status = lead.status

    # Conditional update: it only applies if the status is still the one just
    # read, so a double-click or two reviewers at once can't apply the decision twice
    result = await session.execute(
        update(Lead)
        .where(Lead.id == lead_id, Lead.status == old_status)
        .values(status=new_status)
    )
    if result.rowcount != 1:
        await session.rollback()
        return False

    # Since a login page should not be there so there is no reviewer identity to record.
    session.add(Event(
        lead_id=lead_id, stage="reviewed", created_at=_now(),
        detail={"action": action, "from": old_status, "to": new_status, "by": "reviewer"},
    ))
    await session.commit()
    if new_status == "APPROVED":
        await webhook.deliver(session, client, lead, "lead.approved")
    return True


async def edit(
    session: AsyncSession, client: httpx.AsyncClient, lead_id: str, changes: LeadEdit
) -> bool:
    """Apply a reviewer's corrections. Returns False if the lead can't be edited."""
    lead = await session.get(Lead, lead_id)
    if lead is None or lead.status not in EDITABLE:
        return False

    new = changes.model_dump()
    if new["email"]:
        new["email"] = new["email"].lower()
    if new["company_domain"]:
        new["company_domain"] = _normalise_domain(new["company_domain"])

    diff = {
        name: {"from": getattr(lead, name), "to": value}
        for name, value in new.items()
        if getattr(lead, name) != value
    }
    if not diff:
        return True

    for name, value in new.items():
        setattr(lead, name, value)
    lead.missing_fields = [name for name in NULLABLE_FIELDS if getattr(lead, name) is None]
    session.add(Event(lead_id=lead_id, stage="edited", created_at=_now(),
                      detail={"changes": diff, "by": "reviewer"}))

    # A corrected email or domain gets fresh live checks, so the reviewer
    # decides on current evidence. Routing is NOT re-run: a correction does not
    # auto-qualify the lead 
    if "email" in diff or "company_domain" in diff:
        started = time.monotonic()
        enrichment = await enrich(to_response(lead, False).extracted, client)
        for name, value in enrichment.model_dump().items():
            setattr(lead, name, value)
        session.add(Event(
            lead_id=lead_id, stage="enriched", ok=not enrichment.enrichment_errors,
            duration_ms=int((time.monotonic() - started) * 1000), created_at=_now(),
            detail={**enrichment.model_dump(), "reason": "re-run after a reviewer edit"},
        ))

    await session.commit()
    return True