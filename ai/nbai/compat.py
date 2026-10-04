"""
The service in the shape of OpenAI's, Anthropic's and Gemini's APIs, so a
client of any of them moves over by changing its base URL alone.

    OpenAI     base_url http://10.3.3.6:12001/v1
               POST /v1/chat/completions, POST /v1/audio/transcriptions, GET /v1/models
    Anthropic  base_url http://10.3.3.6:12001
               POST /v1/messages
    Gemini     base_url http://10.3.3.6:12001
               POST /v1beta/models/{model}:generateContent and :streamGenerateContent

A chat request is a recognition request: images in the last user message go
to local OCR while the conversation goes to the upstream LLM, and the answer
is services.combine() of the two -- `[LLM] ...` and `[OCR] ...` when both have
something to say. Without images it is a plain LLM proxy.

`model` goes upstream as named, so clients keep their model names; a
configured [[llm]] name picks that provider and its model instead, and `ocr`
is local OCR alone. Text in, text out: tools and non-image media are
refused. `stream` is honoured in each API's wire format, but the answer comes
as one piece once both halves are done.
"""

import asyncio
import base64
import functools
import json
import logging
import time
import uuid
from dataclasses import dataclass, field

import numpy as np
from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse, StreamingResponse

from nbai import services
from nbai.config import settings
from nbai.lazy import LoadError
from nbai.media import decode_image, fetch_bytes
from nbai.vision import PARAMS, data_url


router = APIRouter()
log = logging.getLogger(__name__)

OCR_ONLY = 'ocr'
# listed for clients that pick a speech model from /v1/models; any name works
# for audio/transcriptions, which is always the local Whisper
TRANSCRIBE = 'whisper-1'


@dataclass
class Ask:
    model: str
    messages: list[dict]  # OpenAI chat format, every image inline
    params: dict
    stream: bool
    images: list[np.ndarray] = field(default_factory=list)  # last user message's, for OCR


@dataclass
class Answer:
    text: str
    model: str
    finish: str  # OpenAI's: 'stop' or 'length'
    prompt_tokens: int = 0
    completion_tokens: int = 0


def _detail(detail) -> str:
    return detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)


def _speaks(render_error):
    """Failures in the route come back in its API's own error shape."""
    def wrap(route):
        @functools.wraps(route)
        async def inner(*args, **kwargs):
            try:
                return await route(*args, **kwargs)
            except LoadError as e:
                return render_error(503, str(e))
            except HTTPException as e:
                return render_error(e.status_code, _detail(e.detail))
        return inner
    return wrap


async def _json(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, 'the body is not JSON')
    if not isinstance(body, dict):
        raise HTTPException(400, 'the body is not a JSON object')
    return body


