"""AI response delivery: quoted block -> Telegraph -> Telegram Rich Message.

Priority ladder (maximizing compatibility with older Telegram clients):
1. Plain/Markdown text (no photos, no rich-only elements like tables/math):
   - `<= collapse_chars` (default 1000): standard Telegram HTML.
   - `collapse_chars < len <= telegraph_chars` (default 2000): standard Telegram
     HTML wrapped in `<blockquote expandable>` (quoted block).
2. Very long text (`> telegraph_chars`, default 2000, without rich-only
   elements) OR responses containing photos/images:
   - Telegraph Instant View (`https://telegra.ph/...` with link preview enabled).
3. Responses containing rich-only elements Telegraph cannot display natively
   (Markdown tables, LaTeX math, task checkboxes, footnotes):
   - Telegram Rich Message (`InputRichMessageMarkdown`), wrapped in collapsible
     `<details><summary>点击查看完整回复</summary>` when `> collapse_chars`.
   - Falls back to Telegraph -> split HTML / plain text if limits are exceeded
     or Telegram rejects the Rich Message.
"""

from __future__ import annotations

import html
import logging
import re
from typing import Optional

from telethon import TelegramClient as Client
from telethon.errors import MessageNotModifiedError
from telethon.tl import functions, types
from telethon.tl.custom import Message

from bot.session import msg_store
from bot.tools import retry_on_flood
from func.chat.format import DEFAULT_SPLIT_LIMIT, markdown_to_html, split_message
from func.chat.telegraph import publish_telegraph


DEFAULT_COLLAPSE_CHARS = 1000
DEFAULT_TELEGRAPH_CHARS = 2000
RICH_DETAILS_SUMMARY = '点击查看完整回复'
RICH_THINKING_SUMMARY = '思考过程'

# Telegram Bot API / MTProto Rich Message limits (keep safety headroom):
# 32,768 UTF-8 chars, 500 blocks, 20 table columns, 16 nesting levels.
RICH_MAX_CHARS = 30_000
RICH_MAX_BLOCKS = 450
RICH_MAX_TABLE_COLS = 20

_FENCED_CODE_RE = re.compile(r'(`{3,})[^\n`]*\n[\s\S]*?\1')
_INLINE_CODE_RE = re.compile(r'`[^`\n]+`')

# Markdown image `![alt](http...)` or HTML `<img src="http...">` (excludes tg://emoji & tg://time)
_MD_PHOTO_RE = re.compile(r'!\[[^\]]*\]\(https?://[^\s)]+(?:\s+"[^"]*")?\)')
_HTML_PHOTO_RE = re.compile(r'<img\b[^>]*\bsrc=["\']?https?://[^"\'\s>]+', re.IGNORECASE)

# Rich-only syntax that legacy Telegram HTML cannot render natively.
_TABLE_SEP_RE = re.compile(r'^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$', re.MULTILINE)
_BLOCK_MATH_RE = re.compile(r'\$\$[\s\S]+?\$\$|```math\b')
_INLINE_MATH_RE = re.compile(r'(?<!\\)(?<!\$)\$(?!\s)([^$\n]+?)(?<!\s)\$(?!\$)')
_MATH_INDICATOR_RE = re.compile(r'[\\^_={}]|[+\-*/]|(?:\b(?:sin|cos|tan|log|ln|lim|sum|int)\b)')
_TASK_LIST_RE = re.compile(r'^\s*[-*+]\s+\[[ xX]\]\s+', re.MULTILINE)
_FOOTNOTE_RE = re.compile(r'^\[\^[^\]]+\]:\s+', re.MULTILINE)

# Escape stray <details>/<summary> tags in prose outside code blocks so they
# cannot break our outer <details> wrapper.
_DETAILS_TAG_RE = re.compile(r'<(/?(?:details|summary)\b[^>]*)>', re.IGNORECASE)
_CODE_SEGMENT_RE = re.compile(r'(`{3,})[\s\S]*?\1|`[^`\n]+`')
_QUOTE_BLOCK_RE = re.compile(
    r'<blockquote(?:\s+expandable)?>(.*?)</blockquote>',
    re.DOTALL | re.IGNORECASE,
)


def _strip_code(text: str) -> str:
    """Remove fenced and inline code spans before scanning Markdown syntax."""
    no_fence = _FENCED_CODE_RE.sub('\n', text)
    return _INLINE_CODE_RE.sub('', no_fence)


def contains_photos(markdown_text: str) -> bool:
    """Return True if the Markdown contains external photo/image embeds."""
    if not markdown_text:
        return False
    cleaned = _strip_code(markdown_text)
    return bool(_MD_PHOTO_RE.search(cleaned) or _HTML_PHOTO_RE.search(cleaned))


def has_rich_only_syntax(markdown_text: str) -> bool:
    """Return True if Markdown uses elements legacy Telegram HTML cannot render (tables, math, etc.)."""
    if not markdown_text:
        return False
    # Check ```math before stripping fences.
    if _BLOCK_MATH_RE.search(markdown_text):
        return True
    cleaned = _strip_code(markdown_text)
    if _TABLE_SEP_RE.search(cleaned):
        return True
    if _TASK_LIST_RE.search(cleaned) or _FOOTNOTE_RE.search(cleaned):
        return True
    for m in _INLINE_MATH_RE.finditer(cleaned):
        expr = m.group(1)
        # Avoid false positives on currency pairs like "$10 ... $20".
        if re.fullmatch(r'\d[\d,.\s]*(?:[kKmMbB]|/\w+)?', expr):
            continue
        if _MATH_INDICATOR_RE.search(expr):
            return True
    return False


def _estimate_rich_blocks(markdown_text: str) -> tuple[int, int]:
    """Return `(estimated_blocks, max_table_cols)` for Rich Message limit checks."""
    lines = markdown_text.splitlines()
    blocks = 2  # outer <details> + headroom
    max_cols = 0
    in_fence = False
    fence_marker = ''
    in_para = False

    for line in lines:
        s = line.strip()
        if in_fence:
            if s.startswith(fence_marker):
                in_fence = False
            continue
        m_fence = re.match(r'^(`{3,})', s)
        if m_fence:
            in_fence = True
            fence_marker = m_fence.group(1)
            blocks += 1
            in_para = False
            continue
        if not s:
            in_para = False
            continue
        if s.startswith('#') or s.startswith('>') or re.match(r'^(?:[-*+]\s+|\d+[.)]\s+)', s):
            blocks += 1
            in_para = False
            continue
        if '|' in s:
            stripped = s.strip('|')
            cols = len(re.split(r'(?<!\\)\|', stripped))
            if cols > max_cols:
                max_cols = cols
            blocks += 1
            in_para = False
            continue
        if not in_para:
            blocks += 1
            in_para = True

    return blocks, max_cols


def fits_rich_message_limits(markdown_text: str, *, reasoning: str = '') -> bool:
    """Return True if the content safely fits within Telegram's Rich Message limits."""
    combined = f'{reasoning}\n\n{markdown_text}' if reasoning else markdown_text
    if len(combined) > RICH_MAX_CHARS:
        return False
    blocks, max_cols = _estimate_rich_blocks(combined)
    if blocks > RICH_MAX_BLOCKS or max_cols > RICH_MAX_TABLE_COLS:
        return False
    return True


def _sanitize_details_tags(markdown_text: str) -> str:
    """Escape raw `<details>` / `<summary>` tags outside code blocks."""
    out: list[str] = []
    pos = 0
    for m in _CODE_SEGMENT_RE.finditer(markdown_text):
        if m.start() > pos:
            prose = markdown_text[pos:m.start()]
            out.append(_DETAILS_TAG_RE.sub(r'&lt;\1&gt;', prose))
        out.append(m.group(0))
        pos = m.end()
    if pos < len(markdown_text):
        out.append(_DETAILS_TAG_RE.sub(r'&lt;\1&gt;', markdown_text[pos:]))
    return ''.join(out)


