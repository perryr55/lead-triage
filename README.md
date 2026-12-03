# Lead Intake & Triage Pipeline

Takes messy inbound leads (emails, form messages, DMs, call notes), extracts structured fields with an LLM, verifies the company with real DNS and website checks, and routes each lead to **AUTO_QUALIFIED**, **NEEDS_REVIEW** or **REJECTED** with deterministic code. Qualified and approved leads are posted to a configurable webhook, and every step is recorded in a per-lead trace.

**Live:** https://lead-triage-16qp.onrender.com (no login)

Design decisions, trade-offs and known gaps are in [DECISIONS.md](DECISIONS.md).

## Architecture

One FastAPI service on Render serves both the dashboard and the JSON API, with Postgres on Neon and Gemini 3.5 Flash-Lite called over REST. All three intake channels (the web form, CSV upload and `POST /api/ingest`) call the same `process_lead` pipeline:

```
dedupe → extract (3 parallel LLM runs, majority vote) → enrich (DNS/MX + live website, SSRF-guarded)
       → route (plain code) → store with trace → webhook (on AUTO_QUALIFIED / APPROVED)
```

- **Extraction:** three independent runs; each field is decided by majority vote, and `confidence_score` measures how far the runs agree rather than asking the model to rate itself.
- **Routing:** AUTO_QUALIFIED needs SALES or PARTNERSHIP intent, confidence ≥ 0.75, a contact email, and either a non-free business email on a domain that accepts mail or a live company website. SPAM/UNKNOWN at confidence ≥ 0.75 is REJECTED. Everything else, including any failed extraction, goes to NEEDS_REVIEW.
- **Review:** reviewers can edit extracted fields and approve or reject from the lead page; approval fires the webhook.
- **Batch:** CSV rows run in the background, at most 3 at a time, under one shared Gemini rate gate (15 calls a minute) that serves single leads first. Bad rows are isolated, and an interrupted batch resumes after a restart.

## Try it

Single lead (returns `201`, or `200` with `"duplicate": true` if this exact lead was already submitted):

```bash
curl -s -X POST https://lead-triage-16qp.onrender.com/api/ingest \
  -H "Content-Type: application/json" \
  -d '{"source":"email","raw_text":"Hi, I am Jane from Example Corp (example.com). We need an AI agent to triage our support tickets, budget $15k, live next month. Reach me at jane@example.com"}'
```

A missing, empty or non-string `raw_text` returns `400` with a JSON body naming the field.

CSV batch (columns `source`, `raw_text`, optional `external_id`; up to 100 rows, 2 MB):

```bash
curl -s -F "file=@samples/leads.csv" https://lead-triage-16qp.onrender.com/api/batches
curl -s https://lead-triage-16qp.onrender.com/api/batches/<batch_id>
```

[samples/leads.csv](samples/leads.csv) includes a valid lead, a support request, a blank row, a malformed row and a duplicate, to show per-row isolation.

## Endpoints

| Method | Path | What it does |
|---|---|---|
| POST | `/api/ingest` | Run one lead through the pipeline; returns the extracted fields, enrichment and routing reason |
| POST | `/api/batches` | Upload a CSV; returns `202` with a `batch_id` and processes in the background |
| GET | `/api/batches/{id}` | Batch status with each row's result |
| GET | `/` | Dashboard with filter tabs and the single-lead form |
| GET | `/leads/{id}` | Lead detail: raw text, extracted fields, enrichment, trace, webhook deliveries, review actions |
| GET | `/batches` | CSV upload page and recent batches |
| GET | `/export.csv?status=…` | The current dashboard view as CSV |
| GET | `/settings` | Outbound webhook URL (https only) |
| GET | `/health`, `/health/db` | Liveness, and a database check used by the uptime pinger |
| GET | `/docs` | Interactive API docs |

All `/api` errors share one shape: `{"errors": [{"field": …, "message": …}]}`. `POST /api/ingest` is limited to 5 requests a minute (each new lead costs three LLM calls) and returns `429` with `Retry-After` beyond that.

## Stack

FastAPI · SQLAlchemy 2 (async) with asyncpg · Pydantic v2 · httpx · dnspython · Jinja2 · Postgres on Neon · Render · Gemini 3.5 Flash-Lite. All free tiers.

## Run locally

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then fill in the values below
uvicorn app.main:app --reload
```

Tables are created on startup. Open http://127.0.0.1:8000.

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Postgres connection string (Neon's pooled URL works as is) |
| `GEMINI_API_KEY` | Google AI Studio API key |
| `GEMINI_MODEL` | Defaults to `gemini-3.5-flash-lite` |

`.env` is git-ignored; never commit real values.

## Checks

- `scripts/try_extract.py` runs the brief's sample leads plus a prompt-injection attempt through extraction; output in `docs/extraction-check.txt`.
- `scripts/try_enrich.py` runs the enrichment checks, including SSRF probes (loopback, link-local metadata address, private ranges, non-standard ports); output in `docs/enrichment-check.txt`.
