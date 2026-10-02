import io
import os
import uuid
import logging
from contextlib import asynccontextmanager

import cv2
import httpx
import numpy as np
from fastapi import HTTPException, UploadFile

from nbai.config import settings


log = logging.getLogger(__name__)

DOWNLOAD_CHUNK = 64 * 1024
DOWNLOAD_TIMEOUT = httpx.Timeout(600, connect=15)

# Telegram does not care, but plenty of hosts reject a library user agent
# outright (Wikimedia answers 403), and the endpoints take any URL.
DOWNLOAD_HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 '
        '(KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36'
    )
}


def _extension(url: str, headers) -> str:
    """
    A safe file extension for the download.

    PyAV sniffs the container from its contents rather than the name, so this
    is not load-bearing -- but a suffix keeps scratch files readable in a log,
    and only a short alphanumeric one is accepted.
    """
    name = url.split('/')[-1].split('?')[0]
    ext = name.rsplit('.', 1)[-1] if '.' in name else ''

    if not ext:
        disposition = headers.get('Content-Disposition', '')
        if 'filename=' in disposition:
            filename = disposition.split('filename=')[-1].strip('"; ')
            ext = filename.rsplit('.', 1)[-1] if '.' in filename else ''

    if ext and len(ext) <= 8 and ext.isalnum():
        return '.' + ext.lower()
    return ''


def _too_big(limit: int) -> HTTPException:
    return HTTPException(413, f'input is over {limit // (1024 * 1024)} MiB')


async def _stream(url: str, limit: int):
    """Yield (response, chunk) pairs, refusing anything over `limit` bytes."""
    async with httpx.AsyncClient(timeout=DOWNLOAD_TIMEOUT, follow_redirects=True) as client:
        async with client.stream('GET', url, headers=DOWNLOAD_HEADERS) as resp:
            if resp.status_code != 200:
                raise HTTPException(502, f'download failed: HTTP {resp.status_code}')
            written = 0
            async for chunk in resp.aiter_bytes(DOWNLOAD_CHUNK):
                written += len(chunk)
                if written > limit:
                    raise _too_big(limit)
                yield resp, chunk


async def fetch_bytes(url: str = '', upload: UploadFile | None = None, limit: int = 0) -> bytes:
    """An uploaded file or a URL, read into memory. For images."""
    limit = limit or settings.max_image_bytes
    if upload is not None:
        data = await upload.read(limit + 1)
        if len(data) > limit:
            raise _too_big(limit)
        return data
    parts = []
    try:
        async for _, chunk in _stream(url, limit):
            parts.append(chunk)
    except httpx.HTTPError as e:
        raise HTTPException(502, f'download failed: {type(e).__name__}: {e}')
    return b''.join(parts)


@asynccontextmanager
async def fetch_file(url: str = '', upload: UploadFile | None = None, limit: int = 0):
    """
    An uploaded file or a URL, as a path on the RAM disk for the duration of
    the block. For audio, which can run to hundreds of megabytes.

    The file goes away however the block is left: tmp_dir is /dev/shm, so a
    leaked scratch file is leaked memory.
    """
    limit = limit or settings.max_audio_bytes
    os.makedirs(settings.tmp_dir, exist_ok=True)
    base = os.path.join(settings.tmp_dir, str(uuid.uuid4()))
    path = ''
    try:
        if upload is not None:
            path = base + _extension(upload.filename or '', {})
            written = 0
            with open(path, 'wb') as f:
                while chunk := await upload.read(DOWNLOAD_CHUNK):
                    written += len(chunk)
                    if written > limit:
                        raise _too_big(limit)
                    f.write(chunk)
        else:
            f = None
            try:
                async for resp, chunk in _stream(url, limit):
                    if f is None:
                        path = base + _extension(url, resp.headers)
                        f = open(path, 'wb')
                    f.write(chunk)
            except httpx.HTTPError as e:
                raise HTTPException(502, f'download failed: {type(e).__name__}: {e}')
            finally:
                if f is not None:
                    f.close()
            if not path:
                raise HTTPException(502, 'download failed: empty response')
        yield path
    finally:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError as e:
                log.warning(f'Could not delete {path}: {e}')


def decode_image(data: bytes) -> np.ndarray:
    """BGR pixels from anything OpenCV or Pillow can read."""
    img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_UNCHANGED)
    if img is None:
        # GIF and friends
        from PIL import Image
        try:
            pil = Image.open(io.BytesIO(data))
            pil.seek(0)
            img = cv2.cvtColor(np.asarray(pil.convert('RGBA')), cv2.COLOR_RGBA2BGRA)
        except Exception as e:
            raise ValueError(f'not an image: {e}')
    if img.dtype != np.uint8:
        img = cv2.convertScaleAbs(img, alpha=255.0 / max(1, int(img.max())))
    if img.ndim == 2:
        return cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    if img.shape[2] == 4:
        # Transparency over white. Read as plain colour instead, a transparent
        # PNG comes out black wherever it is see-through -- and so does any
        # black text drawn on it.
        alpha = img[:, :, 3:4].astype(np.float32) / 255
        white = np.full_like(img[:, :, :3], 255, dtype=np.float32)
        return (img[:, :, :3] * alpha + white * (1 - alpha)).astype(np.uint8)
    return img
