from __future__ import annotations

import pytest
from slack_bolt.context.base_context import BaseContext

from app.bolt_logic import (
    INTERRUPT_ACTION_PATTERN,
    INTERRUPT_ACTION_PREFIX,
    extract_user_id_from_context,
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
