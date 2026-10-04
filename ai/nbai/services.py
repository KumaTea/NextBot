"""
The models, and the work every route shares: transcription, OCR, and
recognition -- local OCR and a cloud LLM on the same image at once.
"""

import asyncio
import logging
from dataclasses import asdict, dataclass, field
from typing import Awaitable

import numpy as np
from fastapi import HTTPException, UploadFile

from nbai.config import settings
from nbai.lazy import LazyModel
from nbai.media import decode_image, fetch_bytes, fetch_file
from nbai.vision import Reading, Vision


log = logging.getLogger(__name__)


def _load_whisper():
    from nbai.whisper import Whisper
    return Whisper(settings.whisper)


def _load_ocr():
    from nbai.ocr import OCR
    return OCR(settings.ocr)


whisper = LazyModel('whisper', _load_whisper, settings.whisper.idle_unload, settings.whisper.workers)
ocr = LazyModel('ocr', _load_ocr, settings.ocr.idle_unload, settings.ocr.workers)
llm = Vision(settings.llm)


def error_text(e: BaseException) -> str:
    if isinstance(e, HTTPException):
        return str(e.detail)
    return f'{type(e).__name__}: {e}'


# --- speech ------------------------------------------------------------------

async def transcribe(url: str = '', upload: UploadFile | None = None,
                     language: str | None = None, prompt: str | None = None) -> dict:
    # the download happens before a worker is taken, so a slow link does not
    # hold the model up for anyone else
    async with fetch_file(url, upload) as path:
        async with whisper.use() as engine:
            try:
                t = await asyncio.to_thread(engine.transcribe_file, path, language, prompt)
            except ValueError as e:
                raise HTTPException(400, str(e))
            except Exception as e:
                # a failure has to read as a failure: this once came back as
                # 200 with the exception text, which the bot then published
                # as speech
                log.exception('Transcription failed')
                raise HTTPException(500, error_text(e))
    return {**asdict(t), 'device': engine.device}


# --- images ------------------------------------------------------------------

async def load_image(url: str = '', upload: UploadFile | None = None) -> tuple[bytes, np.ndarray]:
    """The file as received, and its pixels. A non-image is a 400."""
    data = await fetch_bytes(url, upload)
    try:
        return data, await asyncio.to_thread(decode_image, data)
    except ValueError as e:
        raise HTTPException(400, str(e))


async def read_page(img: np.ndarray) -> dict:
    async with ocr.use() as engine:
        try:
            page = await asyncio.to_thread(engine.recognize, img)
        except Exception as e:
            log.exception('OCR failed')
            raise HTTPException(500, error_text(e))
    return {**asdict(page), 'model': engine.model, 'device': engine.device}


def combine(llm_text: str | None, ocr_text: str | None) -> str:
    """
    One answer from both halves. Tagged when both have something to say:

        [LLM] A blue book cover, a gold art-deco face over a fairground ...

        [OCR] F. SCOTT FITZGERALD
        THE GREAT GATSBY

    With no text found in the image, the LLM's answer stands as it is.
    """
    llm_text, ocr_text = (llm_text or '').strip(), (ocr_text or '').strip()
    if not ocr_text:
        return llm_text
    if not llm_text:
        return f'[OCR] {ocr_text}'
    return f'[LLM] {llm_text}\n\n[OCR] {ocr_text}'


@dataclass
class Recognition:
    text: str
    pages: list[dict] = field(default_factory=list)
    llm: Reading | None = None
    errors: dict[str, str] = field(default_factory=dict)


async def recognize(images: list[np.ndarray], ask: Awaitable[Reading] | None) -> Recognition:
    """
    PP-OCR over `images` and the LLM call `ask`, at the same time. Each half
    succeeds or fails on its own; this raises only if nothing came back --
    with the LLM's own status when it was the only thing asked.
    """
    async def ocr_all():
        return [await read_page(img) for img in images]

    jobs = {}
    if images:
        jobs['ocr'] = ocr_all()
    if ask is not None:
        jobs['llm'] = ask
    results = dict(zip(jobs, await asyncio.gather(*jobs.values(), return_exceptions=True)))

    out = Recognition('')
    for name, result in results.items():
        if isinstance(result, BaseException):
            if not isinstance(result, HTTPException):
                log.error(f'{name} failed', exc_info=result)
            out.errors[name] = error_text(result)
        elif name == 'ocr':
            out.pages = result
        else:
            out.llm = result

    if not out.pages and out.llm is None:
        if list(results) == ['llm'] and isinstance(results['llm'], HTTPException):
            raise results['llm']
        raise HTTPException(502, out.errors)
    ocr_text = '\n\n'.join(p['text'] for p in out.pages if p['text'])
    if out.llm and len(''.join(ocr_text.split())) < settings.ocr.min_chars_with_llm:
        ocr_text = ''  # noise beside a description; still in out.pages
    out.text = combine(out.llm.text if out.llm else None, ocr_text)
    return out
