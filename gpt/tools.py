import re
import logging
from typing import Optional
from telethon.tl.custom import Message
from telethon.extensions import markdown

from common import info
from common.info import max_dialog
from common.data import cmd_re, start_user_re, url_regex
from gpt.glossary import words, nicknames
from gpt.data import gpt_inst, multiuser_inst, assistant_username


cmd_pattern = re.compile(cmd_re)
username_re = re.compile(start_user_re)

# Segments that glossary substitution must never touch (fenced code, inline code, URLs).
_protected_re = re.compile(
    rf'(```[\s\S]*?```|`[^`\n]+`|{url_regex})',
    re.IGNORECASE,
)

# Longest slang first so e.g. `gf2d` matches before `f2d`.
_slang_items = sorted(words.items(), key=lambda kv: len(kv[0]), reverse=True)
_slang_map = {k.lower(): v for k, v in _slang_items}
_slang_re = (
    re.compile(
        r'(?<![A-Za-z0-9_])('
        + '|'.join(re.escape(k) for k, _ in _slang_items)
        + r')(?![A-Za-z0-9_])',
        re.IGNORECASE,
    )
    if _slang_items else None
)

_meaning_items = sorted(words.items(), key=lambda kv: len(kv[1]), reverse=True)
_meaning_map = {v: k for k, v in _meaning_items}
_meaning_re = (
    re.compile('|'.join(re.escape(v) for _, v in _meaning_items))
    if _meaning_items else None
)


def _apply_outside_protected(text: str, transform) -> str:
    if not text:
        return text
    parts = _protected_re.split(text)
    # Odd indices are protected matches (code blocks, inline code, URLs).
    for i in range(0, len(parts), 2):
        if parts[i]:
            parts[i] = transform(parts[i])
    return ''.join(parts)


def trim_command(text: str) -> str:
    """
    before: /command@botname text
    before: /command text
    after: text
    """
    if ' ' in text or '\n' in text:
        cmd = cmd_pattern.match(text)
        while cmd:
            text = text[cmd.end():]
            cmd = cmd_pattern.match(text)
        return text
    if text.startswith('/'):
        return ''
    return text


def trim_starting_username(text: str) -> str:
    """
    before: @Gemini: text
    after: text
    """
    match = username_re.match(text)
    if match:
        text = text[match.end():]
    return text


def unparse_markdown(message: Message) -> str:
    """Plain text with its entities written back as markdown."""
    return markdown.unparse(message.message, message.entities)


def process_message(message: Message) -> str:
    if getattr(message, 'rich_message', None) is not None:
        from func.chat.rich import extract_rich_message_text

        rich_text = extract_rich_message_text(message.rich_message)
        if rich_text:
            return trim_command(rich_text)
    text = unparse_markdown(message) if message.entities else message.raw_text
    return trim_command(text or '')


def bot_to_gpt(text: str) -> str:
    def _sub(seg: str) -> str:
        if _slang_re is not None:
            seg = _slang_re.sub(lambda m: _slang_map[m.group(1).lower()], seg)
        for username, nicks in nicknames.items():
            for nick in nicks:
                if nick.lower() in seg.lower():
                    seg = re.sub(re.escape(nick), f'@{username}', seg, flags=re.IGNORECASE)
                    break
        return seg

    return _apply_outside_protected(text, _sub)


def gpt_to_bot(text: str) -> str:
    def _sub(seg: str) -> str:
        if _meaning_re is not None:
            seg = _meaning_re.sub(lambda m: _meaning_map[m.group(0)], seg)
        for username, nicks in nicknames.items():
            if nicks and f'@{username}' in seg:
                seg = seg.replace(f'@{username}', nicks[0])
        return seg

    return _apply_outside_protected(text, _sub)


def speaker_name(message: Message) -> str:
    """How to address whoever wrote a message in the GPT thread."""
    sender = message.sender
    if sender:
        return sender.username or sender.first_name or str(message.sender_id)
    return str(message.sender_id)


def gen_thread(
    dialogue: list[Message],
    *,
    override_last_text: Optional[str] = None,
    custom_inst: Optional[str] = None,
) -> list[dict]:
    """Convert a Telegram reply chain into OpenAI-style chat messages."""
    # only keep messages sent by an actual user or bot
    dialogue = [m for m in dialogue if m and m.sender_id and m.sender_id > 0]
    if not dialogue:
        return []
    dialogue = dialogue[-max_dialog:]

    user_ids = {m.sender_id for m in dialogue} | {info.self_id}
    multiuser = len(user_ids) > 2

    system_content = custom_inst or gpt_inst
    if multiuser:
        system_content += '\n' + multiuser_inst

    thread = [{'role': 'system', 'content': system_content}]
    last_idx = len(dialogue) - 1

    for idx, message in enumerate(dialogue):
        if idx == last_idx and override_last_text is not None:
            text = override_last_text.strip()
        else:
            if not message.raw_text and getattr(message, 'rich_message', None) is None:
                continue
            text = process_message(message)

        if not text:
            continue

        if message.sender_id == info.self_id:
            role = 'assistant'
            prefix = f'{assistant_username}: '
        else:
            role = 'user'
            prefix = f'@{speaker_name(message)}: '

        cleaned = bot_to_gpt(text)
        content = prefix + cleaned if multiuser else cleaned
        thread.append({'role': role, 'content': content})

    for m in thread[1:]:
        logging.info(f"[func_chat]\t{m['role']}: {m['content'][:200]}")
    return thread
