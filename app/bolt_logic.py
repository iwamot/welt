"""Pure logic for filtering and routing incoming Slack posts."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field

from cobito import determine_thread_ts_to_reply, is_retried_request
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.request.payload_utils import is_event

from app.agent_logic import build_runtime_session_id
from app.json_logic import text_in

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


def acting_user(*, actor_user_id: str | None, user_id: str | None) -> str | None:
    """
    Tell who made the post or pressed the button Bolt hands over.

    Args:
        actor_user_id (str | None): The actor Bolt's context names.
        user_id (str | None): The user it names.

    Returns:
        str | None: Their user ID; None when Bolt names nobody, as for some
            bots' posts.
    """
    return actor_user_id or user_id or None


@dataclass(frozen=True)
class Post:
    """A post someone made, and the thread its answer goes into."""

    channel_id: str
    ts: str
    thread_ts: str
    user_id: str


def read_post(payload: dict, *, user_id: str | None) -> Post | None:
    """
    Read a post as one to answer.

    Args:
        payload (dict): The Slack post payload.
        user_id (str | None): Who made it, if anybody.

    Returns:
        Post | None: The post; None when it does not say where it was made, or
            nobody made it, so there is nobody to answer.
    """
    channel_id, ts = text_in(payload, "channel"), text_in(payload, "ts")
    thread_ts = determine_thread_ts_to_reply(payload)
    if channel_id is None or ts is None or thread_ts is None or user_id is None:
        return None
    return Post(channel_id=channel_id, ts=ts, thread_ts=thread_ts, user_id=user_id)


@dataclass(frozen=True)
class Thread:
    """A thread Welt replies in, which is one conversation and agent session."""

    team_id: str | None
    channel_id: str
    ts: str
    session_id: str


def thread_at(*, team_id: str | None, channel_id: str, ts: str) -> Thread:
    """
    Describe a thread Welt replies in.

    Args:
        team_id (str | None): The workspace's team ID.
        channel_id (str): The thread's channel.
        ts (str): The thread's timestamp.

    Returns:
        Thread: The thread, with the runtimeSessionId of its conversation.
    """
    return Thread(
        team_id=team_id,
        channel_id=channel_id,
        ts=ts,
        session_id=build_runtime_session_id(
            team_id=team_id, channel_id=channel_id, thread_ts=ts
        ),
    )


def log_suffix(thread: Thread) -> str:
    """
    Say which conversation a line of the log is about.

    Args:
        thread (Thread): The conversation's thread.

    Returns:
        str: What to end the line with.
    """
    return f" (session: {thread.session_id})"


@dataclass(frozen=True)
class Bot:
    """Welt as Slack knows it."""

    user_id: str
    # It is not to be shown.
    token: str = field(repr=False)
    # What the token may do; None when Slack does not say.
    scopes: Collection[str] | None


def read_bot(authorized: AuthorizeResult | None) -> Bot | ValueError:
    """
    Read whose the bot token is.

    Args:
        authorized (AuthorizeResult | None): What Slack said of the token.

    Returns:
        Bot | ValueError: Welt; or the error, returned rather than raised,
            when Slack did not name a bot and its token.
    """
    if authorized is None or not authorized.bot_user_id or not authorized.bot_token:
        return ValueError("Slack did not say which bot Welt is")
    return Bot(
        user_id=authorized.bot_user_id,
        token=authorized.bot_token,
        scopes=authorized.bot_scopes,
    )


def is_to_be_answered(told: bool | Exception) -> bool:
    """
    Tell whether to answer a post by what was told of whom it is for.

    Args:
        told (bool | Exception): Whether it is for the bot, or what telling
            that failed with.

    Returns:
        bool: True only when it was told to be for the bot. Only a post that
            neither mentions the bot nor is in a DM can fail to be told, so it
            may well be in a thread among people, where a note would be noise.
            In the bot's own thread, a person can mention the bot to be
            answered.
    """
    return told is True
