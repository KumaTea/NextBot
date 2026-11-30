"""Streaming chat completion with per-model rate limiting and failover cascade."""

from __future__ import annotations

import asyncio
import logging
from typing import AsyncGenerator, Literal, Optional

import openai
from bot.session import config, gpt
from gpt.limits import RateLimitExceeded, RateLimiter, load_model_chain


_models, _user_cooldown = load_model_chain(config)
rate_limiter = RateLimiter(_models, user_cooldown=_user_cooldown)

# Per-chunk idle timeout once streaming has already started.
chunk_timeout = 90.0

ChunkKind = Literal['content', 'reasoning']


class _ThinkSplitter:
    """Separate inline `<think>...</think>` tags from normal content if emitted.

    Gemini's OpenAI-compatible API controls thinking via `reasoning_effort` and
    does not emit `<think>` tags, but local or alternative models (e.g. Ollama
    DeepSeek-R1 / Qwen3) still can. This handles them cleanly without leaking
    partial tag prefixes across chunk boundaries.
    """

    OPEN_TAG = '<think>'
    CLOSE_TAG = '</think>'

    def __init__(self):
        self._in_think = False
        self._buf = ''

    def feed(self, text: str) -> list[tuple[ChunkKind, str]]:
        self._buf += text
        out: list[tuple[ChunkKind, str]] = []
        while self._buf:
            tag = self.CLOSE_TAG if self._in_think else self.OPEN_TAG
            kind: ChunkKind = 'reasoning' if self._in_think else 'content'
            idx = self._buf.find(tag)
            if idx != -1:
                if idx > 0:
                    out.append((kind, self._buf[:idx]))
                self._buf = self._buf[idx + len(tag):]
                self._in_think = not self._in_think
                continue

            # Hold back any trailing prefix that could still complete `tag`.
            keep = 0
            max_prefix = min(len(tag) - 1, len(self._buf))
            for n in range(max_prefix, 0, -1):
                if self._buf.endswith(tag[:n]):
                    keep = n
                    break
            emit_len = len(self._buf) - keep
            if emit_len > 0:
                out.append((kind, self._buf[:emit_len]))
                self._buf = self._buf[emit_len:]
            break
        return out

    def flush(self) -> list[tuple[ChunkKind, str]]:
        if not self._buf:
            return []
        kind: ChunkKind = 'reasoning' if self._in_think else 'content'
        text = self._buf
        self._buf = ''
        return [(kind, text)]


def _extract_retry_after(error: Exception) -> Optional[float]:
    response = getattr(error, 'response', None)
    headers = getattr(response, 'headers', None) if response is not None else None
    if not headers:
        return None
    raw = headers.get('retry-after')
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _is_retryable_failover(error: Exception) -> tuple[bool, Optional[int], bool, bool]:
    """Return (should_failover, status_code, is_timeout, is_connection_error)."""
    if isinstance(error, (asyncio.TimeoutError, TimeoutError, openai.APITimeoutError)):
        return True, None, True, False
    if isinstance(error, openai.APIConnectionError):
        return True, None, False, True
    if isinstance(error, openai.RateLimitError):
        return True, 429, False, False
    if isinstance(error, openai.APIStatusError):
        code = error.status_code
        return code in (429, 500, 502, 503, 504), code, False, False
    return False, None, False, False


async def _stream_single_model(
    messages: list[dict],
    model: str,
    reasoning_effort: Optional[str],
    first_token_timeout: float,
) -> AsyncGenerator[tuple[ChunkKind, str], None]:
    kwargs: dict = {
        'model': model,
        'messages': messages,
        'stream': True,
        'timeout': chunk_timeout,
    }
    if reasoning_effort:
        kwargs['reasoning_effort'] = reasoning_effort

    stream = await asyncio.wait_for(
        gpt.chat.completions.create(**kwargs),
        timeout=first_token_timeout,
    )

    splitter = _ThinkSplitter()
    got_any_output = False
    iterator = stream.__aiter__()
    try:
        while True:
            wait_limit = chunk_timeout if got_any_output else first_token_timeout
            try:
                chunk = await asyncio.wait_for(iterator.__anext__(), timeout=wait_limit)
            except StopAsyncIteration:
                break

            if not chunk.choices:
                continue
            delta = chunk.choices[0].delta

            reasoning = getattr(delta, 'reasoning_content', None) or getattr(delta, 'reasoning', None)
            if reasoning:
                got_any_output = True
                yield 'reasoning', reasoning

            content = delta.content
            if content:
                for kind, piece in splitter.feed(content):
                    if piece:
                        got_any_output = True
                        yield kind, piece

        for kind, piece in splitter.flush():
            if piece:
                got_any_output = True
                yield kind, piece
    finally:
        close = getattr(stream, 'close', None)
        if close is not None:
            try:
                await close()
            except Exception:
                pass


async def stream_chat(
    messages: list[dict],
    *,
    user_id: Optional[int] = None,
    is_admin: bool = False,
) -> AsyncGenerator[tuple[ChunkKind, str], None]:
    """Stream `(kind, piece)` pairs across the configured model cascade.

    Fails over transparently to the next model when the primary hits its local
    quota or fails before producing any output.
    """
    tried: set[str] = set()
    last_error: Optional[Exception] = None

    while True:
        try:
            spec = await rate_limiter.acquire(
                user_id, is_admin=is_admin, exclude=tried
            )
        except RateLimitExceeded:
            if last_error is not None and tried:
                # Primary failed upstream and no fallback had remaining quota.
                raise
            raise

        tried.add(spec.name)
        yielded = False
        logging.info(f'[gpt]\tUsing model {spec.name} (effort={spec.reasoning_effort})')

        try:
            async for kind, piece in _stream_single_model(
                messages,
                model=spec.name,
                reasoning_effort=spec.reasoning_effort,
                first_token_timeout=spec.first_token_timeout,
            ):
                yielded = True
                yield kind, piece

            if yielded:
                return

            # Empty completion with zero tokens: treat as transient failure and try fallback.
            last_error = RuntimeError(f'{spec.name} returned empty response')
            logging.warning(f'[gpt]\t{spec.name} returned empty response, trying fallback')
            await rate_limiter.report_upstream_error(spec.name, is_timeout=True)
            if len(tried) >= len(rate_limiter.models):
                raise last_error
        except Exception as e:
            if yielded:
                # Already streamed partial output to Telegram; do not switch models mid-reply.
                raise

            should_failover, status_code, is_timeout, is_conn = _is_retryable_failover(e)
            if not should_failover:
                raise

            last_error = e
            await rate_limiter.report_upstream_error(
                spec.name,
                status_code=status_code,
                message=str(e),
                retry_after=_extract_retry_after(e),
                is_timeout=is_timeout,
                is_connection_error=is_conn,
            )
            logging.warning(
                f'[gpt]\t{spec.name} failed ({type(e).__name__}), attempting next model'
            )
            # If no more models remain in the cascade, surface the upstream error directly.
            if len(tried) >= len(rate_limiter.models):
                raise