def _sse(events) -> StreamingResponse:
    return StreamingResponse(iter(events), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-cache'})


def _image(url: str) -> dict:
    return {'type': 'image_url', 'image_url': {'url': url}}


async def _inline(url: str) -> tuple[str, np.ndarray]:
    """A data URL for the image at `url`, and its pixels."""
    if url.startswith('data:'):
        head, _, payload = url.partition(',')
        # google-genai sends URL-safe base64 (-_ for +/), and padding is
        # optional in places; upstreams want the standard alphabet
        payload = payload.strip().replace('-', '+').replace('_', '/')
        payload += '=' * (-len(payload) % 4)
        try:
            data = base64.b64decode(payload, validate=True)
        except ValueError:  # binascii.Error
            raise HTTPException(400, 'malformed data URL')
        url = f'{head},{payload}'
    elif url.startswith(('http://', 'https://')):
        data = await fetch_bytes(url)
    else:
        raise HTTPException(400, 'images must be data: or http(s): URLs')
    try:
        img = await asyncio.to_thread(decode_image, data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    if not url.startswith('data:'):
        # never a link upstream: it may carry a token, and may be LAN-only
        url = await asyncio.to_thread(data_url, data, img)
    return url, img


async def _ask(model: str, messages: list[dict], params: dict, stream: bool) -> Ask:
    """Inline every image, and keep the last user message's for OCR."""
    if not any(m['role'] == 'user' for m in messages):
        raise HTTPException(400, 'no user message')
    last_user = max(i for i, m in enumerate(messages) if m['role'] == 'user')
    images = []
    for i, m in enumerate(messages):
        if isinstance(m['content'], str):
            continue
        parts = []
        for p in m['content']:
            if p.get('type') == 'text':
                parts.append({'type': 'text', 'text': p.get('text', '')})
            elif p.get('type') == 'image_url':
                ref = p.get('image_url')
                url, img = await _inline(ref.get('url', '') if isinstance(ref, dict) else str(ref))
                parts.append(_image(url))
                if i == last_user:
                    images.append(img)
            else:
                raise HTTPException(400, f'unsupported content: {p.get("type")!r}; text and images only')
        if i == last_user and images and model != OCR_ONLY and not any(p['type'] == 'text' for p in parts):
            # an image and no words: ask what /v1/ocr/llm would
            try:
                parts.insert(0, {'type': 'text', 'text': services.llm.resolve(model)[0].prompt})
            except HTTPException:
                pass
        m['content'] = parts
    return Ask(model, messages, params, stream, images)


OCR_MODES = ('context', 'append', 'off')
OCR_NOTE = (
    'For reference, OCR read this text in the image above. It may contain '
    'recognition errors; use it only where it helps, and answer exactly as '
    'instructed above.\n"""\n{text}\n"""'
)


def _ocr_mode(request: Request) -> str:
    """The configured mode, or the request's own in an X-NBAI-OCR header."""
    mode = (request.headers.get('x-nbai-ocr') or settings.ocr.chat_mode).lower()
    if mode not in OCR_MODES:
        raise HTTPException(400, f'X-NBAI-OCR must be one of {OCR_MODES}')
    return mode


def _from_reading(text: str, reading) -> Answer:
    usage = reading.usage or {}
    return Answer(text, reading.model, reading.finish_reason or 'stop',
                  usage.get('prompt_tokens', 0), usage.get('completion_tokens', 0))


async def _answer(ask: Ask, request: Request) -> Answer:
    if ask.model == OCR_ONLY:
        if not ask.images:
            raise HTTPException(400, 'model "ocr" needs an image in the last user message')
        r = await services.recognize(ask.images, None)
        return Answer('\n\n'.join(p['text'] for p in r.pages if p['text']), OCR_ONLY, 'stop')

    mode = _ocr_mode(request) if ask.images else 'off'
    if mode == 'append':
        # both at once, the OCR text tagged on after the answer
        r = await services.recognize(ask.images, services.llm.complete(ask.messages, ask.model, **ask.params))
        return _from_reading(r.text, r.llm) if r.llm else Answer(r.text, ask.model, 'stop')

    if mode == 'context':
        # OCR first, handed to the LLM as a note; the answer is the LLM's
        # alone, so a prompt that wants exactly "是" or a tag list gets it
        try:
            pages = [await services.read_page(img) for img in ask.images]
            text = '\n\n'.join(p['text'] for p in pages if p['text'])
        except Exception as e:  # noqa -- OCR is a help here, not a requirement
            log.warning(f'OCR for context failed: {services.error_text(e)}')
            text = ''
        if text.strip():
            ask.messages[max(i for i, m in enumerate(ask.messages) if m['role'] == 'user')]['content'].append(
                {'type': 'text', 'text': OCR_NOTE.format(text=text)})

    reading = await services.llm.complete(ask.messages, ask.model, **ask.params)
    return _from_reading(reading.text, reading)


async def _model_ids() -> list[str]:
    """Ours, then the providers' names, then whatever the upstreams list."""
    ids = [OCR_ONLY, TRANSCRIBE]
    for p in services.llm.providers.values():
        ids += [i for i in (p.name, p.model) if i not in ids]
    ids += [i for i in await services.llm.upstream_models() if i not in ids]
    return ids


# --- OpenAI ------------------------------------------------------------------

def _openai_error(status: int, message: str) -> JSONResponse:
    kind = 'invalid_request_error' if status < 500 else 'api_error'
    return JSONResponse({'error': {'message': message, 'type': kind, 'param': None, 'code': None}},
                        status_code=status)


@router.post('/v1/chat/completions')
@_speaks(_openai_error)
async def openai_chat(request: Request):
    body = await _json(request)
    messages = []
    for m in body.get('messages') or []:
        role = {'developer': 'system'}.get(m.get('role'), m.get('role'))
        if role not in ('system', 'user', 'assistant'):
            raise HTTPException(400, f'unsupported role: {role!r}')
        content = m.get('content') or ''
        messages.append({'role': role, 'content': content if isinstance(content, str) else list(content)})
    params = {k: body.get(k) for k in PARAMS}
    ask = await _ask(body.get('model') or '', messages, params, bool(body.get('stream')))
    a = await _answer(ask, request)

    rid, created = f'chatcmpl-{uuid.uuid4().hex}', int(time.time())
    usage = {'prompt_tokens': a.prompt_tokens, 'completion_tokens': a.completion_tokens,
             'total_tokens': a.prompt_tokens + a.completion_tokens}
    if not ask.stream:
        return {
            'id': rid, 'object': 'chat.completion', 'created': created, 'model': a.model,
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': a.text},
                         'finish_reason': a.finish}],
            'usage': usage,
        }

    def chunk(delta, finish=None):
        return {'id': rid, 'object': 'chat.completion.chunk', 'created': created, 'model': a.model,
                'choices': [{'index': 0, 'delta': delta, 'finish_reason': finish}]}

    events = [chunk({'role': 'assistant', 'content': a.text}), chunk({}, a.finish)]
    if (body.get('stream_options') or {}).get('include_usage'):
        events.append({**chunk({}), 'choices': [], 'usage': usage})
    return _sse([f'data: {json.dumps(e, ensure_ascii=False)}\n\n' for e in events] + ['data: [DONE]\n\n'])


