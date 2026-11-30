import os

version = '4.3.0'
channel = 'local' if os.name == 'nt' else 'cloud'
username = 'rbskbot'

self_id = 6307401083
old_kuma_id = 345060487
kuma_id = 5273618487

administrators = {old_kuma_id, kuma_id}

# --- channel -> X mirror ----------------------------------------------------
# Fixed, so they are spelled out here rather than in config.ini.
sync_channel_id = -1001525690242  # @KumaSpace
sync_channel_name = 'KumaSpace'
# The channel's linked discussion group. The bot sits here for two reasons:
# approval prompts thread under the auto-forwarded copy, and deleting a channel
# post deletes that copy too -- a delete signal bots do reliably receive.
sync_group_id = -1001932978232  # @teasps
# Checked against the account the cookies actually belong to before publishing.
x_user_id = 3703623798  # @KumaTea0
x_username = 'KumaTea0'

# --- chat & media limits ----------------------------------------------------
max_dialog = 10  # turns kept in context
hybrid_stream_delay = 1.5  # seconds before switching from typing to live edits
min_edit_interval = 2.0  # seconds between live stream edits
max_voice_len = 60  # seconds, for the automatic reaction
max_transcribe_len = 30 * 60  # seconds, for an explicitly asked /transcribe

# --- default Gemini free-tier cascade (overridable in config.ini [openai]) --
gpt_model = 'gemini-4-hydrogen'
gpt_reasoning_effort = 'low'
fallback_model = 'gemini-flash-lite-latest'
fallback_reasoning_effort = 'minimal'