def prepare_rich_markdown(
    markdown_text: str,
    *,
    reasoning: str = '',
    collapse: bool = False,
    summary: str = RICH_DETAILS_SUMMARY,
) -> str:
    """Prepare Markdown for Telegram `InputRichMessageMarkdown`.

    When `collapse=True`, wraps the body in `<details><summary>...</summary>`,
    which Telegram natively parses as full Rich Markdown (including tables,
    headings, lists, code blocks, and LaTeX math).
    """
    sections: list[str] = []

    reasoning_clean = (reasoning or '').strip()
    if reasoning_clean:
        safe_reasoning = _sanitize_details_tags(reasoning_clean)
        sections.append(
            f'<details><summary>{html.escape(RICH_THINKING_SUMMARY)}</summary>\n\n'
            f'{safe_reasoning}\n\n</details>'
        )

    body_clean = (markdown_text or '').strip()
    if body_clean:
        safe_body = _sanitize_details_tags(body_clean)
        if collapse:
            sections.append(
                f'<details><summary>{html.escape(summary)}</summary>\n\n'
                f'{safe_body}\n\n</details>'
            )
        else:
            sections.append(safe_body)

    return '\n\n'.join(sections)


# --- RichMessage -> plain text extraction (for /chat reply context) ---------

def _extract_rich_text(rt) -> str:
    """Recursively convert a Telethon `TypeRichText` tree into plain text."""
    if rt is None:
        return ''
    if isinstance(rt, str):
        return rt
    if isinstance(rt, types.TextPlain):
        return rt.text or ''
    if isinstance(rt, types.TextEmpty):
        return ''
    if isinstance(rt, types.TextConcat):
        return ''.join(_extract_rich_text(t) for t in (rt.texts or []))
    if isinstance(rt, types.TextMath):
        return f'${rt.source}$' if rt.source else ''
    if isinstance(rt, types.TextCustomEmoji):
        return rt.alt or ''
    if isinstance(rt, types.TextWithEntities):
        return rt.text or ''
    if isinstance(rt, types.TextFixed):
        inner = _extract_rich_text(rt.text)
        return f'`{inner}`' if inner else ''
    if isinstance(rt, types.TextUrl):
        inner = _extract_rich_text(rt.text)
        return f'{inner} ({rt.url})' if (inner and rt.url and rt.url != inner) else (inner or rt.url or '')
    if hasattr(rt, 'text'):
        return _extract_rich_text(rt.text)
    return ''


