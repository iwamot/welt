"""Pure logic for filtering and routing incoming Slack posts."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from slack_bolt.context.base_context import BaseContext
from slack_bolt.request.payload_utils import is_event

# The action_id prefix of the buttons Welt attaches to an agent interrupt;
# the block_actions listener subscribes to every action carrying it. Bolt
# matches a Pattern with `search`, so the prefix is anchored.
INTERRUPT_ACTION_PREFIX = "welt_interrupt_"
INTERRUPT_ACTION_PATTERN = re.compile("^" + re.escape(INTERRUPT_ACTION_PREFIX))


def is_retried_request(headers: Mapping[str, Sequence[str]]) -> bool:
    """
    Check if the request is a Slack retry of an earlier event delivery.

    Slack retries an Events API delivery when the first response is late or
    fails. Over HTTP the retry carries an `x-slack-retry-num` header, 1 and
    up; over Socket Mode, Bolt mirrors the envelope's `retry_attempt` into
    the same header, and that field is 0 on the first delivery — so the
    value, not the header's presence, marks a retry. Bolt normalizes header
    names to lowercase, so the lookup is exact.

    Args:
        headers (Mapping[str, Sequence[str]]): The normalized request headers
            (`BoltRequest.headers`).

    Returns:
        bool: True if the request is a retried delivery, False otherwise.
    """
    values = headers.get("x-slack-retry-num")
    if not values:
        return False
    return values[0] != "0"


def should_skip_event(body: dict, payload: dict) -> bool:
    """
    Determine if the event should be skipped based on its type and subtype.

    Args:
        body (dict): The request body.
        payload (dict): The request payload.

    Returns:
        bool: True if the event should be skipped, False otherwise.
    """
    return (
        is_event(body)
        and payload.get("type") == "message"
        and payload.get("subtype") in ["message_changed", "message_deleted"]
    )


def extract_user_id_from_context(context: BaseContext) -> str | None:
    """
    Extract the user ID from a Bolt context object.

    Args:
        context (BaseContext): The Bolt context object.

    Returns:
        str | None: The user ID if available, None otherwise.
    """
    return context.actor_user_id or context.user_id
