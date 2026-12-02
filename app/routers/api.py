"""JSON API. POST /api/ingest is the public webhook """

import math

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_session
from app.schemas import IngestRequest, IngestResponse
from app.services.pipeline import process_lead, to_response
from app.services.ratelimit import SlidingWindowLimiter

router = APIRouter(prefix="/api", tags=["api"])

# One limit for the whole endpoint. 10 a minute leaves room inside Gemini's
# free-tier 15 a minute for CSV batches and retries and mentioned in DECISIONS.md
ingest_limiter = SlidingWindowLimiter(limit=10, window_seconds=60)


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
            content={
                "error": "rate_limited",
                "detail": f"Limit is {ingest_limiter.limit} requests a minute; retry in {seconds} s.",
            },
            headers={"Retry-After": str(seconds)},
        )
    lead, duplicate = await process_lead(
        session, request.app.state.http, raw_text=payload.raw_text, source=payload.source
    )
    if duplicate:
        response.status_code = 200
    return to_response(lead, duplicate)