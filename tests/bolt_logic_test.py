from __future__ import annotations

import pytest
from slack_bolt.context.base_context import BaseContext

from app.bolt_logic import (
    INTERRUPT_ACTION_PATTERN,
    INTERRUPT_ACTION_PREFIX,
    extract_user_id_from_context,
    is_retried_request,
    should_skip_event,
)


@pytest.mark.parametrize(
    "action_id, expected",
    [
        (INTERRUPT_ACTION_PREFIX + "0", True),
        (INTERRUPT_ACTION_PREFIX, True),
        ("other_action", False),
        ("x_" + INTERRUPT_ACTION_PREFIX + "0", False),
        ("", False),
    ],
)
def test_interrupt_action_pattern(action_id: str, expected: bool):
    assert (INTERRUPT_ACTION_PATTERN.search(action_id) is not None) is expected


@pytest.mark.parametrize(
    "headers, expected",
    [
        ({"x-slack-retry-num": ["1"]}, True),
        ({"x-slack-retry-num": ["2"], "x-slack-retry-reason": ["http_timeout"]}, True),
        # Socket Mode mirrors the envelope's retry_attempt, 0 on the first
        # delivery — presence alone must not read as a retry.
        ({"x-slack-retry-num": ["0"]}, False),
        ({"x-slack-retry-num": []}, False),
        ({}, False),
        (
            {"x-slack-signature": ["v0=abc"], "content-type": ["application/json"]},
            False,
        ),
    ],
)
def test_is_retried_request(headers: dict[str, list[str]], expected: bool):
    assert is_retried_request(headers) is expected


@pytest.mark.parametrize(
    "body, payload, expected",
    [
        (
            {"type": "event_callback", "event": {"type": "message"}},
            {"type": "message", "subtype": "message_changed"},
            True,
        ),
        (
            {"type": "event_callback", "event": {"type": "message"}},
            {"type": "message", "subtype": "message_deleted"},
            True,
        ),
        (
            {"type": "event_callback", "event": {"type": "message"}},
            {"type": "message", "subtype": "message_replied"},
            False,
        ),
        (
            {"type": "event_callback", "event": {"type": "reaction_added"}},
            {"type": "reaction_added", "subtype": "message_changed"},
            False,
        ),
        (
            {"type": "event_callback", "event": {}},
            {"type": "message", "subtype": "message_changed"},
            False,
        ),
        (
            {"type": "event_callback"},
            {"type": "message", "subtype": "message_changed"},
            False,
        ),
        (
            {"type": "block_actions", "event": {"type": "message"}},
            {"type": "message", "subtype": "message_changed"},
            False,
        ),
        (
            None,
            {"type": "message", "subtype": "message_changed"},
            False,
        ),
    ],
)
def test_should_skip_event(body, payload, expected):
    result = should_skip_event(body, payload)

    assert result == expected


@pytest.mark.parametrize(
    "actor_user_id, user_id, expected",
    [
        ("U_ACTOR", "U_USER", "U_ACTOR"),
        (None, "U_USER", "U_USER"),
        (None, None, None),
    ],
)
def test_extract_user_id_from_context(actor_user_id, user_id, expected):
    context = BaseContext(actor_user_id=actor_user_id, user_id=user_id)

    result = extract_user_id_from_context(context)

    assert result == expected