@router.post('/v1/audio/transcriptions')
@_speaks(_openai_error)
async def openai_transcriptions(
    file: UploadFile = File(...),
    model: str = Form('whisper-1'),  # noqa -- there is one model
    language: str | None = Form(None),
    prompt: str | None = Form(None),
    response_format: str = Form('json'),
    temperature: float | None = Form(None),  # noqa -- accepted, not used
):
    """OpenAI's Whisper API: json, text and verbose_json (without segments)."""
    if response_format not in ('json', 'text', 'verbose_json'):
        raise HTTPException(400, f'response_format {response_format!r} is not supported; '
                                 'use json, text or verbose_json')
    t = await services.transcribe('', file, language, prompt)
    if response_format == 'text':
        return PlainTextResponse(t['text'])
    if response_format == 'verbose_json':
        return {'task': 'transcribe', 'language': t['language'], 'duration': t['duration'],
                'text': t['text'], 'segments': []}
    return {'text': t['text']}


@router.get('/v1/models')
async def list_models():
    """
    OpenAI's and Anthropic's model list at once (they share the path and
    `data[].id`), the upstreams' lists included.
    """
    ids = await _model_ids()
    return {
        'object': 'list',
        'data': [{'id': i, 'object': 'model', 'type': 'model', 'owned_by': 'nbai', 'display_name': i,
                  'created': 0, 'created_at': '1970-01-01T00:00:00Z'} for i in ids],
        'has_more': False, 'first_id': ids[0], 'last_id': ids[-1],
    }


# --- Anthropic ---------------------------------------------------------------

def _anthropic_error(status: int, message: str) -> JSONResponse:
    kind = {400: 'invalid_request_error', 401: 'authentication_error', 403: 'permission_error',
            404: 'not_found_error', 413: 'request_too_large', 429: 'rate_limit_error',
            529: 'overloaded_error'}.get(status, 'api_error')
    return JSONResponse({'type': 'error', 'error': {'type': kind, 'message': message}}, status_code=status)


@router.post('/v1/messages')
@_speaks(_anthropic_error)
async def anthropic_messages(request: Request):
    body = await _json(request)
    messages = []
    system = body.get('system')
    if system:
        if not isinstance(system, str):
            system = '\n'.join(b.get('text', '') for b in system if b.get('type') == 'text')
        messages.append({'role': 'system', 'content': system})
    for m in body.get('messages') or []:
        role, content = m.get('role'), m.get('content')
        if role not in ('user', 'assistant'):
            raise HTTPException(400, f'unsupported role: {role!r}')
        if isinstance(content, str):
            messages.append({'role': role, 'content': content})
            continue
        parts = []
        for b in content or []:
            kind = b.get('type')
            if kind == 'text':
                parts.append({'type': 'text', 'text': b.get('text', '')})
            elif kind == 'image':
                src = b.get('source') or {}
                if src.get('type') == 'base64':
                    parts.append(_image(f'data:{src.get("media_type", "image/jpeg")};base64,{src.get("data", "")}'))
                elif src.get('type') == 'url':
                    parts.append(_image(src.get('url', '')))
                else:
                    raise HTTPException(400, f'unsupported image source: {src.get("type")!r}')
            elif kind in ('thinking', 'redacted_thinking'):
                continue  # earlier assistant turns carry these back
            else:
                raise HTTPException(400, f'unsupported content: {kind!r}; text and images only')
        messages.append({'role': role, 'content': parts})
    params = {'max_tokens': body.get('max_tokens'), 'temperature': body.get('temperature'),
              'top_p': body.get('top_p'), 'stop': body.get('stop_sequences')}
    ask = await _ask(body.get('model') or '', messages, params, bool(body.get('stream')))
    a = await _answer(ask, request)

    stop = 'max_tokens' if a.finish == 'length' else 'end_turn'
    usage = {'input_tokens': a.prompt_tokens, 'output_tokens': a.completion_tokens}
    message = {'id': f'msg_{uuid.uuid4().hex[:24]}', 'type': 'message', 'role': 'assistant',
               'model': a.model, 'content': [{'type': 'text', 'text': a.text}],
               'stop_reason': stop, 'stop_sequence': None, 'usage': usage}
    if not ask.stream:
        return message
    events = [
        ('message_start', {'type': 'message_start', 'message': {
            **message, 'content': [], 'stop_reason': None, 'usage': {**usage, 'output_tokens': 0}}}),
        ('content_block_start', {'type': 'content_block_start', 'index': 0,
                                 'content_block': {'type': 'text', 'text': ''}}),
        ('content_block_delta', {'type': 'content_block_delta', 'index': 0,
                                 'delta': {'type': 'text_delta', 'text': a.text}}),
        ('content_block_stop', {'type': 'content_block_stop', 'index': 0}),
        ('message_delta', {'type': 'message_delta', 'delta': {'stop_reason': stop, 'stop_sequence': None},
                           'usage': {'output_tokens': a.completion_tokens}}),
        ('message_stop', {'type': 'message_stop'}),
    ]
    return _sse([f'event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n' for name, data in events])


