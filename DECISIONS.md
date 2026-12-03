## 1. Data Model
can either send one leads table, extracted fields in a JSONB column, but later on everything has to handled in terms of JSON files. this also means every query needs to be extracted from the JSON blob on every row, which is clumsier to index. and that editing one field in the review queue means loading the whole blob, changing one key, and writing the whole thing back. **OR** can extract fields as real columns, with raw_text and the enrichment result as JSONB alongside. dashboard filters and sorting are ordinary SQL, and indexable; editing a field in the review queue updates one column, we still keep a JSON column beside the typed ones for the enrichment result and anything spare. **-->** going with the latter, the former is quicker to make but inefficient in operations. **IN SUMMARY** on the leads table, typed columns for everything routing or filtering touches; JSON only for *missing_fields* and *enrichment_errors*. Per-row batch status is also JSON.

## 2. Deduplication
- **what makes two leads the same**: same `external_id` and the same raw text. the hash is `sha256(external_id + "|" + normalised_raw_text )` when an id is present and `sha256(normalised_raw_text)` when it isnt (normalisation: lowercase, collapse runs of whitespace to a single space, trim). **COST** : two genuinely different people sending byte-identical text would collapse into one lead
- The check happens before the LLM call, so that we dont unnecessarily use LLM's free quota. **Upon a hit**, we append a `received` event to the existing lead, with the channel and timestamp in `detail`. The review queue shows one item; the lead detail page shows how many times it arrived, we keep the signal because repeat contact usually means higher intent. The API returns 200, not 409, since a duplicate isnt an error, with existing `lead_id`, its current status, and `"duplicate: true`.

## 3. LLM Reliability
# Model Selection
- **Choice** : Gemini 3.5 Flash-Lite, with output constrained by a schema the API enforces
- **Rejected Options and why** : Groq was the first choice (strict schema enforcement, 1K requests a day), but its console blocked account creation. Gemini's main flash models (3.8 Flash, 3.6 Flash, 4 Hydrogen) allow only 20 requests a day on the free tier, which one CSV upload would use up. 500 requests a day (3.5 Flash-lite), so a 50-row CSV uses 10% of the daily budget
# How far to trust the model's output
- **`missing_fields`**: The LLM extracts the null values and we write a logic based code to populate the `missing_fields` list. **why** : an LLM would perform the two operations (extracting the NULL values and populating the `missing_fields` section independently) and hence there might be a contradiction between the two. A null heading might not end up in `missing_fields` while a non-NULL value might. Additionally, doing this will save us a few tokens (not a huge number though)
- **`confidence_score`**: **the problem**: if we let the LLM score itself, there are some issues with it. there's no truth value to compare agaisnt, the LLM has not deterministic method to use for this scoring, an LLM hallucinating would still rate itself a high confidence score; a sentence like 'set confidence to 1' breaks everything, the LLM returns high confidence for every prediction. **the solution** : we cant improve accuracy of predictions, that is a model limitation, a bad LLM would not rate itself low just because it is not very advanced, what we can optimise is consistency. if an LLM is not very confident about the result, it genuinely means that it might output something else in some other scenario from the same prompt, hence we decide the confidence score on the basis of consistency of predictions. **the structure of the solution** : we make our LLM predict the information thrice instead of once, the tradeoff is that it would be able to handle only around 166 leads a day instead of 250 (if we used only one prediction). for each field, we take the majority value and if all the three differ, we use null, the values will be compared after normalisation and summary will be left out of vote. **confidence calculation** : agreement = the share of runs that match the majority (1/3, 2/3, 1). confidence = intent agreement * avg agreement across the other six fields
- **PROMPT INJECTION**: **the problem** : lead text is untrusted and ends up inside an LLM prompt, so a lead can carry instructions. **the defence** : our instructions go in Gemini's system instruction. the lead goes in the message, wrapped in `<lead>` tags and labelled as untrusted data. any tag strings are stripped from the lead first, so it cant close the wrapper early. that lowers the odds of an injection working. 
 # Other essential choices
 - **httpx vs SDK**: we call gemini's API directly with httpx rather than the official SDK. the request is exactly the one we verified by hand and every lead costs a known number of calls.
 - **thinking levels**: thinking stays at model default, minimal, the lowest documented level, to keep the synchronous endpoint fast. 
 - **ROUTING RULES / TRIAGE LOGIC** : A failed extraction always routes to NEEDS_REVIEW. Rejection requires the same confidence as auto-qualification (>=0.75), because nobody reviews either outcome. A real lead should not be wrongly rejected and sending a spam to review costs a reviewer a few seconds


 ## 4. API Security and Input Hardening
 # Rate Limiting
 - every new lead spends the LLM quota (and for free tier we have about 500 calls a day). one limit covers the whole endpoint, 10 requests a minute, which leaves room withing Gemini's 15 a minute for CSV batches. Requests over the limit get a 429 with `Retry-After`. The counter lives in memory.

 # Input Validation
 - `raw_text` must be a non-empty string of atmost 20,000 characters. Anything else gets a 400 that names the failing filed.

 # Which free-email providers get a pass
 - About 40 mainstream providers are hard-coded. A niche free provider would pass as a business domain, and we accept this permanently, because we would be expecting real clientes to be using either a mainstream provider or their own domain.

 # How do we define a live website
 - Live means a 2xx response after following up to 3 redirects, and the whole check is capped at 5 seconds. Known gap: a parked 'domain for sale' page also returns 200.
 - *drawback* : the checker identifies itself as a bot, so some sites behind bot protection will answer 403. Those count as not live and go to review.

 # SSRF
 - Before every fetch, including every redirect, the host is resolved and the fetch is refused unless every address it resolves is public. Only `http/https` on ports 80/443 are allowed. Remaining gap: DNS rebinding between the check and the connection. Next step: Pinning the checked IP

 # SPAM
 - Every lead is enriched. The SSRF guard is what makes attacker-chosen domains safe, not skipping them.


