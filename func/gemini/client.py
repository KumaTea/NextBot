"""Async HTTP client for the desk.lan Gemini CDP bridge."""

from __future__ import annotations

from typing import Optional

import aiohttp

from bot.session import get_http_session
from func.gemini.config import BRIDGE_ENDPOINT, BRIDGE_TIMEOUT, BRIDGE_TOKEN


async def bridge_chat(
    prompt: str,
    *,
    model: str = 'auto',
    effort: Optional[str] = None,
    conv_id: Optional[str] = None,
) -> dict:
    """Send a chat turn to the Gemini browser bridge and return its JSON payload."""
    session = get_http_session()
    headers = {}
    if BRIDGE_TOKEN:
        headers['Authorization'] = f'Bearer {BRIDGE_TOKEN}'

    payload = {
        'prompt': prompt,
        'model': model,
        'effort': effort,
        'conv_id': conv_id,
        'timeout': BRIDGE_TIMEOUT,
    }
    timeout = aiohttp.ClientTimeout(total=BRIDGE_TIMEOUT + 60, connect=10)
    url = f'{BRIDGE_ENDPOINT}/v1/chat'

    async with session.post(url, json=payload, headers=headers, timeout=timeout) as resp:
        if resp.status != 200:
            detail = ''
            try:
                err_json = await resp.json()
                if isinstance(err_json, dict):
                    detail = str(err_json.get('detail') or '')
            except Exception:
                pass
            if not detail:
                detail = (await resp.text())[:300]
            raise RuntimeError(f'HTTP {resp.status}: {detail}')
        return await resp.json()