def _extract_block_lines(blocks: list) -> list[str]:
    out: list[str] = []
    for block in blocks or []:
        if isinstance(block, types.PageBlockParagraph):
            txt = _extract_rich_text(block.text).strip()
            if txt:
                out.append(txt)
        elif isinstance(
            block,
            (
                types.PageBlockHeading1,
                types.PageBlockHeading2,
                types.PageBlockHeading3,
                types.PageBlockHeading4,
                types.PageBlockHeading5,
                types.PageBlockHeading6,
                types.PageBlockTitle,
                types.PageBlockSubtitle,
                types.PageBlockHeader,
                types.PageBlockSubheader,
                types.PageBlockKicker,
                types.PageBlockFooter,
            ),
        ):
            txt = _extract_rich_text(block.text).strip()
            if txt:
                out.append(txt)
        elif isinstance(block, types.PageBlockPreformatted):
            code = _extract_rich_text(block.text)
            lang = getattr(block, 'language', '') or ''
            out.append(f'```{lang}\n{code}\n```')
        elif isinstance(block, types.PageBlockMath):
            if block.source:
                out.append(f'$${block.source}$$')
        elif isinstance(block, types.PageBlockDivider):
            out.append('---')
        elif isinstance(block, types.PageBlockBlockquote):
            txt = _extract_rich_text(block.text).strip()
            if txt:
                out.append('\n'.join(f'> {ln}' for ln in txt.splitlines()))
        elif isinstance(block, types.PageBlockBlockquoteBlocks):
            inner = '\n'.join(_extract_block_lines(block.blocks))
            if inner:
                out.append('\n'.join(f'> {ln}' for ln in inner.splitlines()))
        elif isinstance(block, types.PageBlockPullquote):
            txt = _extract_rich_text(block.text).strip()
            if txt:
                out.append(txt)
        elif isinstance(block, types.PageBlockDetails):
            # Skip thinking disclosure when extracting conversation reply context.
            title = _extract_rich_text(block.title).strip()
            if title == RICH_THINKING_SUMMARY:
                continue
            out.extend(_extract_block_lines(block.blocks))
        elif isinstance(block, types.PageBlockList):
            for item in block.items or []:
                if hasattr(item, 'text'):
                    txt = _extract_rich_text(item.text).strip()
                elif hasattr(item, 'blocks'):
                    txt = '\n'.join(_extract_block_lines(item.blocks)).strip()
                else:
                    txt = ''
                if txt:
                    out.append(f'- {txt}')
        elif isinstance(block, types.PageBlockOrderedList):
            for idx, item in enumerate(block.items or [], start=getattr(block, 'start', None) or 1):
                num = getattr(item, 'num', None) or str(idx)
                if hasattr(item, 'text'):
                    txt = _extract_rich_text(item.text).strip()
                elif hasattr(item, 'blocks'):
                    txt = '\n'.join(_extract_block_lines(item.blocks)).strip()
                else:
                    txt = ''
                if txt:
                    out.append(f'{num}. {txt}')
        elif isinstance(block, types.PageBlockTable):
            rows_txt: list[str] = []
            for row in block.rows or []:
                cells = [_extract_rich_text(c.text).strip().replace('\n', ' ') for c in (row.cells or [])]
                rows_txt.append('| ' + ' | '.join(cells) + ' |')
            if rows_txt:
                out.append('\n'.join(rows_txt))
    return out


def extract_rich_message_text(rich_message) -> str:
    """Extract readable Markdown/plain text from a Telethon `types.RichMessage`."""
    if rich_message is None:
        return ''
    blocks = getattr(rich_message, 'blocks', None)
    if not blocks:
        return ''
    return '\n\n'.join(_extract_block_lines(blocks)).strip()


# --- Native Telethon MTProto Rich Message transport -------------------------

@retry_on_flood(1)
async def send_rich_message(
    client: Client,
    chat_id: int,
    markdown_text: str,
    *,
    reply_to: Optional[int] = None,
) -> Message:
    """Send a Telegram Rich Message using Telethon MTProto `InputRichMessageMarkdown`."""
    entity = await client.get_input_entity(chat_id)
    request = functions.messages.SendMessageRequest(
        peer=entity,
        message='',
        no_webpage=True,
        reply_to=None if reply_to is None else types.InputReplyToMessage(reply_to),
        rich_message=types.InputRichMessageMarkdown(markdown=markdown_text),
    )
    result = await client(request)
    if isinstance(result, types.UpdateShortSentMessage):
        msg = types.Message(
            id=result.id,
            peer_id=await client._get_peer(entity),
            message='',
            date=result.date,
            out=result.out,
            media=result.media,
            entities=result.entities,
            ttl_period=result.ttl_period,
            reply_to=request.reply_to,
        )
        msg._finish_init(client, {}, entity)
        return msg
    return client._get_response_message(request, result, entity)


@retry_on_flood(1)
async def edit_rich_message(
    client: Client,
    chat_id: int,
    message_id: int,
    markdown_text: str,
) -> Message:
    """Edit an existing message into a Telegram Rich Message via MTProto."""
    entity = await client.get_input_entity(chat_id)
    request = functions.messages.EditMessageRequest(
        peer=entity,
        id=message_id,
        no_webpage=True,
        rich_message=types.InputRichMessageMarkdown(markdown=markdown_text),
    )
    result = await client(request)
    return client._get_response_message(request, result, entity)


@retry_on_flood(1)
async def _reply_text(
    anchor: Message,
    text: str,
    *,
    parse_mode: Optional[str] = None,
    link_preview: bool = False,
) -> Message:
    return await anchor.reply(text, parse_mode=parse_mode, link_preview=link_preview)


