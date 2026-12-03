"""
ORM models for the lead pipeline.
Storage rule as mentioned in DECISIONS.md ##1: anything the routing logic or a dashboard
filter reads is a typed column, so the database enforces its shape and the query planner 
can index it. JSON is reserved for values that are only ever displayed.
"""

from hashlib import new
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Float, ForeignKey, Integer, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base

def new_id()-> str:
    return uuid.uuid4().hex

class Lead(Base):
    # one submitted lead, from any of the three intake channels
    __tablename__ = "leads"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)

    # ------ INTAKE: what arrived, and how -------
    source: Mapped[str] = mapped_column(String(32)) # email | form | dm | transcript
    raw_text: Mapped[str] = mapped_column(Text)
    external_id: Mapped[str | None] = mapped_column(String(128)) # optional CSV column

    # Duplication Handling
    dedupe_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    batch_id: Mapped[str | None] = mapped_column(ForeignKey("batches.id"))


    # extracted by the LLM, validated by the Pydantic before it reaches here
    contact_name: Mapped[str | None] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320)) # RFC max length
    company_name: Mapped[str | None] = mapped_column(String(200))
    company_domain: Mapped[str | None] = mapped_column(String(253)) # DNS max length
    intent: Mapped[str] = mapped_column(String(16), default="UNKNOWN", index=True)
    urgency: Mapped[str] = mapped_column(String(8), default = "LOW")
    budget: Mapped[str | None] = mapped_column(String(64))  # free text: "$8k", "~10 lakh"
    summary: Mapped[str] = mapped_column(Text, default="")
    confidence_score: Mapped[float] = mapped_column(Float, default=0.0)

    missing_fields: Mapped[list] = mapped_column(JSONB, default=list)


    # --- enrichment: live DNS and HTTP results ---
    domain_valid: Mapped[bool | None] = mapped_column(Boolean)
    is_free_email: Mapped[bool | None] = mapped_column(Boolean)
    website_live: Mapped[bool | None] = mapped_column(Boolean)
    website_status_code: Mapped[int | None] = mapped_column(Integer)
    website_title: Mapped[str | None] = mapped_column(String(500))
    enrichment_errors: Mapped[list] = mapped_column(JSONB, default=list)


    # --- routing: what the triage logic decided ---
    status: Mapped[str] = mapped_column(String(16), default="NEEDS_REVIEW", index=True) 
    routing_reason: Mapped[str] = mapped_column(Text, default="")

    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now())

    # cascade: deleting a lead removes its trace and delivery history with it
    events: Mapped[list["Event"]] = relationship(
            back_populates="lead", cascade="all, delete-orphan", order_by="Event.created_at"
    )
    deliveries: Mapped[list["Delivery"]] = relationship(
            back_populates="lead", cascade="all, delete-orphan"
    )


class Event(Base):
    # one row per pipeline stage, successful or not. this is the audit trace
    __tablename__ = "events"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    lead_id: Mapped[str] = mapped_column(ForeignKey("leads.id"), index=True)
    # received | extracted | enriched | routed | duplicate | edited | reviewed | webhook | webhook_skipped
    stage: Mapped[str] = mapped_column(String(32))
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    detail: Mapped[dict] = mapped_column(JSONB, default=dict)  # stage-specific payload
    duration_ms: Mapped[int | None] = mapped_column(Integer)  # for spotting slow lookups
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    lead: Mapped["Lead"] = relationship(back_populates="events")


class Delivery(Base):
    # one row per outbound webhook attempt, successful or not
    __tablename__ = "deliveries"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    lead_id: Mapped[str] = mapped_column(ForeignKey("leads.id"), index=True)
    url: Mapped[str] = mapped_column(String(2000))  # recorded per attempt: it's editable
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    status_code: Mapped[int | None] = mapped_column(Integer)  # null if we never connected
    # Truncated on write: a destination returning a large body must not be
    # able to bloat our rows.
    response_body: Mapped[str | None] = mapped_column(String(2000))
    error: Mapped[str | None] = mapped_column(Text)  # transport failure, not an HTTP error
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )

    lead: Mapped["Lead"] = relationship(back_populates="deliveries")


class Batch(Base):
    # one CSV upload
    __tablename__ = "batches"

    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    filename: Mapped[str] = mapped_column(String(255))
    total_rows: Mapped[int] = mapped_column(Integer, default=0)
    processed: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|running|done
    rows: Mapped[list] = mapped_column(JSONB, default=list)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )



class Setting(Base):
    """A small key-value store for settings that must survive restarts,
    such as the outbound webhook URL."""

    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(2000))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )