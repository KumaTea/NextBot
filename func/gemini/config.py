"""Configuration and command mapping for Gemini Web chat."""

from __future__ import annotations

from typing import Optional

from bot.session import config
from common import info


GEMINI_USER_ID = info.kuma_id  # 5273618487 (@realKumaTea)
GEMINI_GROUP_ID = info.sync_group_id  # -1001932978232

_section = config['gemini'] if config.has_section('gemini') else {}


def _str_opt(name: str, default: str) -> str:
    val = _section.get(name) if hasattr(_section, 'get') else None
    return val.strip() if isinstance(val, str) and val.strip() else default


def _int_opt(name: str, default: int) -> int:
    try:
        return int(_section.get(name, default))
    except (TypeError, ValueError):
        return default


BRIDGE_ENDPOINT = _str_opt('endpoint', 'http://10.3.4.2:12002').rstrip('/')
BRIDGE_TOKEN = _str_opt('token', '')
BRIDGE_TIMEOUT = _int_opt('timeout', 600)
COLLAPSE_CHARS = _int_opt('collapse_chars', 1000)
TELEGRAPH_CHARS = _int_opt('telegraph_chars', 2000)

# command -> (model, effort, human-readable label)
COMMAND_SPECS: dict[str, tuple[str, Optional[str], str]] = {
    'gemini': ('auto', None, 'Auto'),
    'h': ('hydrogen', 'high', 'Hydrogen · High'),
    'hh': ('hydrogen', 'high', 'Hydrogen · High'),
    'hhi': ('hydrogen', 'high', 'Hydrogen · High'),
    'hm': ('hydrogen', 'medium', 'Hydrogen · Medium'),
    'hmi': ('hydrogen', 'medium', 'Hydrogen · Medium'),
    'hl': ('hydrogen', 'low', 'Hydrogen · Low'),
    'hlo': ('hydrogen', 'low', 'Hydrogen · Low'),
    'ne': ('neon', 'medium', 'Neon · Medium'),
    'nem': ('neon', 'medium', 'Neon · Medium'),
    'nemi': ('neon', 'medium', 'Neon · Medium'),
    'neh': ('neon', 'high', 'Neon · High'),
    'nehi': ('neon', 'high', 'Neon · High'),
    'nel': ('neon', 'low', 'Neon · Low'),
    'nelo': ('neon', 'low', 'Neon · Low'),
}


def format_model_label(model: str, effort: Optional[str]) -> str:
    """Format a human-readable model + effort badge."""
    name = {'auto': 'Auto', 'hydrogen': 'Hydrogen', 'neon': 'Neon'}.get(model, model)
    if effort:
        return f'{name} · {effort.capitalize()}'
    return name
