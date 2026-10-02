import random
import logging
from typing import Optional

from func import ai
from share.auth import ensure_auth
from gpt.data import thinking_emojis
from telethon.tl.custom import Message


# Telegram's limit, less room for the cut marker
max_text = 4000


def find_image(message: Optional[Message]):
    """A photo, or an image sent as a file (static stickers included), or None."""
    if not message:
        return None
    if message.photo:
        return message.photo
    document = message.document
    if document and (document.mime_type or '').startswith('image/'):
        return document
    return None


def fit(text: str) -> str:
    return text if len(text) <= max_text else text[:max_text] + '\n……'


async def image_command(event, run, empty: str) -> Message:
    """
    Shared by /ocr and /cap: find the image, show we are on it, and put the
    result -- or why there is none -- in the same message.
    """
    reply = await event.get_reply_message()
    media = find_image(reply) or find_image(event.message)
    if not media:
        return await event.reply('请回复一张图片。')

    inform = await event.reply(random.choice(thinking_emojis) + '👀')
    try:
        text = (await run(media)).strip()
    except ai.TooBig as e:
        return await inform.edit(f'图片太大了捏（{e}）')
    except Exception:
        logging.exception('[func_image]\tRecognition failed')
        return await inform.edit('识别失败了捏')
    # raw text: OCR output is full of the characters markdown would eat
    return await inform.edit(fit(text) if text else empty, parse_mode=None)


@ensure_auth
async def command_ocr(event) -> Message:
    """/ocr -- the text in the replied-to image."""
    return await image_command(event, ai.ocr, '没有识别到文字捏')
