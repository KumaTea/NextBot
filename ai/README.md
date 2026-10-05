# NextBot AI service

Speech to text and OCR for the bot, served over HTTP from the `ai` host
(10.3.3.6), on its Intel DG1 where that pays off. Separate from the bot: its
own project, venv and machine.

```
uv run python -m nbai          # serves on config's host:port, 12001 by default
```

Interactive API docs: `http://10.3.3.6:12001/docs`.

## API

| | |
|---|---|
| `GET /health` | status, and whether each model is loaded |
| `GET /transcribe?url=` | the bot's original call: plain-text transcript |
| `POST /v1/transcribe` | `file` or `url`, optional `language`, `prompt` → `{text, language, duration, elapsed, device}` |
| `POST /v1/ocr` | `file` or `url` → `{text, lines: [{text, score, box}], width, height, elapsed, model, device}` |
| `POST /v1/ocr/llm` | `file` or `url`, optional `provider`, `prompt` → `{text, ocr, llm, errors}` |

POST bodies are form fields (`multipart/form-data` for an upload,
`application/x-www-form-urlencoded` is enough for a `url`). Non-2xx means
failure; the body's `detail` says why. Audio of any length works: the
pipeline walks Whisper's 30 s windows itself.

`/v1/ocr/llm` runs PP-OCR and a multimodal LLM on the same image at the same
time. `text` is both in one:

```
[LLM] A blue book cover, a gold art-deco face over a fairground ...

[OCR] F. SCOTT FITZGERALD
THE GREAT GATSBY
```

-- or the LLM's answer alone when OCR finds no text, or `[OCR] ...` alone when
the LLM fails. Each half fails on its own (`errors` says which); the answer is
502 only if both did. The LLM gets the image inline, never a link: a Telegram
file link carries the bot token.

### As an OpenAI, Anthropic or Gemini API

The same recognition, in each vendor's own request and response shape, so a
client switches over by changing its base URL and nothing else. Tested with
the official `openai`, `anthropic` and `google-genai` SDKs.

| SDK | base URL | routes |
|---|---|---|
| OpenAI | `http://10.3.3.6:12001/v1` | `chat/completions`, `audio/transcriptions`, `models` |
| Anthropic | `http://10.3.3.6:12001` | `/v1/messages` |
| Gemini | `http://10.3.3.6:12001` | `/v1beta/models/{model}:generateContent`, `:streamGenerateContent` |

- Images in the last user message are read by PP-OCR first, and the text goes
  to the upstream LLM as a note beside the image; the reply is the LLM's alone,
  in whatever format the prompt asked for. (Tagging `[OCR] ...` on after the
  answer, as `/v1/ocr/llm` does, broke MaiBot prompts that must answer exactly
  是/否 or a tag list, and quintupled its 100-character image descriptions.)
  `chat_mode` in `[ocr]`, or an `X-NBAI-OCR: context|append|off` header, picks
  another way. No images: a plain LLM proxy.
- `model` is passed upstream as named (`gemini-3.8-flash-high` reaches the
  upstream as exactly that), routed by the `[[llm]]` entries' `models`
  patterns. A provider's own name picks it with its configured model. `ocr`
  is local OCR alone.
- Image URLs, `data:` or `http(s):`, are fetched here and sent upstream inline.
- `stream: true` is answered in each API's streaming format, as one piece once
  both halves are done.
- Text and images only: tools, audio and document parts are refused with a
  400 in the API's own error shape.
- `audio/transcriptions` is the local Whisper, with `response_format` `json`,
  `text` or `verbose_json` (no segments).
- With `api_token` set, the key is read from wherever the client's SDK puts
  it: `Authorization: Bearer`, `x-api-key`, `x-goog-api-key` or `?key=`.

## Configuration

`config.toml` beside this file (gitignored; start from
`config.example.toml`), or wherever `NBAI_CONFIG` points -- the systemd unit
uses `~/.config/nbai/config.toml`, outside the checkout, so no git operation
can take the keys with it. Every key can be overridden from the environment as
`NBAI_<KEY>` / `NBAI_<SECTION>__<KEY>`. LLM endpoints and keys live there, as
`[[llm]]` entries.

