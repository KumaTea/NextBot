"""Group chat orchestration with smart hybrid streaming and Telegram HTML output."""

from __future__ import annotations

import logging
from time import monotonic
from typing import Optional

from telethon import TelegramClient as Client
from telethon.errors import MessageNotModifiedError
from telethon.tl.custom import Message

from bot.tools import get_dialog, retry_on_flood
from common.info import (
    administrators,
    hybrid_stream_delay,
    min_edit_interval,
)
from func.chat.format import DEFAULT_SPLIT_LIMIT
from func.chat.rich import (
    DEFAULT_COLLAPSE_CHARS,
    DEFAULT_TELEGRAPH_CHARS,
    deliver_ai_response,
)
from gpt.core import stream_chat
from gpt.limits import RateLimitExceeded
from gpt.tools import gen_thread, gpt_to_bot, trim_starting_username
from share.common import no_preview


# Minimum new characters before sending another live edit during streaming.
min_stream_delta = 20

# Cap upstream error descriptions so the error reply itself stays short.
error_limit = 300

# Telegram takes at most 100 message ids in one `get_messages` call.
max_fetch_ids = 100


@retry_on_flood(1)
async def _edit(message: Message, text: str, parse_mode: Optional[str] = None) -> Message:
    return await message.edit(text, parse_mode=parse_mode, **no_preview)


@retry_on_flood(1)
async def _reply(message: Message, text: str, parse_mode: Optional[str] = None) -> Message:
    return await message.reply(text, parse_mode=parse_mode, **no_preview)


def _clean_output(raw: str) -> str:
    return gpt_to_bot(trim_starting_username(raw.strip()))


def _brief_error(error: Exception) -> str:
    text = str(error).replace('\n', ' ').strip()
    return f'{text[:error_limit]}…' if len(text) > error_limit else text


def no_input(message: Message) -> bool:
    command = message.raw_text or ''
    if command.find(' ') == -1 and command.find('\n') == -1:
        return not message.reply_to_msg_id
    return False


async def chat_core(
    client: Client,
    message: Message,
    *,
    query_dialog: bool = True,
    override_text: Optional[str] = None,
    status_text: str = '',
) -> Message:
    """Run one chat turn with smart hybrid delivery.

    Shows the typing indicator while waiting. Quick replies (finishing within
    `hybrid_stream_delay`) are sent once with zero edits; longer replies switch
    to throttled plain-text streaming edits and finalize with Telegram HTML.
    """
    live_msg: Optional[Message] = None
    shown_plain = ''
    if status_text:
        live_msg = await _reply(message, status_text, parse_mode=None)
        shown_plain = status_text

    is_admin = bool(message.sender_id and message.sender_id in administrators)

    async with client.action(message.chat_id, 'typing'):
        if query_dialog:
            dialog = await get_dialog(client, message)
        else:
            dialog = [message]
        thread = gen_thread(dialog, override_last_text=override_text)
        if len(thread) <= 1:
            if live_msg is not None:
                return await _edit(live_msg, '没有可回复的文本内容。', parse_mode=None)
            return await _reply(message, '没有可回复的文本内容。', parse_mode=None)

        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        started_at = monotonic()
        last_edit = 0.0
        last_len = 0

        try:
            async for kind, piece in stream_chat(
                thread,
                user_id=message.sender_id,
                is_admin=is_admin,
            ):
                if kind == 'reasoning':
                    reasoning_parts.append(piece)
                    continue

                content_parts.append(piece)
                now = monotonic()
                if now - started_at < hybrid_stream_delay:
                    continue

                current_raw = ''.join(content_parts)
                # Keep live preview within a single message; full multi-part
                # splitting happens cleanly on finalize.
                if len(current_raw) > DEFAULT_SPLIT_LIMIT:
                    continue

                if live_msg is None or (
                    len(current_raw) - last_len >= min_stream_delta
                    and now - last_edit >= min_edit_interval
                ):
                    preview = _clean_output(current_raw)
                    if not preview:
                        continue
                    if live_msg is None:
                        live_msg = await _reply(message, preview, parse_mode=None)
                        shown_plain = preview
                    elif preview != shown_plain:
                        try:
                            live_msg = await _edit(live_msg, preview, parse_mode=None)
                        except MessageNotModifiedError:
                            pass
                        shown_plain = preview
                    last_edit = now
                    last_len = len(current_raw)

        except RateLimitExceeded as e:
            logging.info(f'[func_chat]\tRate-limited ({e.reason}) for user {message.sender_id}')
            if live_msg is not None:
                return await _edit(live_msg, e.user_message, parse_mode=None)
            return await _reply(message, e.user_message, parse_mode=None)
        except Exception as e:
            logging.exception('[func_chat]\tGeneration failed')
            notice = f'发生错误: {_brief_error(e)}'
            try:
                if live_msg is not None:
                    return await _edit(live_msg, notice, parse_mode=None)
                return await _reply(message, notice, parse_mode=None)
            except Exception:
                logging.exception('[func_chat]\tCould not report the error either')
                return live_msg or message

    final_content = _clean_output(''.join(content_parts))
    final_reasoning = ''.join(reasoning_parts).strip()

    if not final_content and not final_reasoning:
        empty_notice = '模型没有返回内容，请稍后再试。'
        if live_msg is not None:
            return await _edit(live_msg, empty_notice, parse_mode=None)
        return await _reply(message, empty_notice, parse_mode=None)

    delivered = await deliver_ai_response(
        client,
        message,
        final_content,
        reasoning=final_reasoning,
        existing=live_msg,
        shown_plain=shown_plain,
        collapse_chars=DEFAULT_COLLAPSE_CHARS,
        telegraph_chars=DEFAULT_TELEGRAPH_CHARS,
    )
    return delivered[-1]


async def get_last_n_messages(client: Client, message: Message, n: int) -> list[Message]:
    """
    The n messages before this one.

    Bots may not call `getHistory` -- Telegram answers `BotMethodInvalidError`
    -- so `limit=`/`max_id=` are not available here and messages have to be
    fetched by id. Ids are not contiguous, though (deletions and service
    messages consume them), so ask over a wider window and keep whatever of it
    actually exists.
    """
    window = min(max(n * 2, n + 10), max_fetch_ids)
    first = max(1, message.id - window)
    ids = list(range(first, message.id))
    if not ids:
        return []

    messages = await client.get_messages(message.chat_id, ids=ids)
    return [m for m in messages if m][-n:]