@retry_on_flood(1)
async def _edit_text(
    message: Message,
    text: str,
    *,
    parse_mode: Optional[str] = None,
    link_preview: bool = False,
) -> Message:
    return await message.edit(text, parse_mode=parse_mode, link_preview=link_preview)


def _flatten_blockquotes(html_text: str) -> str:
    def _sub(match: re.Match) -> str:
        inner = match.group(1).strip('\n')
        lines = inner.splitlines() or ['']
        return '\n'.join(f'▎ {ln}' if ln else '▎' for ln in lines)

    return _QUOTE_BLOCK_RE.sub(_sub, html_text)


async def _send_or_edit_telegraph(
    anchor: Message,
    markdown_text: str,
    *,
    reasoning: str = '',
    existing: Optional[Message] = None,
    title: Optional[str] = None,
) -> Message:
    url, page_title = await publish_telegraph(markdown_text, title=title, reasoning=reasoning)
    body = f'📄 <a href="{html.escape(url, quote=True)}">{html.escape(page_title)}</a>'
    if existing is not None:
        try:
            sent = await _edit_text(existing, body, parse_mode='html', link_preview=True)
        except MessageNotModifiedError:
            sent = existing
    else:
        sent = await _reply_text(anchor, body, parse_mode='html', link_preview=True)
    msg_store.add(sent)
    return sent


async def _send_or_edit_html_chunk(
    anchor: Message,
    chunk: str,
    *,
    reasoning: str = '',
    existing: Optional[Message] = None,
    shown_plain: str = '',
    collapse: bool = False,
) -> Message:
    html_body = markdown_to_html(chunk, reasoning=reasoning)
    if collapse and html_body:
        inner = _flatten_blockquotes(html_body)
        wrapped = f'<blockquote expandable>{inner}</blockquote>'
        if len(wrapped) <= 4096:
            html_body = wrapped
        else:
            escaped = f'<blockquote expandable>{html.escape(chunk[:3900])}</blockquote>'
            html_body = escaped if len(escaped) <= 4096 else ''

    plain_body = (chunk.strip() or reasoning.strip() or '（空回复）')[:4096]

    async def _deliver(body: str, mode: Optional[str]) -> Message:
        if existing is None:
            sent = await _reply_text(anchor, body, parse_mode=mode, link_preview=False)
            msg_store.add(sent)
            return sent
        if body == shown_plain and mode is None:
            msg_store.add(existing)
            return existing
        try:
            updated = await _edit_text(existing, body, parse_mode=mode, link_preview=False)
        except MessageNotModifiedError:
            updated = existing
        msg_store.add(updated)
        return updated

    if html_body and len(html_body) <= 4096:
        try:
            return await _deliver(html_body, 'html')
        except Exception as exc:
            logging.warning(f'[rich]\tTelegram rejected HTML, falling back to plain text: {exc}')

    return await _deliver(plain_body, None)


def choose_delivery_mode(
    markdown_text: str,
    *,
    collapse_chars: int = DEFAULT_COLLAPSE_CHARS,
    telegraph_chars: int = DEFAULT_TELEGRAPH_CHARS,
) -> str:
    """Select delivery tier: `'html'`, `'quote'`, `'telegraph'`, or `'rich'`.

    Order of preference for older-Telegram compatibility:
    - Photos present -> `'telegraph'`
    - Rich-only syntax (tables, LaTeX math, checkboxes, footnotes) -> `'rich'`
    - Length > `telegraph_chars` (default 2000) -> `'telegraph'`
    - Length > `collapse_chars` (default 1000) -> `'quote'` (`<blockquote expandable>`)
    - Otherwise -> `'html'`
    """
    body = (markdown_text or '').strip()
    if contains_photos(body):
        return 'telegraph'
    if has_rich_only_syntax(body):
        return 'rich'
    if len(body) > telegraph_chars:
        return 'telegraph'
    if len(body) > collapse_chars:
        return 'quote'
    return 'html'


