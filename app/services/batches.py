"""CSV batch intake 

The upload is checked up front: a problem with the file as a whole (not UTF-8,
missing columns, too many rows) rejects it before any work starts, while a bad
row is marked failed with its reason and the rest carry on. Rows then run in
the background, at most CONCURRENCY at a time across all batches, and each
Gemini call waits at the shared gate behind any single-lead requests. Every
row's outcome is saved as it finishes, so a batch interrupted by a restart
resumes on startup; dedupe makes re-running a half-finished row safe.
"""

#dependencies
import asyncio
import csv
import io
import logging
from collections import Counter

import httpx
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import SessionLocal
from app.models import Batch
from app.schemas import IngestRequest
from app.services.pipeline import process_lead

logger = logging.getLogger(__name__)

MAX_ROWS = 100            # each row costs Gemini calls against a shared daily quota
MAX_BYTES = 2_000_000     # the file is read into memory on a 512 MB instance
MAX_EXTERNAL_ID = 128
CONCURRENCY = 3           # the DB pool has 5 connections; page loads need the rest
REQUIRED = ("source", "raw_text")
OPTIONAL = ("external_id",)
STATUSES = ("pending", "created", "duplicate", "failed")

_slots = asyncio.Semaphore(CONCURRENCY)   # shared by every batch, not one per batch
_save_lock = asyncio.Lock()               # row results are read-modify-write on one JSONB column
_tasks: set[asyncio.Task] = set()         # strong references, so running batches aren't garbage-collected


class CSVError(ValueError):
    """A problem with the file as a whole; the message says what to fix."""


# ---------- parsing ----------

def _new_row(number: int) -> dict:
    return {"row": number, "source": None, "raw_text": None, "external_id": None,
            "status": "pending", "lead_id": None, "lead_status": None, "error": None}


def _failed(row: dict, reason: str) -> dict:
    return {**row, "raw_text": (row["raw_text"] or "")[:200], "status": "failed", "error": reason}


def _parse_row(number: int, cells: list[str], columns: dict[str, int], width: int) -> dict:
    def cell(name: str) -> str | None:
        i = columns.get(name)
        return cells[i] if i is not None and i < len(cells) else None

    row = {**_new_row(number), "source": cell("source"), "raw_text": cell("raw_text"),
           "external_id": cell("external_id")}
    if len(cells) > width:
        return _failed(row, f"the row has {len(cells)} cells but the header has {width}; "
                            "a comma inside raw_text probably needs quotes")
    if row["raw_text"] is None:
        return _failed(row, "the row ends before the raw_text column")
    try:
        # The same rules as POST /api/ingest, so the two channels can't disagree.
        valid = IngestRequest(source=(row["source"] or "").strip() or "unknown",
                              raw_text=row["raw_text"])
    except ValidationError as exc:
        error = exc.errors()[0]
        field = ".".join(str(part) for part in error["loc"]) or "row"
        return _failed(row, f"{field}: {error['msg'].removeprefix('Value error, ')}")
    external_id = (row["external_id"] or "").strip() or None
    if external_id and len(external_id) > MAX_EXTERNAL_ID:
        return _failed(row, f"external_id is longer than {MAX_EXTERNAL_ID} characters")
    return {**row, "source": valid.source, "raw_text": valid.raw_text, "external_id": external_id}


def parse_csv(data: bytes) -> list[dict]:
    if len(data) > MAX_BYTES:
        raise CSVError(f"The file is larger than {MAX_BYTES // 1_000_000} MB.")
    if not data.strip():
        raise CSVError("The file is empty.")
    try:
        text = data.decode("utf-8-sig")  # -sig strips the byte-order mark Excel adds
    except UnicodeDecodeError:
        raise CSVError("The file isn't UTF-8 text. In Excel, use Save As → CSV UTF-8.") from None

    reader = csv.reader(io.StringIO(text, newline=""))
    rows: list[dict] = []
    try:
        header = next(reader, None)
        if not header:
            raise CSVError("The file has no header row.")
        names = [name.strip().lower() for name in header]
        missing = [name for name in REQUIRED if name not in names]
        if missing:
            raise CSVError(f"Missing required column(s): {', '.join(missing)}. The header row "
                           "needs source and raw_text; external_id is optional.")
        repeated = sorted({n for n in names if n in REQUIRED + OPTIONAL and names.count(n) > 1})
        if repeated:
            raise CSVError(f"Column(s) appear more than once: {', '.join(repeated)}.")
        columns = {name: names.index(name) for name in REQUIRED + OPTIONAL if name in names}

        for cells in reader:
            if not any(c.strip() for c in cells):
                continue  # blank line
            if len(rows) == MAX_ROWS:
                raise CSVError(f"The file has more than {MAX_ROWS} rows. Each row costs Gemini "
                               f"calls against a shared daily quota, so split it into files of "
                               f"up to {MAX_ROWS} rows.")
            rows.append(_parse_row(len(rows) + 1, cells, columns, len(names)))
    except csv.Error as exc:
        raise CSVError(f"The file couldn't be read as CSV: {exc}.") from None

    if not rows:
        raise CSVError("The file has a header but no rows.")
    return rows


