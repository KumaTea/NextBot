"""
NextBot's AI service: speech to text and OCR over HTTP.

    uv run python -m nbai

One process serves everything. Each model loads on its first request and is
dropped again after `idle_unload` seconds without one, so between uses this
costs what the web server costs. Interactive API docs are at /docs.

The routes here are the service's own; nbai.compat serves the same work in
OpenAI's, Anthropic's and Gemini's API shapes.
"""

import asyncio
import logging
import secrets
from contextlib import asynccontextmanager
from dataclasses import asdict

from fastapi import APIRouter, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

from nbai import __version__, compat, services
from nbai.config import settings
from nbai.lazy import LoadError


# A handler of our own rather than the root logger's: importing onnxocr runs
# logging.basicConfig(level=WARNING, force=True), which would otherwise
# silence everything here from the first OCR request on.
log = logging.getLogger('nbai')
_handler = logging.StreamHandler()
_handler.setFormatter(logging.Formatter(
    '%(asctime)s.%(msecs)03d %(levelname)-8s %(name)s: %(message)s', datefmt='%m-%d %H:%M:%S'))
log.addHandler(_handler)
log.setLevel(logging.INFO)
log.propagate = False


@asynccontextmanager
async def lifespan(_):
    reapers = [asyncio.create_task(m.reap_forever()) for m in (services.whisper, services.ocr)]
    log.info(f'LLM providers: {services.llm.names() or "none"}')
    try:
        yield
    finally:
        for task in reapers:
            task.cancel()


def check_token(request: Request):
    """
    Bearer token, or whichever header the client's own SDK puts a key in --
    so a client that switched over by base URL alone still authenticates.
    """
    if not settings.api_token:
        return
    auth = request.headers.get('authorization', '')
    bearer = auth[7:] if auth.lower().startswith('bearer ') else ''
    given = (bearer
             or request.headers.get('x-api-key')
             or request.headers.get('x-goog-api-key')
             or request.query_params.get('key')
             or '')
    if not secrets.compare_digest(given, settings.api_token):
        raise HTTPException(401, 'missing or wrong API key')


app = FastAPI(title='NextBot AI', version=__version__, lifespan=lifespan)
api = APIRouter(dependencies=[Depends(check_token)])


@app.exception_handler(LoadError)
async def model_unavailable(_, e: LoadError):
    return JSONResponse({'detail': str(e)}, status_code=503)


# --- models ------------------------------------------------------------------

class Transcript(BaseModel):
    text: str
    language: str | None
    duration: float  # seconds of audio
    elapsed: float  # seconds of inference
    device: str


class Line(BaseModel):
    text: str
    score: float
    box: list[list[int]]


class Page(BaseModel):
    text: str
    lines: list[Line]
    width: int
    height: int
    elapsed: float
    model: str
    device: str


class Reading(BaseModel):
    text: str
    provider: str
    model: str
    elapsed: float
    usage: dict | None = None


class Both(BaseModel):
    """`text` is both halves in one; either half may be missing, and `errors` says why."""
    text: str
    ocr: Page | None = None
    llm: Reading | None = None
    errors: dict[str, str] = {}


def _one_source(file: UploadFile | None, url: str | None):
    if (file is None) == (not url):
        raise HTTPException(400, 'send exactly one of `file` or `url`')


# --- routes ------------------------------------------------------------------

@app.get('/health')
async def health():
    return {
        'status': 'ok',
        'version': __version__,
        'whisper': services.whisper.status(),
        'ocr': services.ocr.status(),
        'llm': services.llm.names(),
    }


# what the old frontend answered; kept for anything still polling it
app.add_api_route('/getStatus', health, methods=['GET'], include_in_schema=False)


@api.get('/transcribe', response_class=PlainTextResponse)
async def transcribe_legacy(url: str):
    """The bot's original call: a URL in, the bare transcript out."""
    return (await services.transcribe(url))['text']


@api.post('/v1/transcribe', response_model=Transcript)
async def transcribe(
    file: UploadFile | None = File(None),
    url: str | None = Form(None),
    language: str | None = Form(None, description='ISO 639-1; detected if not given'),
    prompt: str | None = Form(None, description='vocabulary or style hint'),
):
    """Speech to text, from an uploaded file or a URL. Any audio or video container."""
    _one_source(file, url)
    return await services.transcribe(url or '', file, language, prompt)


@api.post('/v1/ocr', response_model=Page)
async def ocr_image(file: UploadFile | None = File(None), url: str | None = Form(None)):
    """Text in an image, by PP-OCR. `text` has one line per visual row."""
    _one_source(file, url)
    _, img = await services.load_image(url or '', file)
    return await services.read_page(img)


@api.post('/v1/ocr/llm', response_model=Both)
async def ocr_with_llm(
    file: UploadFile | None = File(None),
    url: str | None = Form(None),
    provider: str | None = Form(None, description='an [[llm]] name from the config; the first by default'),
    prompt: str | None = Form(None, description="replaces the provider's prompt"),
):
    """
    PP-OCR and a multimodal LLM on the same image, at the same time.

    `text` is `[LLM] <description>\\n\\n[OCR] <text found>`, or the LLM's answer
    alone when the image holds no text. Each half succeeds or fails on its
    own; the response is 200 if either one produced something.
    """
    if not services.llm.providers:
        raise HTTPException(503, 'no LLM is configured ([[llm]] in config.toml)')
    if provider and provider not in services.llm.providers:
        raise HTTPException(400, f'unknown provider {provider!r}; have {services.llm.names()}')
    _one_source(file, url)
    data, img = await services.load_image(url or '', file)
    r = await services.recognize([img], services.llm.read(data, img, provider, prompt))
    return Both(
        text=r.text,
        ocr=r.pages[0] if r.pages else None,
        llm=Reading(**asdict(r.llm)) if r.llm else None,
        errors=r.errors,
    )


app.include_router(api)
app.include_router(compat.router, dependencies=[Depends(check_token)])
