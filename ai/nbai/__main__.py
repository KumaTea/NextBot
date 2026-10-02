"""`uv run python -m nbai` -- serve on the host and port from the settings."""

import uvicorn

from nbai.config import settings


uvicorn.run('nbai.app:app', host=settings.host, port=settings.port)
