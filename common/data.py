import os

# Single-sourced from the shared submodule.
from share.data import url_regex, USER_AGENT  # noqa: F401


if os.name == 'nt':
    # the repo root, wherever it has been checked out
    pwd = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    TEMP_DIR = './data/dev/shm'
else:
    pwd = '/home/kuma/bots/rbsk'
    TEMP_DIR = '/dev/shm'

cmd_re = r'^/\w+(@\w+)?[\s\n]'
start_user_re = r'^@[\w_]+:?\s?'

gpt_data_dir = os.path.join(pwd, 'data/gpt')
gpt_usage_file = os.path.join(gpt_data_dir, 'usage.json')
msg_data_dir = os.path.join(pwd, 'data/msg')
gemini_data_dir = os.path.join(pwd, 'data/gemini')
gemini_db_file = os.path.join(gemini_data_dir, 'conversations.db')
telegraph_data_dir = os.path.join(pwd, 'data/telegraph')
telegraph_account_file = os.path.join(telegraph_data_dir, 'account.json')

bot_commands = {
    'chat': ['chat'],
    'gemini': [
        'gemini',
        'h', 'hh', 'hhi', 'hm', 'hmi', 'hl', 'hlo',
        'ne', 'neh', 'nehi', 'nem', 'nemi', 'nel', 'nelo',
    ],
    'ocr': ['ocr'],
    'cap': ['cap'],
    'transcribe': ['transcribe', 'stt'],
}