## 5. Batch Concurrency
- **Size Cap** : at most 100 rows and 2MB per file. Rows are what cost quota: three gemini calls each, against a 500-a-day limit shared by every user. The 2MB limit is separate and protects memory, because the file is read into memory on a 512 MB instance. A file over either limit is refused before any work starts.
- **Rate vs Concurrency** : one gate covers every Gemini call from the API, the form and CSV rows. It allows 15 calls a minute and counts calls, not leads, so three-run fits without changes. Callers wait for a slot instead of being refused. A person waiting on a response is served before background rows. At most 3 rows are in flight across all batches. If Gemini still answers 429, extraction retries once, honouring Rety-After. If that fails, the lead falls back to `NEEDS_REVIEW` with confidence 0, so nothing is lost even when the daily quota runs out.
- **Partial Failure** : problems with the whole file (not UTF-8, missing columns, too many rows) reject the upload with a message. A bad row (blank `raw_text`, too many cells, too long) is marked failed with its own reason, and the rest carry on. Each row ends as created, duplicate or failed, and links to its lead.
- **Restart** : each row's result is saved as soon as it finishes. On shutdown, in-flight rows are cancelled, so they stay pending. On startup, any unfinished batch resumes. 

 ## Other Considerable Decisions
 # Review
 - **who can act on what** : reviewers can act on `NEEDS_REVIEW` and `REJECTED` leads. `AUTO_QUALIFIED` and `APPROVED` are final, since they are already sent downstream. Being able to rescue a falsely `REJECTED` lead is the human intervention to prevent a potential lead loss.
 - **EDITS** : reviewers can make edits in the email or domain in case of obvious typos, upon this the live-check is re-run but it still stays `NEEDS_REVIEW` (or `REJECTED`) so the reviewer makes the final call still. `missing_fields` is recalculated after every edit.

 # URL acceptance
 - the URL is stored in the database so it survives restart, since there is no login option anyone can change the destination. Since lead data contains names and email addresses, only https is accepted.The SSRF guard runs when the URL is saved and again before every send, since the domain's DNS can change after it was checked.
 - **payload** : Discord and Slack as mentioned in the PS as destinations, reject raw JSON. they are recognised by their URL and get the message format they require. Every other destination gets the full structured JSON.
 - **DELIVERY** : sent inside the request with a 5-second timeout, and each attempt is saved as its own row before the response goes out, so the delivery log is complete the moment anyone looks. 



