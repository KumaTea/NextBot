"""Runtime configuration from environment variables."""

import os


CDP_HOST = os.getenv("CDP_HOST", "127.0.0.1")
CDP_PORT = int(os.getenv("CDP_PORT", "9222"))

LISTEN_HOST = os.getenv("LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.getenv("LISTEN_PORT", "12002"))

API_TOKEN = os.getenv("API_TOKEN", "").strip()
NOVNC_URL = os.getenv("NOVNC_URL", "http://10.3.4.2:6080/").strip()
DEFAULT_TIMEOUT = int(os.getenv("DEFAULT_TIMEOUT", "600"))
DEFAULT_SEARCH_GOOGLE = os.getenv("DEFAULT_SEARCH_GOOGLE", "true").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)