# --- Gemini ------------------------------------------------------------------

def _gemini_error(status: int, message: str) -> JSONResponse:
    kind = {400: 'INVALID_ARGUMENT', 401: 'UNAUTHENTICATED', 403: 'PERMISSION_DENIED', 404: 'NOT_FOUND',
            413: 'INVALID_ARGUMENT', 429: 'RESOURCE_EXHAUSTED', 503: 'UNAVAILABLE',
            504: 'DEADLINE_EXCEEDED'}.get(status, 'INTERNAL')
    return JSONResponse({'error': {'code': status, 'message': message, 'status': kind}}, status_code=status)


def _either(d: dict, camel: str, snake: str):
    """REST clients send camelCase, the Python SDK sometimes snake_case."""
    return d.get(camel, d.get(snake))


@router.post('/v1beta/models/{target}')
@_speaks(_gemini_error)
async def gemini_generate(target: str, request: Request):
    model, _, method = target.partition(':')
    if method not in ('generateContent', 'streamGenerateContent'):
        raise HTTPException(404, f'method {method!r} is not supported')
    body = await _json(request)
    messages = []
    system = _either(body, 'systemInstruction', 'system_instruction')
    if system:
        text = system if isinstance(system, str) else '\n'.join(
            p['text'] for p in system.get('parts') or [] if 'text' in p)
        messages.append({'role': 'system', 'content': text})
    contents = body.get('contents') or []
    for c in [contents] if isinstance(contents, dict) else contents:
        parts = []
        for p in c.get('parts') or []:
            if p.get('thought'):
                continue
            if 'text' in p:
                if p['text']:
                    parts.append({'type': 'text', 'text': p['text']})
            elif inline := _either(p, 'inlineData', 'inline_data'):
                mime = _either(inline, 'mimeType', 'mime_type') or 'image/jpeg'
                if not mime.startswith('image/'):
                    raise HTTPException(400, f'unsupported media: {mime}; text and images only')
                parts.append(_image(f'data:{mime};base64,{inline.get("data", "")}'))
            elif file := _either(p, 'fileData', 'file_data'):
                parts.append(_image(_either(file, 'fileUri', 'file_uri') or ''))
            elif not ({'thoughtSignature', 'thought_signature'} & p.keys()):
                raise HTTPException(400, f'unsupported part: {sorted(p)}; text and images only')
        role = 'assistant' if c.get('role') == 'model' else 'user'
        messages.append({'role': role, 'content': parts})
    config = _either(body, 'generationConfig', 'generation_config') or {}
    params = {'temperature': config.get('temperature'),
              'top_p': _either(config, 'topP', 'top_p'),
              'max_tokens': _either(config, 'maxOutputTokens', 'max_output_tokens'),
              'stop': _either(config, 'stopSequences', 'stop_sequences')}
    stream = method == 'streamGenerateContent'
    ask = await _ask(model, messages, params, stream)
    a = await _answer(ask, request)

    resp = {
        'candidates': [{'content': {'parts': [{'text': a.text}], 'role': 'model'},
                        'finishReason': 'MAX_TOKENS' if a.finish == 'length' else 'STOP', 'index': 0}],
        'usageMetadata': {'promptTokenCount': a.prompt_tokens, 'candidatesTokenCount': a.completion_tokens,
                          'totalTokenCount': a.prompt_tokens + a.completion_tokens},
        'modelVersion': a.model,
    }
    if not stream:
        return resp
    if request.query_params.get('alt') == 'sse':
        return _sse([f'data: {json.dumps(resp, ensure_ascii=False)}\n\n'])
    return JSONResponse([resp])  # without alt=sse, a stream is one JSON array


@router.get('/v1beta/models')
async def gemini_models():
    return {'models': [{'name': f'models/{i}', 'displayName': i,
                        'supportedGenerationMethods': ['generateContent', 'streamGenerateContent']}
                       for i in await _model_ids()]}
