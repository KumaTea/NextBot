"""Telegram command and reply handlers for Gemini Web chat."""

from __future__ import annotations

import logging
import re
from typing import Optional

from telethon.tl.custom import Message

from bot.session import msg_store
from bot.tools import retry_on_flood
from func.chat.rich import deliver_ai_response
from func.gemini.client import bridge_chat
from func.gemini.config import (
    COLLAPSE_CHARS,
    COMMAND_SPECS,
    GEMINI_GROUP_ID,
    GEMINI_USER_ID,
    TELEGRAPH_CHARS,
    format_model_label,
)
from func.gemini.store import gemini_store
from share.common import no_preview


_CMD_SPLIT_RE = re.compile(r'^/(\w+)(?:@\w+)?(?:[ \t]*\n|[ \t]+|$)')
_ERROR_LIMIT = 300


def is_gemini_allowed(event) -> bool:
    """Strictly allow only @realKumaTea (5273618487) in group -1001932978232."""
    return event.chat_id == GEMINI_GROUP_ID and event.sender_id == GEMINI_USER_ID


def parse_gemini_command(raw_text: str) -> tuple[str, Optional[str], str, str]:
    """Parse `/cmd ...` into `(model, effort, label, body)` preserving multiline input."""
    text = raw_text or ''
    m = _CMD_SPLIT_RE.match(text)
    if not m:
        return 'auto', None, 'Auto', text.strip()
    cmd = m.group(1).lower()
    body = text[m.end():].strip()
    model, effort, label = COMMAND_SPECS.get(cmd, ('auto', None, 'Auto'))
    return model, effort, label, body


def _brief_error(error: Exception) -> str:
    text = str(error).replace('\n', ' ').strip()
    return f'{text[:_ERROR_LIMIT]}…' if len(text) > _ERROR_LIMIT else text


@retry_on_flood(1)
async def _reply(anchor: Message, text: str, parse_mode: Optional[str] = None) -> Message:
    return await anchor.reply(text, parse_mode=parse_mode, **no_preview)


@retry_on_flood(1)
async def _edit(message: Message, text: str, parse_mode: Optional[str] = None) -> Message:
    return await message.edit(text, parse_mode=parse_mode, **no_preview)


async def _execute_gemini_turn(
    event,
    *,
    prompt: str,
    model: str,
    effort: Optional[str],
    conv_id: Optional[str],
) -> Optional[Message]:
    message: Message = event.message
    label = format_model_label(model, effort)
    action_word = '续聊中' if conv_id else '思考中'
    status_msg = await _reply(message, f'⏳ Gemini ({label}) {action_word}…', parse_mode=None)
    msg_store.add(message)

    try:
        async with event.client.action(message.chat_id, 'typing'):
            result = await bridge_chat(
                prompt,
                model=model,
                effort=effort,
                conv_id=conv_id,
            )
    except Exception as exc:
        logging.exception('[func_gemini]\tBridge request failed')
        notice = f'❌ Gemini 出错: {_brief_error(exc)}'
        try:
            return await _edit(status_msg, notice, parse_mode=None)
        except Exception:
            logging.exception('[func_gemini]\tFailed to report error')
            return status_msg

    final_conv_id = result.get('conv_id') or conv_id
    md_text = (result.get('markdown') or result.get('text') or '').strip()

    delivered = await deliver_ai_response(
        event.client,
        message,
        md_text,
        existing=status_msg,
        collapse_chars=COLLAPSE_CHARS,
        telegraph_chars=TELEGRAPH_CHARS,
    )
    anchor = delivered[-1]

    bound_ids: dict[int, str] = {message.id: 'user'}
    for sent_msg in delivered:
        bound_ids[sent_msg.id] = 'assistant'

    if final_conv_id:
        gemini_store.bind(
            event.chat_id,
            final_conv_id,
            model,
            effort,
            bound_ids,
        )

    return anchor


async def command_gemini(event) -> Optional[Message]:
    """Handle `/gemini`, `/h*`, and `/ne*` commands strictly for the owner in the target group."""
    if not is_gemini_allowed(event):
        return None

    message: Message = event.message
    model, effort, _label, body = parse_gemini_command(message.raw_text or '')
    reply = await message.get_reply_message()

    conv_id: Optional[str] = None
    prompt = body

    if reply is not None:
        bound = gemini_store.find_binding(event.chat_id, reply.id)
        if bound is not None:
            conv_id = bound['conv_id']
            if not prompt:
                return await _reply(message, '请在命令后输入要发送给 Gemini 的内容。', parse_mode=None)
        else:
            quoted = (reply.raw_text or '').strip()
            if quoted and body:
                prompt = f'{quoted}\n\n{body}'
            else:
                prompt = body or quoted

    if not prompt:
        return await _reply(message, '请在命令后输入内容，或回复一条消息使用。', parse_mode=None)

    return await _execute_gemini_turn(
        event,
        prompt=prompt,
        model=model,
        effort=effort,
        conv_id=conv_id,
    )


async def reply_gemini(event, binding: dict) -> Optional[Message]:
    """Continue a bound Gemini conversation when the owner replies to a bound message."""
    if not is_gemini_allowed(event):
        return None

    prompt = (event.message.raw_text or '').strip()
    if not prompt:
        return None

    return await _execute_gemini_turn(
        event,
        prompt=prompt,
        model=binding['model'],
        effort=binding['effort'],
        conv_id=binding['conv_id'],
    )
