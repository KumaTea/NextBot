"""
Settings, from `config.toml` next to this package and then the environment.

Every key can be overridden from the environment with an NBAI_ prefix, nested
keys joined by a double underscore: NBAI_PORT=12002, NBAI_WHISPER__DEVICE=CPU.
NBAI_CONFIG points at a different file.
"""

import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)


ROOT = Path(__file__).resolve().parent.parent
CONFIG_FILE = Path(os.environ.get('NBAI_CONFIG') or ROOT / 'config.toml')


class WhisperSettings(BaseModel):
    # 'openvino' runs on the DG1 (or on the CPU with device = 'CPU');
    # 'faster-whisper' is CTranslate2, CPU only.
    backend: Literal['openvino', 'faster-whisper'] = 'openvino'
    device: str = 'GPU'
    # A Hugging Face repo or a local directory; '' is the backend's default,
    # OpenVINO/whisper-large-v3-turbo-int8-ov or large-v3-turbo.
    model: str = ''
    # faster-whisper only. 0 is half the logical CPUs, i.e. the physical cores.
    cpu_threads: int = 0
    # Transcriptions that may run at once. On OpenVINO each one is a separate
    # copy of the model in memory.
    workers: int = 1
    # Seconds without a request before the model is dropped from memory.
    idle_unload: int = 600
    # OpenVINO only: keep the GPU-compiled model on disk (cache_dir/whisper).
    # It is a second copy of the weights, ~0.9 GB for int8, and takes a load
    # from ~3.5 s to ~1.4 s. Off: the GPU driver's own kernel cache
    # (~/.cache/neo_compiler_cache, a few MB) already does most of the work.
    compile_cache: bool = False
    # Traditional -> Simplified for Chinese transcripts, '' to keep the model's
    # output. 't2s' only changes the script (軟體 -> 软体); 'tw2sp' also moves
    # vocabulary to mainland usage (軟體 -> 软件).
    opencc: str = 't2s'


class OCRSettings(BaseModel):
    # OpenVINO on the CPU, always: RapidOCR's OpenVINO engine compiles for
    # nothing else, and the DG1 was slower anyway (see README).
    model: Literal['ppocrv6-small', 'ppocrv6-tiny', 'ppocrv5'] = 'ppocrv6-small'
    workers: int = 2
    idle_unload: int = 600
    # Larger images are scaled down to this before OCR (boxes come back in
    # the original's coordinates). Telegram's own photo limit is 2560.
    max_side: int = 2560
    # Next to an LLM's description, OCR text shorter than this (not counting
    # whitespace) is left out of the combined answer: a watermark, a
    # username, a stray UI label. OCR on its own always returns everything.
    min_chars_with_llm: int = 10
    # How the OpenAI/Anthropic/Gemini-shaped chat routes use OCR on images:
    # 'context' hands the text to the LLM as a note and returns its answer
    # alone; 'append' tags it on after the answer, as /v1/ocr/llm does;
    # 'off' is a plain LLM proxy. A request can pick with X-NBAI-OCR.
    # Measured on MaiBot's own prompts: 'append' broke answers that must be
    # exactly 是/否 or a tag list and blew 100-char descriptions up to ~570;
    # 'context' kept every format and used the text more precisely.
    chat_mode: Literal['context', 'append', 'off'] = 'context'


# What /v1/ocr/llm asks when the request brings no prompt of its own. Local
# OCR reads the text alongside, so this is about everything else.
DEFAULT_PROMPT = (
    'Describe what this image shows: the subject, the setting and any notable '
    'details. If it contains text, say what the text is about. Plain text, '
    'no Markdown.'
)


class LLMProvider(BaseModel):
    """Any OpenAI-compatible chat completions endpoint that takes images."""
    name: str
    base_url: str
    api_key: str = ''
    # used when a request names this provider, or names no model at all
    model: str
    # Glob patterns of model names to route here as they are, e.g.
    # ["gemini-*"]. A name no provider claims goes to the first one, as is.
    models: list[str] = Field(default_factory=list)
    prompt: str = DEFAULT_PROMPT
    timeout: float = 90
    # merged into the request as-is, e.g. {reasoning_effort = "low"}
    extra_body: dict = Field(default_factory=dict)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix='NBAI_',
        env_nested_delimiter='__',
        toml_file=CONFIG_FILE,
        extra='ignore',
    )

    host: str = '0.0.0.0'
    port: int = 12001
    # if set, every request but /health needs `Authorization: Bearer <token>`
    api_token: str = ''

    # OpenVINO's compiled-model cache. Compiling for the GPU takes seconds;
    # loading a cached blob takes milliseconds.
    cache_dir: Path = Path.home() / '.cache' / 'nbai'
    # downloads land here; a RAM disk, so leaks are leaked memory
    tmp_dir: Path = Path('/dev/shm/nbai')
    max_audio_bytes: int = 512 * 1024 * 1024
    max_image_bytes: int = 32 * 1024 * 1024

    whisper: WhisperSettings = WhisperSettings()
    ocr: OCRSettings = OCRSettings()
    # the first one is the default for /v1/ocr/llm
    llm: list[LLMProvider] = []

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ):
        # environment over file over defaults
        return init_settings, env_settings, TomlConfigSettingsSource(settings_cls)


settings = Settings()
