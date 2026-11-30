from typing import Optional
from gpt.data import voice_tag
from bot.session import msg_store
from func.voice import react_voice
from share.auth import ensure_auth
from func.chat.core import chat_core
from func.gemini.cmd import is_gemini_allowed, reply_gemini
from func.gemini.store import gemini_store
from telethon.tl.custom import Message
from common import info
from common.info import username


async def replied_chat(event, override_text: Optional[str] = None) -> Optional[Message]:
    msg_store.add(event.message)
    return await chat_core(event.client, event.message, override_text=override_text)


@ensure_auth
async def process_msg(event) -> Optional[Message]:
    if event.sender_id == info.self_id:
        return None

    message = event.message
    text = message.raw_text
    if text:
        if text.startswith('/'):
            return None

        reply = await message.get_reply_message()
        if reply and is_gemini_allowed(event):
            bound = gemini_store.find_binding(event.chat_id, reply.id)
            if bound is not None:
                return await reply_gemini(event, bound)
        if reply and reply.sender_id == info.self_id:
            reply_text = reply.raw_text or ''
            if voice_tag in reply_text:
                return None
            return await replied_chat(event)

        mention = f'@{username}'
        if text.startswith(mention) or text.endswith(mention):
            cleaned = text.replace(mention, '').strip()
            if cleaned or message.reply_to_msg_id:
                return await replied_chat(event, override_text=cleaned)
            return None

    media = message.voice or message.video_note
    if media:
        forward = message.forward
        if (
            not forward  # not forwarded
            or forward.sender_id  # forwarded, but can be checked
        ):
            # if forwarded by a user with hidden identity, i.e. message.forward exists
            # but carries no sender, then @ensure_auth cannot ensure both executor and
            # original sender are authenticated
            return await react_voice(event)
    return None
