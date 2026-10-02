"""
Multimodal LLMs behind OpenAI-compatible APIs.

The endpoints are configured on this side (config.toml, [[llm]]), keys
included; a request only names a provider or a model. Images always travel
inline as data URLs, never as links: a Telegram file link carries the bot
token, and must not be handed to a third party to fetch.
"""

import asyncio
import base64
import fnmatch
import logging
import time
from dataclasses import dataclass

import cv2
import numpy as np
import openai
from fastapi import HTTPException

from nbai.config import LLMProvider


log = logging.getLogger(__name__)

# Past these the image is scaled down and re-encoded; vision models tile or
# downsample anyway, so the extra pixels only cost upload time and tokens.
MAX_SIDE = 3072
MAX_INLINE = 8 * 1024 * 1024

# what an OpenAI-style request may carry through to the upstream
PARAMS = ('max_tokens', 'max_completion_tokens', 'temperature', 'top_p', 'stop', 'seed',
          'presence_penalty', 'frequency_penalty', 'reasoning_effort')


@dataclass
class Reading:
    text: str
    provider: str
    model: str
    elapsed: float
    usage: dict | None = None
    finish_reason: str | None = None


def _sniff(data: bytes) -> str | None:
    """The formats every vision endpoint takes as-is."""
    if data.startswith(b'\xff\xd8\xff'):
        return 'image/jpeg'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'image/png'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return 'image/webp'
    return None


def data_url(data: bytes, img: np.ndarray) -> str:
    """
    The image as a data URL: the original bytes when they will do, else the
    decoded pixels re-encoded -- GIFs included, as their first frame, since
    not every provider takes an animated one.
    """
    mime = _sniff(data)
    if mime and len(data) <= MAX_INLINE and max(img.shape[:2]) <= MAX_SIDE:
        return f'data:{mime};base64,{base64.b64encode(data).decode()}'
    if max(img.shape[:2]) > MAX_SIDE:
        scale = MAX_SIDE / max(img.shape[:2])
        img = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode('.jpg', img, [cv2.IMWRITE_JPEG_QUALITY, 95])
    return f'data:image/jpeg;base64,{base64.b64encode(buf.tobytes()).decode()}'


def upstream_error(e: Exception) -> HTTPException:
    """An upstream failure as what this service answers: its status where it gave one."""
    if isinstance(e, openai.APIStatusError):
        return HTTPException(e.status_code, f'upstream: {e.message}')
    if isinstance(e, openai.APITimeoutError):
        return HTTPException(504, 'upstream timed out')
    if isinstance(e, openai.APIConnectionError):
        return HTTPException(502, f'upstream unreachable: {e}')
    return HTTPException(502, f'upstream: {type(e).__name__}: {e}')


class Vision:
    def __init__(self, providers: list[LLMProvider]):
        self.providers = {p.name: p for p in providers}
        self.default = providers[0].name if providers else None
        self._clients = {
            p.name: openai.AsyncOpenAI(
                base_url=p.base_url,
                # the SDK refuses an empty key; local servers ignore it anyway
                api_key=p.api_key or 'none',
                timeout=p.timeout,
                max_retries=1,
            )
            for p in providers
        }

    def names(self) -> list[str]:
        return list(self.providers)

    def resolve(self, model: str | None) -> tuple[LLMProvider, str]:
        """
        (provider, upstream model) for what a request asked for. A provider's
        name picks it and its configured model. Any other name goes upstream
        as it is -- to the provider whose `model` or `models` patterns claim
        it, else the first -- so clients keep the model names they use, the
        upstream's own aliases included.
        """
        if not self.providers:
            raise HTTPException(503, 'no LLM is configured ([[llm]] in config.toml)')
        if not model:
            p = self.providers[self.default]
            return p, p.model
        model = model.removeprefix('models/')  # Gemini clients prefix it
        if model in self.providers:
            p = self.providers[model]
            return p, p.model
        for p in self.providers.values():
            if model == p.model or any(fnmatch.fnmatchcase(model, pat) for pat in p.models):
                return p, model
        return self.providers[self.default], model

    async def upstream_models(self) -> list[str]:
        """
        What the upstreams list, live: every id that resolve() would send back
        to the provider that listed it, so whatever is listed also works. A
        provider that will not answer is left out rather than failing the list.
        """
        async def listed(name: str) -> list[str]:
            try:
                page = await self._clients[name].models.list(timeout=10)
            except Exception as e:  # noqa
                log.warning(f'{name}: could not list models: {type(e).__name__}: {e}')
                return []
            return [m.id for m in page.data if self.resolve(m.id)[0].name == name]

        ids = []
        for found in await asyncio.gather(*(listed(n) for n in self.providers)):
            ids += [i for i in found if i not in ids]
        return ids

    async def complete(self, messages: list, model: str | None = None, **params) -> Reading:
        """One chat completion, OpenAI-style messages in. Raises HTTPException."""
        p, name = self.resolve(model)
        params = {k: v for k, v in params.items() if k in PARAMS and v is not None}
        t = time.perf_counter()
        try:
            resp = await self._clients[p.name].chat.completions.create(
                model=name, messages=messages, extra_body=p.extra_body or None, **params)
        except Exception as e:
            raise upstream_error(e) from e
        elapsed = time.perf_counter() - t
        choice = resp.choices[0] if resp.choices else None
        text = (choice.message.content or '').strip() if choice else ''
        usage = resp.usage.model_dump(exclude_none=True) if resp.usage else None
        log.info(f'{p.name} ({name}) answered {len(text)} chars in {elapsed:.1f}s')
        return Reading(text, p.name, name, round(elapsed, 3), usage, choice.finish_reason if choice else None)

    async def read(self, data: bytes, img: np.ndarray,
                   provider: str | None = None, prompt: str | None = None) -> Reading:
        """One image and a prompt -- the provider's own unless one is given."""
        p, _ = self.resolve(provider)
        url = await asyncio.to_thread(data_url, data, img)
        content = [
            {'type': 'text', 'text': prompt or p.prompt},
            {'type': 'image_url', 'image_url': {'url': url}},
        ]
        return await self.complete([{'role': 'user', 'content': content}], p.name)
