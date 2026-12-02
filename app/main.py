"""
FASTAPI application: serves both the dashboard and the JSON API.
"""

#dependencies
from contextlib import asynccontextmanager
from fastapi import FastAPI
from pydantic import BaseModel, Field
from app import models
from app.db import Base, engine

@asynccontextmanager
async def lifespan(app: FastAPI):
    # create tables on startup, dispose the connection pool on shutdown
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield
    await engine.dispose()

app = FastAPI(title="Lead Intake and Triage", version="0.1.0", lifespan=lifespan)

@app.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok"}


# temporary scaffolding, removed once /api/ingest exists

class EchoRequest(BaseModel):
    raw_text: str = Field(min_length=1, max_length=20_000)
    source: str | None = None


class EchoResponse(BaseModel):
    received_chars: int
    source: str | None


@app.post("/echo", response_model=EchoResponse)
async def echo(payload: EchoRequest) -> EchoResponse:
    return EchoResponse(received_chars=len(payload.raw_text), source=payload.source)


