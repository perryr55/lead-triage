"""Server-rendered pages: the dashboard, the lead form, each lead's trace,
and the reviewer actions.

Plain HTML forms and full page loads, no front-end framework
"""

#dependencies

import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import get_args

from fastapi import APIRouter, Depends, Form, HTTPException, Request, File, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db import get_session
from app.models import Lead, Batch
from app.schemas import IngestRequest, Intent, LeadEdit, Urgency
from app.services import review, webhook, batches
from app.services.pipeline import process_lead
from app.services.ratelimit import ingest_limiter

import csv
import io

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=Path(__file__).resolve().parent.parent / "templates")

# Stored in UTC, shown in IST via a +5:30 correction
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

# Presets as given in the PS PDF
PRESETS = [
    {
        "label": "Sample 1: Neha from FreightPulse",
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

NOTICES = {
    "saved": "Changes saved.",
    "unchanged": "That action no longer applies: the lead's status has already changed.",
    "invalid": "Those values weren't valid, so nothing was saved.",
}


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


def _back_to(lead_id: str, notice: str | None = None) -> RedirectResponse:
    url = f"/leads/{lead_id}" + (f"?notice={notice}" if notice else "")
    return RedirectResponse(url, status_code=303)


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
        {
            "lead": lead,
            "duplicate": request.query_params.get("duplicate") == "1",
            "notice": NOTICES.get(request.query_params.get("notice", "")),
            "can_approve": lead.status in review.APPROVABLE,
            "can_reject": lead.status in review.REJECTABLE,
            "can_edit": lead.status in review.EDITABLE,
            "can_retry": lead.status in webhook.SENDABLE and not any(
                d.status_code is not None and 200 <= d.status_code < 300 for d in lead.deliveries
            ),
            "intents": get_args(Intent),
            "urgencies": get_args(Urgency),
        },
    )


@router.post("/leads/{lead_id}/approve")
async def approve_lead(request: Request, lead_id: str, session: AsyncSession = Depends(get_session)):
    ok = await review.decide(session, request.app.state.http, lead_id, "approve")
    return _back_to(lead_id, None if ok else "unchanged")


@router.post("/leads/{lead_id}/reject")
async def reject_lead(request: Request, lead_id: str, session: AsyncSession = Depends(get_session)):
    ok = await review.decide(session, request.app.state.http, lead_id, "reject")
    return _back_to(lead_id, None if ok else "unchanged")


@router.post("/leads/{lead_id}/edit")
async def edit_lead(
    request: Request,
    lead_id: str,
    contact_name: str = Form(""),
    email: str = Form(""),
    company_name: str = Form(""),
    company_domain: str = Form(""),
    intent: str = Form("UNKNOWN"),
    urgency: str = Form("LOW"),
    budget: str = Form(""),
    summary: str = Form(""),
    session: AsyncSession = Depends(get_session),
):
    try:
        changes = LeadEdit(
            contact_name=contact_name, email=email, company_name=company_name,
            company_domain=company_domain, intent=intent, urgency=urgency,
            budget=budget, summary=summary,
        )
    except ValidationError:
        return _back_to(lead_id, "invalid")
    ok = await review.edit(session, request.app.state.http, lead_id, changes)
    return _back_to(lead_id, "saved" if ok else "unchanged")




@router.post("/leads/{lead_id}/retry")
async def retry_webhook(request: Request, lead_id: str, session: AsyncSession = Depends(get_session)):
    ok = await webhook.retry(session, request.app.state.http, lead_id)
    return _back_to(lead_id, None if ok else "unchanged")


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request, session: AsyncSession = Depends(get_session)):
    return templates.TemplateResponse(request, "settings.html", {
        "url": await webhook.get_url(session),
        "saved": request.query_params.get("saved") == "1",
    })


@router.post("/settings")
async def save_settings(
    request: Request, webhook_url: str = Form(""), session: AsyncSession = Depends(get_session)
):
    if not webhook_url.strip():
        await webhook.set_url(session, None)  # an empty field stops sending
        return RedirectResponse("/settings?saved=1", status_code=303)
    try:
        url = await webhook.validate_url(webhook_url)
    except webhook.WebhookURLError as exc:
        return templates.TemplateResponse(request, "settings.html", {
            "url": await webhook.get_url(session), "error": str(exc), "entered": webhook_url,
        }, status_code=400)
    await webhook.set_url(session, url)
    return RedirectResponse("/settings?saved=1", status_code=303)



async def _render_batches(request: Request, session: AsyncSession, error: str | None = None,
                          status_code: int = 200):
    recent = (await session.scalars(
        select(Batch).order_by(Batch.created_at.desc()).limit(20)
    )).all()
    return templates.TemplateResponse(request, "batches.html", {
        "batches": [batches.summary(b) for b in recent],
        "error": error,
        "max_rows": batches.MAX_ROWS,
        "max_mb": batches.MAX_BYTES // 1_000_000,
    }, status_code=status_code)


@router.get("/batches", response_class=HTMLResponse)
async def batches_page(request: Request, session: AsyncSession = Depends(get_session)):
    return await _render_batches(request, session)


@router.post("/batches")
async def upload_batch_form(request: Request, file: UploadFile = File(...),
                            session: AsyncSession = Depends(get_session)):
    data = await file.read(batches.MAX_BYTES + 1)
    try:
        record = await batches.create(session, request.app.state.http, file.filename, data)
    except batches.CSVError as exc:
        return await _render_batches(request, session, error=str(exc), status_code=400)
    return RedirectResponse(f"/batches/{record.id}", status_code=303)


@router.get("/batches/{batch_id}", response_class=HTMLResponse)
async def batch_page(request: Request, batch_id: str, session: AsyncSession = Depends(get_session)):
    record = await session.get(Batch, batch_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Batch not found")
    return templates.TemplateResponse(request, "batch.html", {
        "record": record, "summary": batches.summary(record),
    })


EXPORT_COLUMNS = (
    "id", "status", "source", "contact_name", "email", "company_name", "company_domain",
    "intent", "urgency", "budget", "confidence_score", "missing_fields",
    "domain_valid", "is_free_email", "website_live", "website_status_code",
    "routing_reason", "summary", "external_id", "raw_text",
)
_EXPORT_TZ = timezone(timedelta(hours=5, minutes=30))  # IST, like the dashboard
_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    if isinstance(value, str) and value.startswith(_FORMULA_START):
        # Lead text comes from strangers: a leading quote stops a spreadsheet
        # from running "=HYPERLINK(...)" or similar as a formula.
        return "'" + value
    return str(value)


@router.get("/export.csv")
async def export_csv(status: str | None = None, session: AsyncSession = Depends(get_session)):
    """The dashboard's current view as a CSV download."""
    query = select(Lead).order_by(Lead.created_at.desc())
    if status:
        if status not in VALID_STATUSES:
            raise HTTPException(status_code=400, detail="Unknown status filter")
        query = query.where(Lead.status == status)
    leads = (await session.scalars(query)).all()

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["received_at_ist", *EXPORT_COLUMNS])
    for lead in leads:
        writer.writerow([
            lead.created_at.astimezone(_EXPORT_TZ).isoformat(timespec="seconds"),
            *(_csv_cell(getattr(lead, column)) for column in EXPORT_COLUMNS),
        ])

    filename = f"leads-{(status or 'all').lower()}-{datetime.now(_EXPORT_TZ):%Y%m%d-%H%M}.csv"
    return Response(
        "\ufeff" + buffer.getvalue(),  # byte-order mark: Excel then reads UTF-8 correctly
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )