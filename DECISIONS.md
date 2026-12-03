## 1. Architecture
one FastAPI service on Render (free) serves the dashboard and the JSON API, with Postgres on Neon and Gemini 3.5 Flash-Lite called over REST with httpx. the form, the CSV upload and `POST /api/ingest` all call one `process_lead` pipeline: dedupe → extract → enrich → route → store with a trace → webhook. one process, so limiters live in memory and there is no queue or worker to keep alive.

## 2. Deduplication
- **what makes two leads the same**: same `external_id` and the same raw text. the hash is `sha256(external_id + "|" + normalised_raw_text)`, or `sha256(normalised_raw_text)` when there is no id. a unique index catches two arriving at once. **COST** : two different people sending byte-identical text collapse into one lead, and a reworded repeat isnt caught.
- The check happens before the LLM call, so we dont unnecessarily use LLM's free quota. **Upon a hit**, we add a `duplicate` event and return 200 (not 409 since a duplicate isnt an error) with the existing `lead_id` and `"duplicate": true`.

## 3. LLM Reliability
- **Choice** : Gemini 3.5 Flash-Lite, schema enforced by the API. Groq's console blocked account creation, and Gemini's main flash models allow only 20 requests a day; Flash-Lite allows 500.
- **`missing_fields`**: populated by our code from the null values, so it cant contradict the fields.
- **`confidence_score`**: a hallucinating LLM still rates itself high. we cant improve accuracy, what we can optimise is consistency. the LLM predicts thrice in parallel (around 165 leads a day instead of 500); each field takes the majority value after normalisation. if all three differ we keep a value from a run that agreed on intent, the low agreement already sends it to review. confidence = intent agreement * avg agreement across the other six fields; fewer than 2 valid runs gives 0.
- **retries** : At first, no retries inside a run was chosen. testing showed 3 of 6 calls failing (a timeout, two 503s), so each run now gets one retry.
- **PROMPT INJECTION**: The instructions go in Gemini's system instruction; the lead goes in `<lead>` tags, with tag strings stripped so it cant close the wrapper early; the model never sets a status.
- **ROUTING** : A failed extraction always routes to NEEDS_REVIEW. Rejection requires the same confidence as auto-qualification (>=0.75), because nobody reviews either outcome. reviewers can still rescue a `REJECTED` lead.

## 4. API Security and Input Hardening
- **Rate limiting** : every new lead costs three LLM calls, so the API and the form share 5 requests a minute (5 × 3 = Gemini's 15), with 429 and `Retry-After` beyond that.
- **Input validation** : `raw_text` must be a non-empty string of atmost 20,000 characters, else a 400 naming the field. every `/api` error has one shape, `{"errors": [{"field", "message"}]}`, never a stack trace.
- **SSRF** : before every fetch and every redirect, the host is resolved and refused unless every address is public; `http/https` on 80/443 only. live = 2xx within 3 redirects and 5 seconds. Every lead is enriched, SPAM included; the guard is what makes attacker-chosen domains safe.
- **Webhook** : no login, so anyone can change the destination: https only, SSRF-checked on save and before every send, payload marked `sender_verified: false` since enrichment proves a domain exists, not that the sender owns it.

## 5. Batch Concurrency
- **Size Cap** : at most 100 rows and 2MB per file. Rows are what cost quota: three gemini calls each, against a 500-a-day limit shared by every user. The 2MB limit protects memory on a 512 MB instance.
- **Rate vs Concurrency** : one gate covers every Gemini call, 15 a minute, counting calls not leads. Callers wait instead of being refused, and a person waiting on a response goes before background rows. At most 3 rows in flight, since the DB pool has 5 connections.
- **Partial Failure** : a bad file (not UTF-8, missing columns, too many rows) is refused before any work starts; a bad row is marked failed with its reason and the rest carry on. **Restart** : each row's result is saved as it finishes, unfinished batches resume on startup, and dedupe makes re-running a row safe.

## 6. A Real Bug
`create_all` creates missing tables but never alters existing ones. The Lead columns got dedented out of the class, so the table was created without them, and fixing the code didnt fix the table. Fixed by dropping and recreating it. **lesson** : migrations before real data.

## 7. Failure Modes Handled, and Two More Weeks
Gemini down or out of quota → NEEDS_REVIEW. dead or slow site → `enrichment_errors`, no crash. webhook down → logged, manual Retry.

**What I would harden next** : Alembic, API keys or per-IP limits, IP pinning, signed webhook retries, a job queue, parked-domain detection.
