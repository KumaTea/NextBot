"""
Speech to text with Whisper large-v3-turbo, on OpenVINO (the DG1, or the
CPU) or on faster-whisper (CTranslate2, CPU).

Both backends get the same input: PyAV decodes whatever container arrives,
and silence is cut out by the Silero VAD before the model sees it -- silence
is where whisper invents things. faster-whisper does that pass itself; for
OpenVINO it is borrowed from faster-whisper, so the two behave alike.
"""

import logging
import os
import queue
import time
from dataclasses import dataclass

import numpy as np

from nbai.config import WhisperSettings, settings


log = logging.getLogger(__name__)

SAMPLE_RATE = 16000
DEFAULT_MODELS = {
    'openvino': 'OpenVINO/whisper-large-v3-turbo-int8-ov',
    'faster-whisper': 'large-v3-turbo',
}

# Chinese only. The same conversion over Japanese would rewrite kanji that were
# never Traditional Chinese to begin with.
SIMPLIFY_LANGUAGES = {'zh'}


@dataclass
class Transcript:
    text: str
    language: str | None
    duration: float
    elapsed: float


def decode(path: str) -> np.ndarray:
    """
    16 kHz mono float32 from anything PyAV can open.

    No probing for a video stream and no ffmpeg pass to strip one out: PyAV
    opens the container and decodes stream `audio=0` from it, so an mp4 is
    handled exactly like an ogg.
    """
    from faster_whisper.audio import decode_audio
    return decode_audio(path, sampling_rate=SAMPLE_RATE)


def speech_only(audio: np.ndarray) -> np.ndarray:
    """The speech in `audio`, joined, per faster-whisper's default VAD settings."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps
    stamps = get_speech_timestamps(audio, VadOptions())
    if not stamps:
        return audio[:0]
    return np.concatenate([audio[s['start']:s['end']] for s in stamps])


def _model_dir(repo: str) -> str:
    """A local directory as-is, else the Hugging Face cache, else a download."""
    if os.path.isdir(repo):
        return repo
    from huggingface_hub import snapshot_download
    try:
        path = snapshot_download(repo, local_files_only=True)
        # optimum-intel fetches only the files it needs, which leaves a cached
        # snapshot without the tokenizer IRs openvino-genai insists on
        if os.path.exists(os.path.join(path, 'openvino_tokenizer.xml')):
            return path
    except Exception:  # noqa -- not cached
        pass
    log.info(f'Downloading {repo}')
    return snapshot_download(repo)


def pick_device(wanted: str) -> str:
    """`wanted` if OpenVINO can see it, else the CPU -- loudly."""
    import openvino as ov
    available = ov.Core().available_devices
    if wanted.split('.')[0].upper() in {d.split('.')[0] for d in available}:
        return wanted
    log.warning(f'OpenVINO device {wanted} is not available (have {available}); using CPU')
    return 'CPU'


class OpenVINOWhisper:
    def __init__(self, cfg: WhisperSettings):
        import openvino_genai
        path = _model_dir(cfg.model or DEFAULT_MODELS['openvino'])
        self.device = pick_device(cfg.device)
        props = {'CACHE_DIR': str(settings.cache_dir / 'whisper')} if cfg.compile_cache else {}
        # A pipeline is not safe to share between threads, so each worker
        # gets its own -- which on the GPU is its own copy in VRAM.
        self._pipes = queue.SimpleQueue()
        for _ in range(max(1, cfg.workers)):
            self._pipes.put(openvino_genai.WhisperPipeline(path, self.device, **props))

    def __call__(self, audio: np.ndarray, language: str | None = None,
                 prompt: str | None = None) -> tuple[str, str | None]:
        speech = speech_only(audio)
        if not len(speech):
            return '', None
        hints = {}
        if language:
            hints['language'] = f'<|{language}|>'
        if prompt:
            hints['initial_prompt'] = prompt
        pipe = self._pipes.get()
        try:
            # timestamps on: that is what lets the pipeline walk audio longer
            # than one 30 s window and hand the pieces back as chunks
            r = pipe.generate(speech, task='transcribe', return_timestamps=True, **hints)
        finally:
            self._pipes.put(pipe)
        chunks = getattr(r, 'chunks', None) or []
        text = ' '.join(c.text.strip() for c in chunks) if chunks else r.texts[0]
        language = (getattr(r, 'language', None) or '').strip('<|>') or None
        return text.strip(), language


class FasterWhisper:
    def __init__(self, cfg: WhisperSettings):
        from faster_whisper import WhisperModel
        self.device = 'CPU'
        # CTranslate2 defaults to 4 threads whatever the machine has. One per
        # physical core, not per logical CPU: a hyper-thread shares its
        # core's vector units, so it adds no arithmetic -- only another share
        # of every barrier to wait on. 28 threads took 34.5 s where 14 took
        # 20.9 s on the E5-2680 v4. Half the logical CPUs is the physical
        # cores wherever there is SMT, which on x86 servers is nearly always.
        threads = cfg.cpu_threads or max(1, (os.cpu_count() or 8) // 2)
        # CTranslate2 quantises at load time, so the published float16
        # checkpoint is taken as-is and runs int8 with float32 activations
        self._model = WhisperModel(
            cfg.model or DEFAULT_MODELS['faster-whisper'],
            device='cpu', compute_type='int8',
            cpu_threads=threads, num_workers=max(1, cfg.workers),
        )

    def __call__(self, audio: np.ndarray, language: str | None = None,
                 prompt: str | None = None) -> tuple[str, str | None]:
        segments, info = self._model.transcribe(
            audio,
            language=language or None,
            initial_prompt=prompt or None,
            vad_filter=True,
            # The previous window is not fed back in as a prompt: it costs a
            # little consistency across window boundaries and buys immunity
            # from the repetition loops long audio otherwise falls into.
            condition_on_previous_text=False,
        )
        # `transcribe` hands back a generator and decodes nothing until it is
        # walked, so this join is where the time actually goes.
        text = ' '.join(s.text.strip() for s in segments)
        return text.strip(), info.language


class Whisper:
    """The configured backend plus what happens around it."""

    def __init__(self, cfg: WhisperSettings):
        backend = OpenVINOWhisper if cfg.backend == 'openvino' else FasterWhisper
        self._backend = backend(cfg)
        self.device = self._backend.device
        self._simplify = None
        if cfg.opencc:
            # Whether a Chinese transcript comes back Traditional or Simplified
            # is the model's call, and not a stable one. Converting the
            # finished text is deterministic and costs microseconds.
            from opencc import OpenCC
            self._simplify = OpenCC(cfg.opencc)

    def transcribe_file(self, path: str, language: str | None = None,
                        prompt: str | None = None) -> Transcript:
        """
        The blocking part, to be run off the event loop. `language` (ISO 639-1)
        skips detection; `prompt` is a hint of vocabulary or style. ValueError
        means the file is not something PyAV can get audio out of.
        """
        try:
            audio = decode(path)
        except Exception as e:  # av.error.* -- a bad file, not a bad service
            raise ValueError(f'no audio could be decoded: {e}') from e
        t = time.perf_counter()
        text, language = self._backend(audio, language, prompt)
        elapsed = time.perf_counter() - t
        if self._simplify and language in SIMPLIFY_LANGUAGES:
            text = self._simplify.convert(text)
        duration = len(audio) / SAMPLE_RATE
        speed = f', {duration / elapsed:.1f}x' if elapsed else ''
        log.info(f'Transcribed {duration:.0f}s {language} in {elapsed:.2f}s{speed}: {text[:200]}')
        return Transcript(text, language, round(duration, 2), round(elapsed, 3))
