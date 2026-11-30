"""Entrypoint for `python -m bridge`."""

import uvicorn

from bridge.config import LISTEN_HOST, LISTEN_PORT


def main() -> None:
    uvicorn.run(
        "bridge.server:app",
        host=LISTEN_HOST,
        port=LISTEN_PORT,
        log_level="info",
    )


if __name__ == "__main__":
    main()
