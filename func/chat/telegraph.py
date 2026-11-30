"""Telegraph (telegra.ph) Instant View publishing for AI responses.

Used when an AI response contains images/photos or as a fallback when Telegram
Rich Messages exceed limits or fail. Uses the shared aiohttp session and caches
the Telegraph account token on disk under `data/telegraph/account.json`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any, Optional

import aiohttp

from bot.session import config, get_http_session
from common.data import telegraph_account_file, telegraph_data_dir


TELEGRAPH_API = 'https://api.telegra.ph'
TELEGRAPH_TIMEOUT = 15
# Telegraph enforces a 64 KB limit on serialized `content` JSON.
TELEGRAPH_MAX_CONTENT_BYTES = 60_000

_DEFAULT_SHORT_NAME = 'NextBot'
_DEFAULT_AUTHOR_NAME = 'NextBot'
_DEFAULT_AUTHOR_URL = 'https://t.me/rbskbot'

_token_lock: Optional[asyncio.Lock] = None
_cached_token: Optional[str] = None

_FENCE_OPEN_RE = re.compile(r'^\s*(`{3,})([^\n`]*)$')
_HEADING_RE = re.compile(r'^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$')
_HR_RE = re.compile(r'^\s*(?:[-*_]\s*){3,}$')
_UL_RE = re.compile(r'^\s*[-*+]\s+(.*)$')
_OL_RE = re.compile(r'^\s*\d+[.)]\s+(.*)$')
_TABLE_SEP_RE = re.compile(r'^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$')
_STANDALONE_MD_IMG_RE = re.compile(r'^\s*!\[([^\]]*)\]\((https?://[^\s)]+)(?:\s+"[^"]*")?\)\s*$')
_STANDALONE_HTML_IMG_RE = re.compile(
    r'^\s*<img\b[^>]*\bsrc=["\']?(https?://[^"\'\s>]+)["\']?[^>]*/?>\s*$',
    re.IGNORECASE,
)
_IMG_ALT_RE = re.compile(r'\balt=["\']([^"\']*)["\']', re.IGNORECASE)

# Inline Markdown token pattern (order matters: code & images/links before emphasis).
_INLINE_TOKEN_RE = re.compile(
    r'(`[^`\n]+`)'
    r'|(!\[([^\]]*)\]\((https?://[^\s)]+)(?:\s+"[^"]*")?\))'
    r'|(\[([^\[\]\n]+)\]\(((?:https?|tg)://[^\s)]+)\))'
    r'|(\*\*(?=\S)(.+?)(?<=\S)\*\*)'
    r'|(__(?=\S)(.+?)(?<=\S)__)'
    r'|(~~(?=\S)(.+?)(?<=\S)~~)'
    r'|((?<!\*)\*(?=\S)([^*\n]+?)(?<=\S)\*(?!\*))'
)


def _get_lock() -> asyncio.Lock:
    global _token_lock
    if _token_lock is None:
        _token_lock = asyncio.Lock()
    return _token_lock


def _configured_token() -> str:
    if config.has_section('telegraph'):
        val = config['telegraph'].get('access_token', '').strip()
        if val:
            return val
    return ''


def _load_saved_token(path: str = telegraph_account_file) -> str:
    if not os.path.isfile(path):
        return ''
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        token = data.get('access_token', '')
        return token.strip() if isinstance(token, str) else ''
    except Exception as exc:
        logging.warning(f'[telegraph]\tFailed to load account file: {exc}')
        return ''


def _save_token(data: dict[str, Any], path: str = telegraph_account_file) -> None:
    os.makedirs(os.path.dirname(path) or telegraph_data_dir, exist_ok=True)
    tmp = f'{path}.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


async def ensure_telegraph_token() -> str:
    """Return a Telegraph access token, creating and caching an account on first use."""
    global _cached_token
    if _cached_token:
        return _cached_token

    async with _get_lock():
        if _cached_token:
            return _cached_token

        token = _configured_token() or _load_saved_token()
        if token:
            _cached_token = token
            return token

        session = get_http_session()
        timeout = aiohttp.ClientTimeout(total=TELEGRAPH_TIMEOUT)
        payload = {
            'short_name': _DEFAULT_SHORT_NAME,
            'author_name': _DEFAULT_AUTHOR_NAME,
            'author_url': _DEFAULT_AUTHOR_URL,
        }
        async with session.post(
            f'{TELEGRAPH_API}/createAccount',
            data=payload,
            timeout=timeout,
        ) as resp:
            resp.raise_for_status()
            body = await resp.json(content_type=None)

        if not body.get('ok') or not body.get('result', {}).get('access_token'):
            raise RuntimeError(f"Telegraph createAccount failed: {body.get('error') or body}")

        account = body['result']
        _cached_token = account['access_token']
        try:
            _save_token(account)
        except OSError as exc:
            logging.warning(f'[telegraph]\tCould not persist Telegraph account: {exc}')
        return _cached_token


def _parse_inline(text: str) -> list[Any]:
    """Convert inline Markdown into Telegraph Node children."""
    nodes: list[Any] = []
    pos = 0
    for m in _INLINE_TOKEN_RE.finditer(text):
        if m.start() > pos:
            nodes.append(text[pos:m.start()])
        pos = m.end()

        if m.group(1):  # `code`
            nodes.append({'tag': 'code', 'children': [m.group(1)[1:-1]]})
        elif m.group(2):  # ![alt](url)
            nodes.append({'tag': 'img', 'attrs': {'src': m.group(4)}})
        elif m.group(5):  # [label](url)
            nodes.append({
                'tag': 'a',
                'attrs': {'href': m.group(7)},
                'children': _parse_inline(m.group(6)),
            })
        elif m.group(8):  # **bold**
            nodes.append({'tag': 'strong', 'children': _parse_inline(m.group(9))})
        elif m.group(10):  # __bold__
            nodes.append({'tag': 'strong', 'children': _parse_inline(m.group(11))})
        elif m.group(12):  # ~~strike~~
            nodes.append({'tag': 's', 'children': _parse_inline(m.group(13))})
        elif m.group(14):  # *italic*
            nodes.append({'tag': 'em', 'children': _parse_inline(m.group(15))})

    if pos < len(text):
        nodes.append(text[pos:])
    return nodes or ['']


def _parse_paragraph_lines(lines: list[str]) -> list[Any]:
    children: list[Any] = []
    for idx, line in enumerate(lines):
        if idx > 0:
            children.append({'tag': 'br'})
        children.extend(_parse_inline(line))
    return children


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith('|'):
        stripped = stripped[1:]
    if stripped.endswith('|'):
        stripped = stripped[:-1]
    # Split on unescaped pipes.
    cells = re.split(r'(?<!\\)\|', stripped)
    return [c.replace(r'\|', '|').strip() for c in cells]


def _render_table_pre(header_line: str, body_lines: list[str]) -> dict[str, Any]:
    """Render a Markdown table as an aligned monospace <pre> block for Telegraph."""
    rows = [_split_table_row(header_line)] + [_split_table_row(ln) for ln in body_lines]
    # Strip basic inline markdown markers for clean width alignment in monospace.
    clean_rows: list[list[str]] = []
    for r in rows:
        clean_rows.append([re.sub(r'[*`~_]', '', cell) for cell in r])
    ncols = max((len(r) for r in clean_rows), default=1)
    padded = [r + [''] * (ncols - len(r)) for r in clean_rows]
    widths = [max(len(r[c]) for r in padded) for c in range(ncols)]

    def _fmt(row: list[str]) -> str:
        return ' | '.join(cell.ljust(widths[i]) for i, cell in enumerate(row))

    rendered = [_fmt(padded[0]), '-+-'.join('-' * w for w in widths)]
    for r in padded[1:]:
        rendered.append(_fmt(r))
    return {'tag': 'pre', 'children': ['\n'.join(rendered)]}


def _strip_md_for_title(text: str) -> str:
    text = re.sub(r'!\[([^\]]*)\]\([^)]+\)', r'\1', text)
    text = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', text)
    text = re.sub(r'[*_`~#>]', '', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text


def extract_title(markdown_text: str, fallback: str = 'AI 回复') -> str:
    """Derive a clean short Telegraph page title from Markdown content."""
    text = (markdown_text or '').strip()
    if not text:
        return fallback

    for line in text.splitlines():
        m = _HEADING_RE.match(line)
        if m:
            title = _strip_md_for_title(m.group(2))
            if title:
                return title[:120]

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith('```') or _HR_RE.match(stripped):
            continue
        if _STANDALONE_MD_IMG_RE.match(stripped) or _STANDALONE_HTML_IMG_RE.match(stripped):
            continue
        candidate = _strip_md_for_title(stripped)
        if candidate:
            if len(candidate) > 60:
                return candidate[:59].rstrip() + '…'
            return candidate
    return fallback


def markdown_to_telegraph_nodes(markdown_text: str, *, reasoning: str = '') -> list[Any]:
    """Convert Markdown (and optional reasoning) into Telegraph Node JSON objects."""
    nodes: list[Any] = []

    reasoning = (reasoning or '').strip()
    if reasoning:
        nodes.append({'tag': 'h4', 'children': ['思考过程']})
        nodes.append({'tag': 'blockquote', 'children': _parse_paragraph_lines(reasoning.splitlines())})
        nodes.append({'tag': 'hr'})

    lines = (markdown_text or '').replace('\r\n', '\n').split('\n')
    i = 0
    n = len(lines)

    while i < n:
        line = lines[i]
        stripped = line.strip()

        if not stripped:
            i += 1
            continue

        # Fenced code block
        fence_m = _FENCE_OPEN_RE.match(line)
        if fence_m:
            fence = fence_m.group(1)
            code_lines: list[str] = []
            i += 1
            while i < n and not lines[i].strip().startswith(fence):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            nodes.append({'tag': 'pre', 'children': ['\n'.join(code_lines)]})
            continue

        # Standalone Markdown image -> <figure><img/><figcaption/></figure>
        img_m = _STANDALONE_MD_IMG_RE.match(line)
        if img_m:
            alt, url = img_m.group(1).strip(), img_m.group(2).strip()
            fig_children: list[Any] = [{'tag': 'img', 'attrs': {'src': url}}]
            if alt:
                fig_children.append({'tag': 'figcaption', 'children': [alt]})
            nodes.append({'tag': 'figure', 'children': fig_children})
            i += 1
            continue

        # Standalone HTML <img> -> <figure>
        himg_m = _STANDALONE_HTML_IMG_RE.match(line)
        if himg_m:
            url = himg_m.group(1).strip()
            alt_m = _IMG_ALT_RE.search(line)
            alt = alt_m.group(1).strip() if alt_m else ''
            fig_children = [{'tag': 'img', 'attrs': {'src': url}}]
            if alt:
                fig_children.append({'tag': 'figcaption', 'children': [alt]})
            nodes.append({'tag': 'figure', 'children': fig_children})
            i += 1
            continue

        # Horizontal rule
        if _HR_RE.match(line):
            nodes.append({'tag': 'hr'})
            i += 1
            continue

        # Heading (Telegraph only supports h3 and h4)
        head_m = _HEADING_RE.match(line)
        if head_m:
            level = len(head_m.group(1))
            tag = 'h3' if level <= 3 else 'h4'
            nodes.append({'tag': tag, 'children': _parse_inline(head_m.group(2).strip())})
            i += 1
            continue

        # Markdown pipe table (header + separator + body rows) -> aligned <pre>
        if '|' in line and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]):
            header_line = line
            i += 2
            body_lines: list[str] = []
            while i < n and lines[i].strip() and '|' in lines[i]:
                body_lines.append(lines[i])
                i += 1
            nodes.append(_render_table_pre(header_line, body_lines))
            continue

        # Blockquote
        if stripped.startswith('>'):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith('>'):
                q_line = lines[i].strip()[1:]
                if q_line.startswith(' '):
                    q_line = q_line[1:]
                q_lines.append(q_line)
                i += 1
            nodes.append({'tag': 'blockquote', 'children': _parse_paragraph_lines(q_lines)})
            continue

        # Unordered list
        if _UL_RE.match(line):
            items: list[Any] = []
            while i < n:
                ul_m = _UL_RE.match(lines[i])
                if not ul_m:
                    break
                items.append({'tag': 'li', 'children': _parse_inline(ul_m.group(1).strip())})
                i += 1
            nodes.append({'tag': 'ul', 'children': items})
            continue

        # Ordered list
        if _OL_RE.match(line):
            items = []
            while i < n:
                ol_m = _OL_RE.match(lines[i])
                if not ol_m:
                    break
                items.append({'tag': 'li', 'children': _parse_inline(ol_m.group(1).strip())})
                i += 1
            nodes.append({'tag': 'ol', 'children': items})
            continue

        # Paragraph (collect consecutive plain lines)
        p_lines: list[str] = [line]
        i += 1
        while i < n:
            nxt = lines[i]
            nxt_s = nxt.strip()
            if (
                not nxt_s
                or _FENCE_OPEN_RE.match(nxt)
                or _HEADING_RE.match(nxt)
                or _HR_RE.match(nxt)
                or _UL_RE.match(nxt)
                or _OL_RE.match(nxt)
                or nxt_s.startswith('>')
                or _STANDALONE_MD_IMG_RE.match(nxt)
                or _STANDALONE_HTML_IMG_RE.match(nxt)
                or ('|' in nxt and i + 1 < n and _TABLE_SEP_RE.match(lines[i + 1]))
            ):
                break
            p_lines.append(nxt)
            i += 1
        nodes.append({'tag': 'p', 'children': _parse_paragraph_lines(p_lines)})

    return nodes or [{'tag': 'p', 'children': ['（空回复）']}]


def _clamp_nodes_to_limit(nodes: list[Any], max_bytes: int = TELEGRAPH_MAX_CONTENT_BYTES) -> list[Any]:
    """Ensure serialized Telegraph content stays under Telegraph's 64 KB limit."""
    encoded = json.dumps(nodes, ensure_ascii=False).encode('utf-8')
    if len(encoded) <= max_bytes:
        return nodes

    ellipsis = {'tag': 'p', 'children': ['…（内容超过 Telegraph 单页限制，已截断）']}
    kept: list[Any] = []
    budget = max_bytes - len(json.dumps([ellipsis], ensure_ascii=False).encode('utf-8')) - 16
    used = 2  # []
    for node in nodes:
        piece = len(json.dumps(node, ensure_ascii=False).encode('utf-8')) + 2
        if used + piece > budget:
            break
        kept.append(node)
        used += piece
    kept.append(ellipsis)
    return kept


