from func import ai
from share.auth import ensure_auth
from telethon.tl.custom import Message
from func.ocr import image_command


# Local OCR reads the text alongside, so the model is asked about the rest.
prompt = (
    '用中文简要描述这张图片：画面内容、场景和值得注意的细节。'
    '图中如有文字，概括其大意即可。'
    '纯文本回答，不要使用 Markdown。'
)


@ensure_auth
async def command_cap(event) -> Message:
    """
    /cap -- a caption for the replied-to image, by a multimodal LLM, with the
    text in it read by OCR alongside. Once BLIP or GIT, hence the name.
    """
    return await image_command(event, lambda media: ai.recognize(media, prompt), '识别不出来捏')
