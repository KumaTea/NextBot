"""Markdown -> Telegram HTML rendering and safe message splitting.

Telethon 1.44+ natively parses Telegram HTML including `<blockquote expandable>`
into `MessageEntityBlockquote(collapsed=True)`. Converting LLM Markdown to
Telegram HTML avoids broken entities from stray underscores/asterisks and
replaces the legacy ```` ```think ```` fence workaround.
"""

from __future__ import annotations

import re
import html


# Telegram's hard limit is 4096 UTF-16 code units; keep headroom for HTML tags
# and multi-byte emoji.
DEFAULT_SPLIT_LIMIT = 3800

_SPLIT_SEPS = ('\n\n', '\n', '。', '. ', '！', '？', ' ')

_FENCED_CODE_RE = re.compile(r'```([^\n`]*)\n([\s\S]*?)```')
_INLINE_CODE_RE = re.compile(r'`([^`\n]+)`')
_LINK_RE = re.compile(r'\[([^\[\]\n]+)\]\(((?:https?|tg)://[^\s)]+)\)')
_BOLD_RE = re.compile(r'\*\*(?=\S)(.+?)(?<=\S)\*\*|__(?=\S)(.+?)(?<=\S)__', re.DOTALL)
_STRIKE_RE = re.compile(r'~~(?=\S)(.+?)(?<=\S)~~', re.DOTALL)
_ITALIC_RE = re.compile(r'(?<!\*)\*(?=\S)([^*\n]+?)(?<=\S)\*(?!\*)')
_HEADING_RE = re.compile(r'^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$')


def _format_inline(escaped_text: str) -> str:
    """Apply inline Markdown formatting to already HTML-escaped text."""
    # Protect link hrefs so bold/italic regexes never alter URLs.
    link_slots: list[str] = []

    def _stash_link(m: re.Match) -> str:
        label = m.group(1)
        url = m.group(2)
        idx = len(link_slots)
        link_slots.append(f'<a href="{url}">{label}</a>')
        return f'\x00L{idx}\x00'

    text = _LINK_RE.sub(_stash_link, escaped_text)
    text = _BOLD_RE.sub(lambda m: f'<b>{m.group(1) or m.group(2)}</b>', text)
    text = _STRIKE_RE.sub(r'<s>\1</s>', text)
    text = _ITALIC_RE.sub(r'<i>\1</i>', text)

    for idx, rendered in enumerate(link_slots):
        text = text.replace(f'\x00L{idx}\x00', rendered)
    return text


def _format_blocks(escaped_text: str) -> str:
    """Convert line-oriented Markdown (headings, blockquotes) into Telegram HTML."""
    lines = escaped_text.split('\n')
    out: list[str] = []
    quote_buf: list[str] = []

    def flush_quote():
        if quote_buf:
            inner = '\n'.join(_format_inline(line) for line in quote_buf)
            out.append(f'<blockquote>{inner}</blockquote>')
            quote_buf.clear()

    for line in lines:
        if line.startswith('&gt; ') or line == '&gt;':
            quote_buf.append(line[5:] if line.startswith('&gt; ') else '')
            continue
        flush_quote()

        heading = _HEADING_RE.match(line)
        if heading:
            out.append(f'<b>{_format_inline(heading.group(1))}</b>')
        else:
            out.append(_format_inline(line))

    flush_quote()
    return '\n'.join(out)


def markdown_to_html(text: str, reasoning: str = '') -> str:
    """Render LLM Markdown (and optional reasoning) into Telegram HTML."""
    parts: list[str] = []
    reasoning = (reasoning or '').strip()
    if reasoning:
        # Telegram's native collapsible blockquote for thinking/reasoning chains.
        parts.append(f'<blockquote expandable>{html.escape(reasoning)}</blockquote>')

    body = (text or '').strip()
    if body:
        code_slots: list[str] = []

        def _stash_fenced(m: re.Match) -> str:
            lang = re.sub(r'[^A-Za-z0-9_+-]', '', (m.group(1) or '').strip())
            code = html.escape(m.group(2).rstrip('\n'))
            idx = len(code_slots)
            if lang:
                code_slots.append(f'<pre><code class="language-{lang}">{code}</code></pre>')
            else:
                code_slots.append(f'<pre>{code}</pre>')
            return f'\x00C{idx}\x00'

        def _stash_inline(m: re.Match) -> str:
            code = html.escape(m.group(1))
            idx = len(code_slots)
            code_slots.append(f'<code>{code}</code>')
            return f'\x00C{idx}\x00'

        staged = _FENCED_CODE_RE.sub(_stash_fenced, body)
        staged = _INLINE_CODE_RE.sub(_stash_inline, staged)
        escaped = html.escape(staged)
        rendered = _format_blocks(escaped)

        for idx, snippet in enumerate(code_slots):
            rendered = rendered.replace(f'\x00C{idx}\x00', snippet)
        parts.append(rendered)

    return '\n\n'.join(parts)


def _open_fence_lang(text: str) -> str | None:
    """If `text` ends inside an unclosed triple-backtick fence, return its language tag."""
    lang: str | None = None
    for m in re.finditer(r'```([^\n`]*)', text):
        if lang is None:
            lang = m.group(1).strip()
        else:
            lang = None
    return lang


def split_message(text: str, limit: int = DEFAULT_SPLIT_LIMIT) -> list[str]:
    """Split an over-long message on natural boundaries while keeping code fences balanced."""
    text = (text or '').strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = limit
        for sep in _SPLIT_SEPS:
            idx = window.rfind(sep)
            if idx > limit // 2:
                cut = idx + len(sep)
                break

        head = remaining[:cut].rstrip()
        tail = remaining[cut:].lstrip()

        open_lang = _open_fence_lang(head)
        if open_lang is not None:
            head = head + '\n```'
            tail = f'```{open_lang}\n' + tail

        if head:
            chunks.append(head)
        remaining = tail

    if remaining:
        chunks.append(remaining)
    return chunks