async def publish_telegraph(
    markdown_text: str,
    *,
    title: Optional[str] = None,
    reasoning: str = '',
) -> tuple[str, str]:
    """Publish Markdown content to Telegraph and return `(url, title)`."""
    page_title = (title or extract_title(markdown_text)).strip() or 'AI 回复'
    nodes = _clamp_nodes_to_limit(markdown_to_telegraph_nodes(markdown_text, reasoning=reasoning))
    token = await ensure_telegraph_token()

    session = get_http_session()
    timeout = aiohttp.ClientTimeout(total=TELEGRAPH_TIMEOUT)
    payload = {
        'access_token': token,
        'title': page_title[:256],
        'author_name': _DEFAULT_AUTHOR_NAME,
        'author_url': _DEFAULT_AUTHOR_URL,
        'content': json.dumps(nodes, ensure_ascii=False),
        'return_content': 'false',
    }
    async with session.post(
        f'{TELEGRAPH_API}/createPage',
        data=payload,
        timeout=timeout,
    ) as resp:
        resp.raise_for_status()
        body = await resp.json(content_type=None)

    if not body.get('ok') or not body.get('result', {}).get('url'):
        raise RuntimeError(f"Telegraph createPage failed: {body.get('error') or body}")

    return body['result']['url'], page_title
