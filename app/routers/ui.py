"""Server-rendered pages: the dashboard, the lead form, and each lead's trace.

Plain HTML forms and full page loads, no front-end framework
"""

import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db import get_session
from app.models import Lead
from app.schemas import IngestRequest
from app.services.pipeline import process_lead
from app.services.ratelimit import ingest_limiter

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=Path(__file__).resolve().parent.parent / "templates")

# did +5:30 for IST 
IST = timezone(timedelta(hours=5, minutes=30), "IST")


def ist(value: datetime, fmt: str = "%d %b %H:%M") -> str:
    return value.astimezone(IST).strftime(fmt)


templates.env.filters["ist"] = ist

# (query value, tab label). None means all leads.
TABS = [
    (None, "All"),
    ("AUTO_QUALIFIED", "Auto-qualified"),
    ("NEEDS_REVIEW", "Needs review"),
    ("APPROVED", "Approved"),
    ("REJECTED", "Rejected"),
]
VALID_STATUSES = {value for value, _ in TABS if value}
PAGE_SIZE = 100
SOURCES = ["email", "form", "dm", "transcript"]

# One-click examples, as given in the PS PDF
PRESETS = [
    {
        "label": "Sample 1: Neha from freightpulse",
        "source": "email",
        "text": "fwd: hi!! got your contact from a friend. we run a 40-person logistics startup "
                "called FreightPulse (freightpulse.com) and our ops team is drowning in manual "
                "whatsapp orders. can we hop on a call this week? need to fix this before Q1. "
                "- Neha, neha@freightpulse.com",
    },
    {
        "label": "Sample 2: rahul99@gmail.com",
        "source": "dm",
        "text": "hey do u guys build custom ai agents? we might need one for our clinic soon, "
                "let me know pricing. reach me at doc.rahul99@gmail.com",
    },
    {
        "label": "Spam Row",
        "source": "form",
        "text": "BUY CHEAP FOLLOWERS NOW CLICK HERE!!!",
    },
]


async def _render_dashboard(
    request: Request,
    session: AsyncSession,
    *,
    status: str | None = None,
    form_error: str | None = None,
    form_text: str = "",
    form_source: str = "email",
    status_code: int = 200,
):
    if status not in VALID_STATUSES:
        status = None  # an unknown filter shows everything rather than an error page
    query = select(Lead).order_by(Lead.created_at.desc()).limit(PAGE_SIZE)
    if status:
        query = query.where(Lead.status == status)
    leads = (await session.scalars(query)).all()

    rows = await session.execute(select(Lead.status, func.count()).group_by(Lead.status))
    counts = dict(rows.all())
    counts[None] = sum(counts.values())

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "leads": leads, "tabs": TABS, "active": status, "counts": counts,
            "page_size": PAGE_SIZE, "sources": SOURCES, "presets": PRESETS,
            "form_error": form_error, "form_text": form_text, "form_source": form_source,
        },
        status_code=status_code,
    )


@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request, status: str | None = None, session: AsyncSession = Depends(get_session)
):
    return await _render_dashboard(request, session, status=status)


@router.post("/leads")
async def submit_lead(
    request: Request,
    raw_text: str = Form(""),
    source: str = Form("email"),
    session: AsyncSession = Depends(get_session),
):
    """The web form: the same validation, rate limit and pipeline as the API."""
    try:
        payload = IngestRequest(source=source, raw_text=raw_text)
    except ValidationError as exc:
        message = exc.errors()[0]["msg"].removeprefix("Value error, ")
        return await _render_dashboard(
            request, session, form_error=message, form_text=raw_text,
            form_source=source, status_code=400,
        )

    wait = ingest_limiter.check()
    if wait is not None:
        return await _render_dashboard(
            request, session,
            form_error=f"Rate limit reached ({ingest_limiter.limit} leads a minute). "
                       f"Try again in {math.ceil(wait)} s.",
            form_text=raw_text, form_source=source, status_code=429,
        )

    lead, duplicate = await process_lead(
        session, request.app.state.http, raw_text=payload.raw_text, source=payload.source
    )
    # Redirect after the POST, so refreshing the result page can't resubmit the form.
    url = f"/leads/{lead.id}" + ("?duplicate=1" if duplicate else "")
    return RedirectResponse(url, status_code=303)


@router.get("/leads/{lead_id}", response_class=HTMLResponse)
async def lead_detail(request: Request, lead_id: str, session: AsyncSession = Depends(get_session)):
    # Async SQLAlchemy can't load relationships lazily, so the trace and
    # deliveries are loaded together with the lead.
    lead = await session.scalar(
        select(Lead)
        .where(Lead.id == lead_id)
        .options(selectinload(Lead.events), selectinload(Lead.deliveries))
    )
    if lead is None:
        raise HTTPException(status_code=404, detail="No lead with that id")
    return templates.TemplateResponse(
        request,
        "lead.html",
        {"lead": lead, "duplicate": request.query_params.get("duplicate") == "1"},
    )