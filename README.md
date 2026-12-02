# Lead Intake & Triage Pipeline

Turns messy inbound leads (emails, form posts, DMs, CSV uploads) into structured,
verified, routed records. An LLM extracts the fields, live DNS and HTTP checks
verify them, and deterministic code decides whether each lead is auto-qualified,
rejected, or sent to a human reviewer.

**Live:** https://lead-triage-16qp.onrender.com
(Free-tier hosting: the first request after a quiet spell can take up to a minute.)

## Try it

```bash
curl -X POST https://lead-triage-16qp.onrender.com/api/ingest \
  -H 'Content-Type: application/json' \
  -d '{"source":"email","raw_text":"Hi, I am Priya from Acme Logistics (priya@acmelogistics.io). Looking to automate invoice processing, budget around $8k, need it live next month."}'
```

Run it twice: the second call returns the same lead with `"duplicate": true`.
Change any word in `raw_text` to create a new lead.

## Stack

FastAPI (dashboard and API in one service) · Postgres on Neon ·
Gemini 3.5 Flash-Lite over REST · Render

## Running locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env    # then fill in the values
uvicorn app.main:app --reload
```

## Environment variables

| Variable | Purpose |
|---|---|
| `DATABASE_URL` | Postgres connection string (Neon pooled URL) |
| `GEMINI_API_KEY` | Gemini API key |
| `GEMINI_MODEL` | Model ID, defaults to `gemini-3.5-flash-lite` |

## Checking extraction

`python -m scripts.try_extract` runs the brief's sample leads, plus one
prompt-injection attempt, through extraction and prints the results.
Latest run: docs/extraction-check.txt
