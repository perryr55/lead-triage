"""JSON API. POST /api/ingest is the public webhook """

# dependencies

import math

from fastapi import APIRouter, Depends, Request, Response, UploadFile, File
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.schemas import IngestRequest, IngestResponse
from app.services.pipeline import process_lead, to_response
from app.services.ratelimit import ingest_limiter

from app.models import Batch
from app.services import batches

router = APIRouter(prefix="/api", tags=["api"])


@router.post(
    "/ingest",
    response_model=IngestResponse,
    status_code=201,
    responses={
        200: {"model": IngestResponse, "description": "Duplicate: the existing lead is returned"},
        400: {"description": "raw_text missing, empty, or not a string"},
        429: {"description": "Rate limit exceeded; see the Retry-After header"},
    },
)
async def ingest(
    payload: IngestRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
):
    wait = ingest_limiter.check()
    if wait is not None:
        seconds = math.ceil(wait)
        return JSONResponse(
            status_code=429,
            content={"errors": [{
                "field": None,
                "message": f"Limit is {ingest_limiter.limit} requests a minute; retry in {seconds} s.",
            }]},
            headers={"Retry-After": str(seconds)},
        )
    lead, duplicate = await process_lead(
        session, request.app.state.http, raw_text=payload.raw_text, source=payload.source
    )
    if duplicate:
        response.status_code = 200
    return to_response(lead, duplicate)



@router.post("/batches", status_code=202)
async def upload_batch(request: Request, file: UploadFile = File(...),
                       session: AsyncSession = Depends(get_session)):
    data = await file.read(batches.MAX_BYTES + 1)  # never read more than the limit
    try:
        record = await batches.create(session, request.app.state.http, file.filename, data)
    except batches.CSVError as exc:
        return JSONResponse(status_code=400, content={"errors": [{"field": "file", "message": str(exc)}]})
    return {
        "batch_id": record.id,
        "status": record.status,
        "total_rows": record.total_rows,
        "status_url": f"/api/batches/{record.id}",
        "page_url": f"/batches/{record.id}",
    }


@router.get("/batches/{batch_id}")
async def batch_status(batch_id: str, session: AsyncSession = Depends(get_session)):
    record = await session.get(Batch, batch_id)
    if record is None:
        return JSONResponse(status_code=404, content={"errors": [{"field": "batch_id", "message": "No batch with that id."}]})
    return batches.summary(record)