"""Pure helpers for what Welt puts around a Slack message.

The speaker prefix on the way in. Reading what a message shows is
the `slack-as-markdown` package's; outbound Markdown needs no conversion at all —
the chat streaming API renders `markdown_text` server-side.
"""

from __future__ import annotations

import re

# What Slack calls a person or an app. Anything else standing where one
# does is a name already — an incoming webhook posts under one.
_SLACK_ID = re.compile(r"[UW][A-Z0-9]{2,}")


def build_slack_user_prefixed_text(reply: dict, text: str) -> str:
    """
    Build a Slack user-prefixed text message.

    Args:
        reply (dict): The reply dictionary containing user information.
        text (str): The text message to be prefixed.

    Returns:
        str: The text behind whoever sent it — an ID as the mention that
            `converse_logic` goes on to name, and anything else as the
            name it already is.
    """
    speaker = reply.get("user", reply.get("username"))
    if isinstance(speaker, str) and _SLACK_ID.fullmatch(speaker):
        return f"<@{speaker}>: {text}"
    return f"@{speaker}: {text}"
