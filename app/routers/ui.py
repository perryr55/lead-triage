"""Server-rendered pages: the dashboard and each lead's detail and trace.

Plain HTML and full page loads, no front-end framework
"""

# dependencies

from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db import get_session
from app.models import Lead

from datetime import datetime, timedelta, timezone

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=Path(__file__).resolve().parent.parent / "templates")

# doing a +5:30 to convert the default UTC time to IST time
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


@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request, status: str | None = None, session: AsyncSession = Depends(get_session)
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

    return templates.TemplateResponse(request, "dashboard.html", {
        "leads": leads, "tabs": TABS, "active": status,
        "counts": counts, "page_size": PAGE_SIZE,
    })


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
    return templates.TemplateResponse(request, "lead.html", {"lead": lead})