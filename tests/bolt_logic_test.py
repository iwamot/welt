from __future__ import annotations

from itertools import product

import pytest
from slack_bolt.context.base_context import BaseContext

from app.bolt_logic import (
    INTERRUPT_ACTION_PATTERN,
    INTERRUPT_ACTION_PREFIX,
    extract_user_id_from_context,
    is_handled_delivery,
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


# Slack's reasons for delivering an event again, and whether the delivery
# before may have been handled.
RETRY_REASONS = {
    "http_timeout": True,
    "unknown_error": True,
    "http_error": False,
    "connection_failed": False,
    "ssl_error": False,
    "too_many_redirects": False,
    # Socket Mode's, and none at all.
    "timeout": True,
    None: True,
}


def test_a_delivery_is_handled_when_the_one_before_it_may_have_been():
    for number, (reason, handled) in product(
        (None, "0", "1", "2", "3"), RETRY_REASONS.items()
    ):
        headers = {
            name: [value]
            for name, value in (
                ("x-slack-retry-num", number),
                ("x-slack-retry-reason", reason),
            )
            if value is not None
        }
        retried = number not in (None, "0")

        assert is_handled_delivery(headers) == (retried and handled), headers
