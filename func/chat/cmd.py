from typing import Optional
from telethon.tl.custom import Message

from bot.session import msg_store
from func.chat.core import chat_core, get_last_n_messages, no_input
from gpt.tools import trim_command
from share.auth import ensure_auth


@ensure_auth
async def command_chat(event) -> Optional[Message]:
    message = event.message
    if no_input(message):
        command_handle = message.raw_text.split()[0].split('@')[0].lower()
        return await message.reply(f'{command_handle} 不支持无输入调用。')

    text = trim_command(message.raw_text).strip()
    override_text: Optional[str] = None
    status_text = ''

    if text.isdigit() and 2 < int(text) < 99:
        count = int(text)
        last_n_messages = await get_last_n_messages(event.client, message, count)
        override_text = '\n'.join(
            m.raw_text.strip() for m in last_n_messages if m.raw_text and m.raw_text.strip()
        )
        status_text = f'正在读取之前的 {count} 条消息…'

    msg_store.add(message)
    return await chat_core(
        event.client,
        message,
        override_text=override_text,
        status_text=status_text,
    )
