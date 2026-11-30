import logging
import configparser
from typing import Optional

import aiohttp
from bot.store import MsgStore
from telethon import TelegramClient
from openai import AsyncClient as aiClient


logging.basicConfig(
    format='%(asctime)s %(levelname)-8s %(message)s',
    level=logging.INFO,
    datefmt='%Y-%m-%d %H:%M:%S')

config = configparser.ConfigParser()
config.read('config.ini')

BOT_TOKEN = config['tg']['bot_token']

bot = TelegramClient(
    'rbsk',
    int(config['tg']['api_id']),
    config['tg']['api_hash'],
)

# `max_retries=0`: failover across free-tier models is handled by `gpt.core`
# and `gpt.limits`, so the SDK should not stall retrying a rate-limited model.
gpt = aiClient(
    api_key=config['openai']['api_key'],
    base_url=config['openai']['endpoint'],
    max_retries=0,
)

msg_store = MsgStore(client=bot)

_http_session: Optional[aiohttp.ClientSession] = None


def get_http_session() -> aiohttp.ClientSession:
    """Return a shared aiohttp session, created lazily on the active event loop."""
    global _http_session
    if _http_session is None or _http_session.closed:
        _http_session = aiohttp.ClientSession()
    return _http_session


async def close_http_session():
    global _http_session
    if _http_session is not None and not _http_session.closed:
        await _http_session.close()
    _http_session = None
