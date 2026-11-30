"""FastAPI HTTP server for Gemini Web CDP bridge."""

from __future__ import annotations

import logging
import secrets
from typing import Literal, Optional

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from bridge.cdp import (
    BridgeError,
    CDPUnavailableError,
    GeminiBrowser,
    GenerationTimeoutError,
    LoginRequiredError,
)
from bridge.config import API_TOKEN, DEFAULT_SEARCH_GOOGLE, DEFAULT_TIMEOUT

logging.basicConfig(
    format="%(asctime)s %(levelname)-8s %(name)s %(message)s",
    level=logging.INFO,
)

app = FastAPI(title="Gemini Web CDP Bridge", version="0.1.0")
browser = GeminiBrowser()


def _check_auth(authorization: Optional[str] = Header(default=None)) -> None:
    if not API_TOKEN:
        return
    expected = f"Bearer {API_TOKEN}"
    if not authorization or not secrets.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


class ChatRequest(BaseModel):
    prompt: str = Field(..., min_length=1)
    model: Literal["auto", "hydrogen", "neon"] = "auto"
    effort: Optional[Literal["low", "medium", "high"]] = None
    conv_id: Optional[str] = None
    search_google: bool = DEFAULT_SEARCH_GOOGLE
    timeout: int = Field(default=DEFAULT_TIMEOUT, ge=15, le=1800)


class ChatResponse(BaseModel):
    conv_id: Optional[str] = None
    url: str
    text: str
    markdown: str
    model: str
    effort: Optional[str] = None
    elapsed: float


@app.get("/health")
async def health() -> dict:
    try:
        return await browser.health()
    except CDPUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/v1/chat", response_model=ChatResponse, dependencies=[Depends(_check_auth)])
async def chat(req: ChatRequest) -> ChatResponse:
    try:
        result = await browser.chat(
            req.prompt,
            model=req.model,
            effort=req.effort,
            conv_id=req.conv_id,
            search_google=req.search_google,
            timeout=req.timeout,
        )
        return ChatResponse(**result)
    except (LoginRequiredError, CDPUnavailableError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except GenerationTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except BridgeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
