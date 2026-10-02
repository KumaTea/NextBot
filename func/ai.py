"""
Client for the AI service on the `ai` box (ai/ in this repo): speech to text,
OCR, and image recognition.

Media goes up as a file rather than as a Bot API link. getFile stops at
20 MB, which a long video passes easily, and the link would hand the bot
token to another machine.
"""

import os
import logging
import tempfile
from typing import Optional

import aiohttp
from bot.session import bot, config


def _endpoint() -> str:
    section = config['ai'] if config.has_section('ai') else {}
    if 'endpoint' in section:
        return section['endpoint'].rstrip('/')
    # an older config.ini named the transcription URL itself
    if 'transcribe' in section:
        return section['transcribe'].rsplit('/transcribe', 1)[0]
    return 'http://10.3.3.6:12001'


AI_API = _endpoint()

# The first request after an idle spell pays for loading the model, and a
# long recording takes a while on top -- hence the generous total. Without
# any timeout at all a dead service left the 👂 message on screen forever.
transcribe_timeout = aiohttp.ClientTimeout(total=1800, connect=10)
# OCR is quick; the LLM half of /cap is whatever the cloud makes it
image_timeout = aiohttp.ClientTimeout(total=180, connect=10)

# what the service accepts
max_media_bytes = 512 * 1024 * 1024
max_image_bytes = 32 * 1024 * 1024


class TooBig(ValueError):
    pass


async def _post(path: str, form: aiohttp.FormData, timeout: aiohttp.ClientTimeout) -> dict:
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(f'{AI_API}{path}', data=form) as resp:
            if resp.status != 200:
                body = await resp.text()
                raise RuntimeError(f'{path} returned {resp.status}: {body[:300]}')
            return await resp.json()


def _check_size(media, limit: int):
    size = getattr(media, 'size', 0) or 0
    if size > limit:
        raise TooBig(f'{size // (1024 * 1024)} MiB')


async def transcribe(media) -> str:
    """The transcript of any audio or video document."""
    _check_size(media, max_media_bytes)
    # not TEMP_DIR: that is /dev/shm, and docker gives a container 64 MB of it
    with tempfile.TemporaryDirectory(prefix='transcribe-') as tmp:
        path = await bot.download_media(media, file=tmp)
        form = aiohttp.FormData()
        with open(path, 'rb') as f:
            form.add_field('file', f, filename=os.path.basename(path))
            result = await _post('/v1/transcribe', form, transcribe_timeout)
    logging.info(f'[ai]\tTranscribed {result.get("duration")}s of {result.get("language")} '
                 f'in {result.get("elapsed")}s on {result.get("device")}')
    return result['text']


async def _image_form(media) -> aiohttp.FormData:
    _check_size(media, max_image_bytes)
    data = await bot.download_media(media, file=bytes)
    form = aiohttp.FormData()
    form.add_field('file', data, filename='image')
    return form


async def ocr(media) -> str:
    """The text in an image, one line per row."""
    result = await _post('/v1/ocr', await _image_form(media), image_timeout)
    return result['text']


async def recognize(media, prompt: Optional[str] = None) -> str:
    """
    An LLM's description and the local OCR text in one, as the service
    combines them: `[LLM] ...` and `[OCR] ...`, or the description alone when
    there is no text. Either half failing still gets the other back.
    """
    form = await _image_form(media)
    if prompt:
        form.add_field('prompt', prompt)
    result = await _post('/v1/ocr/llm', form, image_timeout)
    for half, error in (result.get('errors') or {}).items():
        logging.warning(f'[ai]\tRecognition: {half} failed: {error}')
    return result['text']
