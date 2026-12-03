"""Pydantic models for everything that crosses the API boundary.

Kept separate from the ORM models in app/models.py on purpose: these
describe the public contract, those describe storage
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

Intent = Literal["SALES", "PARTNERSHIP", "SUPPORT", "SPAM", "UNKNOWN"]
Urgency = Literal["HIGH", "MEDIUM", "LOW"]
Status = Literal["AUTO_QUALIFIED", "NEEDS_REVIEW", "REJECTED", "APPROVED"]


class IngestRequest(BaseModel):
    """Body of POST /api/ingest.

    The spec requires a 400 when raw_text is missing, empty, or not a
    string. These rules detect all three; the endpoint turns the failure
    into that 400 
    """

    source: str = Field(default="unknown", max_length=32)
    # StrictStr: a number or a list is rejected
    raw_text: StrictStr = Field(max_length=20_000)

    @field_validator("raw_text")
    @classmethod
    def reject_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("raw_text must not be empty or whitespace")
        return value

    @field_validator("source")
    @classmethod
    def normalise_source(cls, value: str) -> str:
        return value.strip().lower() or "unknown"


class LLMExtraction(BaseModel):
    """What the model is asked to fill in.

    Mirrors LLM_SCHEMA in app/services/extract.py field for field
    """

    model_config = ConfigDict(extra="ignore")

    contact_name: str | None
    email: str | None
    company_name: str | None
    company_domain: str | None
    intent: Intent
    urgency: Urgency
    budget: str | None
    summary: str
    confidence_score: float

    @field_validator("intent", "urgency", mode="before")
    @classmethod
    def upper_case_labels(cls, value):
        # Accept "sales" for "SALES"; anything not in the list still fails.
        return value.strip().upper() if isinstance(value, str) else value


class ExtractedLead(LLMExtraction):
    """The `extracted` object in the API response 

    missing_fields is computed in code from the null fields instead of letting
    the model generate it
    , so the list and the fields cannot contradict each other.
    """

    missing_fields: list[str]


class EnrichmentResult(BaseModel):
    #The `enrichment` object in the API response

    domain_valid: bool = False
    is_free_email: bool = False
    website_live: bool = False
    website_status_code: int | None = None
    website_title: str | None = None
    enrichment_errors: list[str] = Field(default_factory=list)


class IngestResponse(BaseModel):
    """Response of POST /api/ingest: the spec's shape plus `duplicate`."""

    lead_id: str
    status: Status
    extracted: ExtractedLead
    enrichment: EnrichmentResult
    routing_reason: str
    duplicate: bool = False




class LeadEdit(BaseModel):
    """Fields a reviewer may correct on the lead page. Confidence is the
    model's own reading, so it is not editable. Lengths match the database
    columns, so an over-long value is refused here, not by Postgres as a 500."""

    contact_name: str | None = Field(default=None, max_length=200)
    email: str | None = Field(default=None, max_length=320)
    company_name: str | None = Field(default=None, max_length=200)
    company_domain: str | None = Field(default=None, max_length=253)
    intent: Intent
    urgency: Urgency
    budget: str | None = Field(default=None, max_length=64)
    summary: str = Field(default="", max_length=2000)

    @field_validator("contact_name", "email", "company_name", "company_domain", "budget", mode="before")
    @classmethod
    def blank_is_none(cls, value):
        if isinstance(value, str):
            value = value.strip()
        return value or None