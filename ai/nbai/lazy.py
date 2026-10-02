"""
Models that load on first use and leave memory again when idle.

This replaces the old frontend/backend pair, where an always-on aiohttp
process spawned the whisper server on demand and that server shut itself down
after ten idle minutes. One process now serves everything; what used to be
the backend's lifetime is the lifetime of the model object inside it.
"""

import asyncio
import ctypes
import gc
import logging
import time
from contextlib import asynccontextmanager
from typing import Callable, Generic, TypeVar


T = TypeVar('T')
log = logging.getLogger(__name__)


class LoadError(RuntimeError):
    """The model could not be loaded; the service is up, this part is not."""


try:
    _libc = ctypes.CDLL('libc.so.6')
except OSError:
    _libc = None


def release_memory():
    """
    Give freed heap back to the OS.

    Dropping a model frees its buffers, but glibc keeps freed arena pages for
    reuse, so without this the process would still look multi-gigabyte for
    no reason.
    """
    gc.collect()
    if _libc is not None:
        _libc.malloc_trim(0)


class LazyModel(Generic[T]):
    def __init__(self, name: str, loader: Callable[[], T], idle_unload: float, workers: int = 1):
        self.name = name
        self._loader = loader
        self._idle_unload = idle_unload
        self._slots = asyncio.Semaphore(workers)
        self._workers = workers
        self._load_lock = asyncio.Lock()
        self._model = None
        self._busy = 0
        self._last_used = time.monotonic()
        self.loaded_at = None
        self.load_seconds = None
        self.error = None

    @asynccontextmanager
    async def use(self):
        """Borrow the model, loading it first if needed. Waits for a free worker."""
        async with self._slots:
            # counted before the load, so the reaper never drops a model that
            # a caller is waiting on
            self._busy += 1
            try:
                model = await self._ensure_loaded()
                yield model
            finally:
                self._busy -= 1
                # counted from when the work finished, so a long job cannot
                # be cut short by the idle timer part way through
                self._last_used = time.monotonic()

    async def _ensure_loaded(self) -> T:
        if self._model is not None:
            return self._model
        async with self._load_lock:
            if self._model is None:
                log.info(f'Loading {self.name}')
                t = time.monotonic()
                try:
                    self._model = await asyncio.to_thread(self._loader)
                except Exception as e:
                    log.exception(f'Could not load {self.name}')
                    self.error = f'{type(e).__name__}: {e}'
                    raise LoadError(f'{self.name} unavailable: {self.error}') from e
                self.error = None
                self.load_seconds = round(time.monotonic() - t, 1)
                self.loaded_at = time.time()
                log.info(f'Loaded {self.name} in {self.load_seconds}s')
        return self._model

    def unload(self):
        if self._model is None:
            return
        log.info(f'Unloading {self.name}')
        self._model = None
        self.loaded_at = None
        release_memory()

    async def reap_forever(self):
        """Drop the model once it has gone unused for idle_unload seconds."""
        while True:
            idle = time.monotonic() - self._last_used
            if self._model is not None and not self._busy and idle >= self._idle_unload:
                self.unload()
                idle = 0
            await asyncio.sleep(max(5.0, self._idle_unload - idle))

    def status(self) -> dict:
        return {
            'loaded': self._model is not None,
            'busy': self._busy,
            'workers': self._workers,
            'idle_seconds': round(time.monotonic() - self._last_used),
            'load_seconds': self.load_seconds,
            'error': self.error,
        }