async def _try_send_rich(
    client: Client,
    anchor: Message,
    body: str,
    *,
    reasoning: str = '',
    existing: Optional[Message] = None,
    collapse: bool = False,
    summary: str = RICH_DETAILS_SUMMARY,
) -> Optional[Message]:
    if not fits_rich_message_limits(body, reasoning=reasoning):
        logging.info('[rich]\tResponse exceeds Rich Message limits')
        return None
    rich_md = prepare_rich_markdown(
        body,
        reasoning=reasoning,
        collapse=collapse,
        summary=summary,
    )
    try:
        if existing is not None:
            try:
                sent = await edit_rich_message(client, anchor.chat_id, existing.id, rich_md)
            except MessageNotModifiedError:
                sent = existing
        else:
            sent = await send_rich_message(client, anchor.chat_id, rich_md, reply_to=anchor.id)
        if sent is not None:
            msg_store.add(sent)
            return sent
    except Exception as exc:
        logging.warning(f'[rich]\tTelegram Rich Message failed: {exc}')
    return None


async def deliver_ai_response(
    client: Client,
    anchor: Message,
    markdown_text: str,
    *,
    reasoning: str = '',
    existing: Optional[Message] = None,
    shown_plain: str = '',
    collapse_chars: int = DEFAULT_COLLAPSE_CHARS,
    telegraph_chars: int = DEFAULT_TELEGRAPH_CHARS,
    summary: str = RICH_DETAILS_SUMMARY,
    telegraph_title: Optional[str] = None,
) -> list[Message]:
    """Deliver an AI Markdown response via quoted block, Telegraph, or Rich Message.

    Returns the list of Telegram messages sent/edited (in order).
    """
    body = (markdown_text or '').strip()
    reasoning_clean = (reasoning or '').strip()

    if not body and not reasoning_clean:
        sent = await _send_or_edit_html_chunk(
            anchor, '（空回复）', existing=existing, shown_plain=shown_plain
        )
        return [sent]

    mode = choose_delivery_mode(
        body,
        collapse_chars=collapse_chars,
        telegraph_chars=telegraph_chars,
    )
    is_long = len(body) > collapse_chars

    if mode == 'telegraph':
        try:
            sent = await _send_or_edit_telegraph(
                anchor, body, reasoning=reasoning_clean, existing=existing, title=telegraph_title
            )
            return [sent]
        except Exception as exc:
            logging.warning(f'[rich]\tTelegraph publish failed, falling back to Rich Message / HTML: {exc}')
            sent = await _try_send_rich(
                client,
                anchor,
                body,
                reasoning=reasoning_clean,
                existing=existing,
                collapse=is_long,
                summary=summary,
            )
            if sent is not None:
                return [sent]

    elif mode == 'rich':
        sent = await _try_send_rich(
            client,
            anchor,
            body,
            reasoning=reasoning_clean,
            existing=existing,
            collapse=is_long,
            summary=summary,
        )
        if sent is not None:
            return [sent]
        try:
            sent = await _send_or_edit_telegraph(
                anchor, body, reasoning=reasoning_clean, existing=existing, title=telegraph_title
            )
            return [sent]
        except Exception as exc:
            logging.warning(f'[rich]\tTelegraph fallback after Rich Message failed, using legacy HTML: {exc}')

    # 'html', 'quote', or final safety-net fallback -> standard Telegram HTML.
    collapse_html = mode == 'quote' or is_long
    chunks = split_message(body, limit=DEFAULT_SPLIT_LIMIT if not collapse_html else 3400)
    if not chunks:
        sent = await _send_or_edit_html_chunk(
            anchor, '', reasoning=reasoning_clean, existing=existing, shown_plain=shown_plain
        )
        return [sent]

    delivered: list[Message] = []
    first = await _send_or_edit_html_chunk(
        anchor,
        chunks[0],
        reasoning=reasoning_clean,
        existing=existing,
        shown_plain=shown_plain,
        collapse=collapse_html,
    )
    delivered.append(first)
    prev = first
    for extra in chunks[1:]:
        prev = await _send_or_edit_html_chunk(prev, extra, collapse=collapse_html)
        delivered.append(prev)
    return delivered
