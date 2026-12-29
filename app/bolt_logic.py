"""Pure logic for filtering and routing incoming Slack posts."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

from cobito import is_retried_request
from slack_bolt.context.base_context import BaseContext
from slack_bolt.request.payload_utils import is_event

# The action_id prefix of the buttons Welt attaches to an agent interrupt;
# the block_actions listener subscribes to every action carrying it. Bolt
# matches a Pattern with `search`, so the prefix is anchored.
INTERRUPT_ACTION_PREFIX = "welt_interrupt_"
INTERRUPT_ACTION_PATTERN = re.compile("^" + re.escape(INTERRUPT_ACTION_PREFIX))

# The action_id of every field of a form Welt asks. Slack sends an action
# when some fields change, which only needs acknowledging: the form is read
# when Send is pressed. It is outside the prefix above, so the change of a
# field never reaches the listener that answers.
FORM_FIELD_ACTION_ID = "welt_form_field"


# Why Slack delivers an event again when the delivery before never reached the
# listeners: it was not answered with a 200, or did not arrive at all. The other
# reasons, a time-out above all, leave open that the work was handed off.
_UNHANDLED_REASONS = frozenset(
    {"http_error", "connection_failed", "ssl_error", "too_many_redirects"}
)


def is_handled_delivery(headers: Mapping[str, Sequence[str]]) -> bool:
    """
    Tell whether an earlier delivery of an event may have been handled.

    Args:
        headers (Mapping[str, Sequence[str]]): The request headers.

    Returns:
        bool: True for a retried delivery, unless Slack's reason for it says
            that the one before failed.
    """
    reasons = headers.get("x-slack-retry-reason") or [""]
    return is_retried_request(headers) and reasons[0] not in _UNHANDLED_REASONS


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


def describe_skipped_delivery(
    headers: Mapping[str, Sequence[str]], body: dict, payload: dict
) -> str | None:
    """
    Judge whether a delivery is one to answer without running the listeners.

    Shared by the middlewares of both entry points, which differ in what
    makes Slack redeliver an event, not in what Welt does about it. Keeping
    the judgment in one place is what keeps a condition added later from
    reaching only the entry point its author happened to be working on.

    Args:
        headers (Mapping[str, Sequence[str]]): The request headers.
        body (dict): The request body.
        payload (dict): The request payload.

    Returns:
        str | None: What the delivery is, for the log, or None to let it
            through to the listeners.
    """
    if is_handled_delivery(headers):
        return "this retried delivery"
    if should_skip_event(body, payload):
        return f"this message event (subtype: {payload.get('subtype')})"
    return None


def extract_user_id_from_context(context: BaseContext) -> str | None:
    """
    Extract the user ID from a Bolt context object.

    Args:
        context (BaseContext): The Bolt context object.

    Returns:
        str | None: The user ID if available, None otherwise.
    """
    return context.actor_user_id or context.user_id


def read_place_and_person(context: BaseContext) -> tuple[str, str]:
    """
    Read where a post or a press was made, and by whom.

    Args:
        context (BaseContext): The Bolt context object.

    Returns:
        tuple[str, str]: The channel ID and the user ID.

    Raises:
        ValueError: If the context names no channel or no user.
    """
    if context.channel_id is None:
        raise ValueError("context.channel_id cannot be None")
    user_id = extract_user_id_from_context(context)
    if user_id is None:
        raise ValueError("User ID could not be determined from context")
    return context.channel_id, user_id


def bot_scopes_of(context: BaseContext) -> Sequence[str] | None:
    """
    Read the scopes of the bot token a request was authorized with.

    Args:
        context (BaseContext): The Bolt context object.

    Returns:
        Sequence[str] | None: The scopes, or None when they are not known.
    """
    authorized = context.authorize_result
    return None if authorized is None else authorized.bot_scopes
