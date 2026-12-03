"""FastAPI application: serves both the dashboard and the JSON API."""


# dependencies
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse

from app import models  # noqa: F401 -- import registers the tables on Base.metadata
from app.db import Base, engine
from app.routers import api, ui 
from app.services import batches

import logging
from sqlalchemy import text

logger = logging.getLogger(__name__)
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Create tables on startup; open one shared HTTP client; close both on shutdown.

    create_all rather than Alembic: there is no existing data to migrate and
    no second environment to keep in step. A schema change means recreating
    the table by hand -- noted in DECISIONS.md as the first thing to harden.
    """
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # One client for every outbound call (Gemini, website checks, webhooks),
    # so they share connection pooling and timeout conventions. Redirects are
    # not followed automatically: the SSRF guard has to check every hop.
    app.state.http = httpx.AsyncClient(follow_redirects=False)
    await batches.resume_unfinished(app.state.http)
    yield
    await batches.stop_all()
    await app.state.http.aclose()
    await engine.dispose()


app = FastAPI(title="Lead Intake & Triage", version="0.2.0", lifespan=lifespan)
app.include_router(api.router)
app.include_router(ui.router)


@app.exception_handler(RequestValidationError)
async def validation_error_as_400(request: Request, exc: RequestValidationError):
    """The spec requires 400, not FastAPI's default 422, for bad API input."""
    if not request.url.path.startswith("/api/"):
        return await request_validation_exception_handler(request, exc)
    problems = []
    for err in exc.errors():
        if err["type"] == "json_invalid":
            problems.append({"field": "body", "message": "Request body is not valid JSON."})
            continue
        field = ".".join(str(p) for p in err["loc"] if p != "body") or "body"
        problems.append({"field": field, "message": err["msg"].removeprefix("Value error, ")})
    return JSONResponse(status_code=400, content={"error": "invalid_request", "detail": problems})



@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    """Anything the code didn't anticipate. API callers still get JSON they can
    parse instead of a plain-text page; the traceback goes to the server log."""
    logger.exception("unhandled error on %s %s", request.method, request.url.path)
    if request.url.path.startswith("/api/"):
        return JSONResponse(status_code=500, content={"errors": [{
            "field": None,
            "message": "Something went wrong on our side; the error was logged. Please try again.",
        }]})
    return PlainTextResponse("Something went wrong on our side; the error was logged.", status_code=500)

@app.get("/health")
async def health() -> dict[str, str]:
    """Shallow liveness check. Deliberately does not touch the database:
    Render polls this after each deploy, and a brief database blip should not
    make it restart a web process that is fine."""
    return {"status": "ok"}



@app.get("/health/db")
async def health_db():
    """Checks the database too. The uptime pinger hits this, so Render stays
    awake and a broken database shows up in the pinger's history.
    Render's own health check stays on /health, so a database blip
    doesn't make Render restart the app."""
    try:
        async with engine.connect() as conn:
            await conn.execute(text("select 1"))
    except Exception as exc:
        logger.warning("database health check failed: %s", exc)
        return JSONResponse(status_code=503, content={"status": "error", "database": "unreachable"})
    return {"status": "ok", "database": "ok"}