Models load on first use and are dropped after `idle_unload` seconds without a
request. The first request after that pays the load: ~3.5 s for whisper
(~1.4 s with `compile_cache`, at the cost of ~0.9 GB on disk), ~2 s for OCR (one copy of the models per worker). Dropping a
model frees all of its VRAM, but not quite all of its RAM: once a runtime has
been used, OpenVINO keeps ~0.2 GB of state per device for the life of the
process (measured flat over repeated load/unload cycles, so not a leak). The
service idles at ~90 MB before first use and ~0.5 GB of heap after it.

## Where things run

- **Whisper on the DG1**: OpenVINO GenAI's `WhisperPipeline` on
  `OpenVINO/whisper-large-v3-turbo-int8-ov`, with faster-whisper's Silero VAD
  in front. If OpenVINO cannot see the GPU, it runs on the CPU instead.
- **OCR on the CPU**: PP-OCRv6 small through RapidOCR's OpenVINO engine, with
  onnxocr's detector settings so the text matches what onnxocr gave. OpenVINO
  gave the same text as onnxruntime with ~40% less CPU time.
  The DG1 loses here, whichever way it is driven -- see below.

Measured on the box, E5-2680 v4 (14C/28T) against the DG1 (4 GB), October 2026:

| Whisper large-v3-turbo | 13 s voice note | 31 s voice note | 62 s speech | 190 s speech | CPU cores busy | VRAM |
|---|---|---|---|---|---|---|
| faster-whisper int8, 28 threads (old) | 13.9 s | 15.0 s | 34.5 s | 84.6 s | 11.5 | – |
| faster-whisper int8, 14 threads | 9.6 s | 10.0 s | 20.9 s | 48.2 s | 11.4 | – |
| OpenVINO CPU int8 | 4.6 s | 4.8 s | 14.8 s | 40.0 s | 13.0 | – |
| **OpenVINO GPU int8** | **2.2 s** | **2.4 s** | **7.6 s** | **22.6 s** | **0.4** | 1.1 GB |
| OpenVINO GPU fp16 | 2.0 s | 2.2 s | 7.5 s | 21.5 s | 0.4 | 1.9 GB |
| OpenVINO GPU int4 | 2.5 s | 3.2 s | | | 0.3 | 0.75 GB |

The speech columns are LibriSpeech's long sample, once and three times over;
ten times over (10.5 min) took 74.5 s on the GPU against 144.5 s on 14
threads, and every copy of the passage came back. The test recordings in
`~/tests/untrainable/audio` are no use for this: they are mostly music, and the
VAD keeps half a minute of each.

Concurrency: the card is ~90% busy with one transcription, so more pipelines
add VRAM, not throughput -- 2 int8 copies did 1.09x the work of one, 3 copies
(3.3 GB, the most that fits) 1.0x, 4 int4 copies 0.9x. Hence `workers = 1`.

| PP-OCRv6 small, 33 mixed images | median | CPU cores busy | VRAM | text vs onnxruntime |
|---|---|---|---|---|
| onnxruntime CPU | 332 ms | 15.9 | – | (baseline) |
| **OpenVINO CPU** | **279 ms** | **9.7** | – | identical |
| onnxruntime-openvino CPU | 262 ms | 10.3 | – | identical |
| OpenVINO GPU, image sizes not seen before | 9127 ms | 3.0 | 1.7 GB | 99.7% |
| OpenVINO GPU, image sizes seen before | 703 ms | 3.0 | 1.7 GB | 99.7% |
| GPU, inputs padded to static buckets | 645 ms | 1.6 | up to 8 GB | 96.5% |
| detector on GPU (bucketed), rest on CPU | 395 ms | 6.2 | 2.2 GB | 96.3% |

The GPU recompiles kernels for every new input size, and a bot sees a new size
with nearly every photo. Bucketing fixes that, but an image is dozens of small
recognizer calls that each pay a GPU round trip, and the padding costs
accuracy. onnxruntime-openvino is the same runtime underneath and does the
same. Concurrent OCR tops out at ~2.2 images/s, all physical cores busy.
