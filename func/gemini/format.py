"""Telegram HTML formatting and collapsible-quote wrapping for Gemini outputs."""

from __future__ import annotations

import html
import re
from typing import Optional

from func.chat.format import markdown_to_html, split_message


_QUOTE_BLOCK_RE = re.compile(
    r'<blockquote(?:\s+expandable)?>(.*?)</blockquote>',
    re.DOTALL | re.IGNORECASE,
)


def _flatten_blockquotes(html_text: str) -> str:
    """Replace inner blockquotes with `▎ ` lines before wrapping in `<blockquote expandable>`."""
    def _sub(match: re.Match) -> str:
        inner = match.group(1).strip('\n')
        lines = inner.splitlines() or ['']
        return '\n'.join(f'▎ {ln}' if ln else '▎' for ln in lines)

    return _QUOTE_BLOCK_RE.sub(_sub, html_text)


def format_gemini_chunks(
    markdown_text: str,
    *,
    collapse_chars: int = 1000,
    split_limit: int = 3400,
) -> list[tuple[str, Optional[str]]]:
    """Render Markdown into Telegram HTML chunks, collapsing long responses in a quote block.

    Returns a list of `(body, parse_mode)` tuples ready for Telethon send/edit.
    """
    cleaned = (markdown_text or '').strip()
    if not cleaned:
        return [('（空回复）', None)]

    should_collapse = len(cleaned) > collapse_chars
    chunks = split_message(cleaned, limit=split_limit)
    out: list[tuple[str, Optional[str]]] = []

    for chunk in chunks:
        rendered = markdown_to_html(chunk)
        if should_collapse:
            inner = _flatten_blockquotes(rendered)
            wrapped = f'<blockquote expandable>{inner}</blockquote>'
            if len(wrapped) <= 4096:
                out.append((wrapped, 'html'))
                continue
            escaped_wrapped = f'<blockquote expandable>{html.escape(chunk[:3900])}</blockquote>'
            if len(escaped_wrapped) <= 4096:
                out.append((escaped_wrapped, 'html'))
                continue
        elif rendered and len(rendered) <= 4096:
            out.append((rendered, 'html'))
            continue

        out.append((chunk[:4096], None))

    return out
