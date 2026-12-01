from fastapi import FastAPI
from pydantic import BaseModel, Field

app = FastAPI(title = "Lead Intake & Triage", version = "0.1.0")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}

class EchoRequest(BaseModel):
    raw_text: str = Field(min_length=1, max_length=20000)
    source: str | None = None

class EchoResponse(BaseModel):
    received_chars: int 
    source: str | None = None 


@app.post("/echo", response_model=EchoResponse)
async def echo(payload: EchoRequest) -> EchoResponse:
    return EchoResponse(
        received_chars=len(payload.raw_text),
        source=payload.source
    )
