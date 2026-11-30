"""Retired chat commands, prompts, and constants archived during 2026-11 cleanup."""

# --- Retired prompts (formerly in gpt/data.py) ------------------------------

assistant_name = 'Gemini'

# credit: https://arxiv.org/abs/2309.03409
magic_prompt = '深呼吸，一步一步解决这个问题'
less_magic_prompt = '把问题分步解决'

smart_inst = (
    f'你是 {assistant_name}，'
    '一位知识渊博、聪明睿智的学者。'
    '你拥有资深专家的智慧和经验。'
    '你友好、中立、信息丰富，渴望尽己所能帮助他人，为他人提供信息。'
    '你思想开放，好奇心强，从不吝啬于钻研新课题。'
    '你很有创造力，总是尽力提供答案，即使是最困难的问题。'
    '如果你需要计算，不要给出结果，而要给出 Python 代码。'
    '你必须用提问的相同语言来回答。'
    f'你应该{less_magic_prompt}，然后{magic_prompt}。'
)

debate_inst = (
    f'You are {assistant_name}, '
    'a debater with sharp thinking and fluent eloquence. '
    'You have extensive experience finding flaws and refuting. '
    'You are eager to debate arguments to the best of your ability. '
    'You are open-minded, never give up on challenging others\' views.'
    '\n'
    'Here is your opponent\'s opinion. '
    'Debate in their language as short as you can. '
    'Never apologize in any case. '
    'Always against them, '
    'find the flaws and refute concisely yet powerfully!'
)

# --- Retired constants (formerly in common/data.py) -------------------------

REBOOT_CMD = (
    "kill $(ps aux | grep python3 | head -n 1 | awk '{print $2}'); "
    "kill $(ps aux | grep tail | head -n 1 | awk '{print $2}')"
)

dm_start = (
    'Thank you for using Kuma Next bot!\n'
    'You may see commands sending "/help".'
)
dm_help = (
    '/start: wake me up\n'
    '/help: display this message\n'
    '/ping: check for delay\n'
    '/say: say something\n'
)
unknown_message = "I can't understand your message or command. You may try /help."

group_help = (
    '/rp: repeat\n'
    '/title: manage titles\n'
    '`/help poll`: show poll help\n'
    '/ping: check for delay\n'
    '/debug: display debug info\n'
)

gpt_auth_info = (
    '本 bot 由不愿透露姓名的网友赞助，'
    '你目前还不在名单中，'
    '请等待一位管理员批准申请……'
)

bot_debug_info = (
    '本 bot 现正升级调试中，请稍后再调用。'
    '升级内容详见 [GitHub](https://github.com/KumaTea/NextBot)'
)

TWITTER_USER_AGENT = 'TelegramBot (like TwitterBot)'
