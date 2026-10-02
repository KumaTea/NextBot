import uuid
import random
import asyncio
from typing import Callable
from common.info import max_dialog
from telethon.tl.custom import Message
from telethon.errors import FloodWaitError
from telethon import TelegramClient as Client
from bot.session import bot, logging, msg_store


# Telegram hands back a wait longer than this when it really means "stop"; a
# handler that slept through it would be stuck for the whole period.
max_flood_wait = 120  # seconds


async def get_message(chat_id: int, msg_id: int, client: Client = bot) -> Message:
    msg = msg_store.get(chat_id, msg_id)
    if not msg:
        msg = await client.get_messages(chat_id, ids=msg_id)
        msg_store.add(msg)
        logging.info(f'[tg_tools]\t\tGet message {msg_id} via API')
    else:
        logging.info(f'[tg_tools]\t\tGet message {msg_id} via cache')
    return msg


async def get_dialog(client: Client, message: Message) -> list[Message]:
    dialog = [message]
    msg = message
    dialog_count = 0
    while msg and msg.reply_to_msg_id:
        reply = await get_message(msg.chat_id, msg.reply_to_msg_id, client)
        if not reply:
            break
        dialog.insert(0, reply)
        msg = reply
        dialog_count += 1
        if dialog_count >= max_dialog:
            break
    return dialog


def gen_uuid(length: int = 4) -> str:
    """
    Generate a random UUID string.
    :param length: The length of the UUID string.
    :return: A random UUID string.
    """
    return str(uuid.uuid4())[:length]


def retry_on_flood(tries: int = 1):
    """
    Retry the function after the flood wait time.

    :param tries: How many *retries* to make, so `tries=1` means two attempts
        in total. Waits longer than `max_flood_wait` are re-raised rather than
        slept through.
    """
    def decorator(func: Callable):
        async def wrapper(*args, **kwargs):
            # tries counts retries, so the first attempt is on top of it
            for attempt in range(tries + 1):
                try:
                    return await func(*args, **kwargs)
                except FloodWaitError as e:
                    if attempt >= tries or e.seconds > max_flood_wait:
                        raise
                    wait_time = e.seconds + 1 + random.random()
                    logging.warning(
                        f'[tg_tools]\t\tFlood wait of {func.__name__} '
                        f'for {wait_time:.1f} seconds'
                    )
                    await asyncio.sleep(wait_time)
        return wrapper
    return decorator
