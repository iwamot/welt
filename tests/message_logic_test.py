from __future__ import annotations

import pytest

from app.message_logic import build_slack_user_prefixed_text


@pytest.mark.parametrize(
    "reply, text, expected",
    [
        ({"user": "U0123456"}, "hello", "<@U0123456>: hello"),
        # Whoever is not an ID is a name already: an incoming webhook posts
        # under one, and a message from nobody at all has none.
        ({"username": "some-webhook"}, "hi", "@some-webhook: hi"),
        ({}, "yo", "@None: yo"),
    ],
)
def test_build_slack_user_prefixed_text(reply, text, expected):
    result = build_slack_user_prefixed_text(reply, text)

    assert result == expected