# ---------- running ----------

def _tally(rows: list[dict]) -> tuple[int, int]:
    done = sum(1 for r in rows if r["status"] != "pending")
    failed = sum(1 for r in rows if r["status"] == "failed")
    return done, failed


async def create(session: AsyncSession, client: httpx.AsyncClient,
                 filename: str | None, data: bytes) -> Batch:
    """Check the file, save the batch, start it in the background. Raises CSVError."""
    rows = parse_csv(data)
    processed, failed = _tally(rows)
    record = Batch(filename=(filename or "upload.csv")[:100], total_rows=len(rows),
                   processed=processed, failed=failed, status="running", rows=rows)
    session.add(record)
    await session.commit()
    start(record.id, client)
    return record


def start(batch_id: str, client: httpx.AsyncClient) -> None:
    task = asyncio.create_task(run_batch(batch_id, client))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def run_batch(batch_id: str, client: httpx.AsyncClient) -> None:
    async with SessionLocal() as session:
        record = await session.get(Batch, batch_id)
        if record is None:
            return
        pending = [(i, row) for i, row in enumerate(record.rows) if row["status"] == "pending"]

    await asyncio.gather(*(_process_row(batch_id, i, row, client) for i, row in pending),
                         return_exceptions=True)

    async with _save_lock:
        async with SessionLocal() as session:
            record = await session.get(Batch, batch_id)
            # Left as "running" if a result couldn't be saved, so the next startup resumes it.
            if record is not None and all(r["status"] != "pending" for r in record.rows):
                record.status = "done"
                await session.commit()


async def _process_row(batch_id: str, index: int, row: dict, client: httpx.AsyncClient) -> None:
    async with _slots:
        try:
            async with SessionLocal() as session:  # one session per row: sessions aren't shared
                lead, duplicate = await process_lead(
                    session, client, raw_text=row["raw_text"], source=row["source"],
                    external_id=row["external_id"], batch_id=batch_id, background=True,
                )
                outcome = {"status": "duplicate" if duplicate else "created",
                           "lead_id": lead.id, "lead_status": lead.status, "error": None}
        except Exception as exc:  # one row's failure must never stop the batch
            logger.exception("batch %s row %s failed", batch_id, row["row"])
            outcome = {"status": "failed", "error": f"unexpected error while processing "
                                                    f"({type(exc).__name__}); see the server log"}
    await _save_row(batch_id, index, outcome)


async def _save_row(batch_id: str, index: int, outcome: dict) -> None:
    async with _save_lock:
        async with SessionLocal() as session:
            record = await session.get(Batch, batch_id)
            if record is None:
                return
            rows = list(record.rows)  # a new list, so SQLAlchemy sees the JSONB change
            rows[index] = {**rows[index], **outcome}
            record.rows = rows
            record.processed, record.failed = _tally(rows)
            await session.commit()


async def resume_unfinished(client: httpx.AsyncClient) -> None:
    """On startup: pick up batches a restart interrupted."""
    async with SessionLocal() as session:
        ids = (await session.scalars(select(Batch.id).where(Batch.status == "running"))).all()
    for batch_id in ids:
        logger.warning("resuming batch %s after a restart", batch_id)
        start(batch_id, client)


async def stop_all() -> None:
    """On shutdown: cancel cleanly, so unfinished rows stay pending and resume next time."""
    for task in list(_tasks):
        task.cancel()
    await asyncio.gather(*_tasks, return_exceptions=True)


def summary(record: Batch) -> dict:
    counts = Counter(row["status"] for row in record.rows)
    return {
        "batch_id": record.id,
        "filename": record.filename,
        "status": record.status,
        "created_at": record.created_at,
        "total_rows": record.total_rows,
        "counts": {status: counts.get(status, 0) for status in STATUSES},
        "rows": [{key: row.get(key) for key in ("row", "status", "lead_id", "lead_status", "error")}
                 for row in record.rows],
    }