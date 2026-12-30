"""The questions a run stopped on: asking them, and taking the answers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import tzinfo
from typing import assert_never
from weakref import WeakValueDictionary

from cobito import find_time_zone
from slack_sdk.web.async_client import AsyncWebClient

from app.attempt import attempt
from app.bolt_logic import Thread
from app.conversation_service import display_names
from app.converse_logic import ThreadSpan
from app.interrupt_logic import (
    ANSWER_TOO_LONG_TEXT,
    AnswerTooLong,
    CollectionState,
    IncompleteForm,
    Press,
    bucket_to_store_in,
    build_asking_message,
    build_interrupt_blocks,
    build_question_message,
    initial_collection_state,
    is_fully_answered,
    names_to_log,
    needs_time_zone,
    parse_collection_state,
    read_time_zone,
    show_answer,
    show_form_answer_problems,
    take_answer,
    with_message_now,
    with_stored_messages,
)
from app.reply_logic import ShownReply
from app.s3_service import store_messages

logger = logging.getLogger(__name__)

# The lock of each message whose press is being handled.
_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()


def one_press_at_a_time(press: Press) -> asyncio.Lock:
    """
    Handle the presses in a message one after another.

    A press that waited finds the questions as the one before left them:
    answered, or still to be answered.

    Args:
        press (Press): The press.

    Returns:
        asyncio.Lock: The message's lock, to hold while the press is handled.
    """
    return _locks.setdefault((press.channel_id, press.message_ts), asyncio.Lock())


async def ask_questions(
    client: AsyncWebClient,
    thread: Thread,
    stopped: ShownReply,
    *,
    paused_run_bucket: str | None,
    agui_thread_id: str,
    span: ThreadSpan | None,
) -> None:
    """
    Ask in a thread what a run stopped on.

    The questions become one button-carrying message, its metadata holding
    the collection state the button presses fill in. The interrupt ids and
    names go to the log only — the rendering is derived from each reason.

    Args:
        client (AsyncWebClient): The Slack Web API client.
        thread (Thread): The thread.
        stopped (ShownReply): What the run left to do.
        paused_run_bucket (str | None): PAUSED_RUN_BUCKET, when it is set.
        agui_thread_id (str): The AG-UI thread the run is on, for its
            questions to be answered on.
        span (ThreadSpan | None): The stretch of the thread the run was
            given, for the answers to be sent with.
    """
    logger.info(
        "Prompting for %d interrupt(s) (interrupts: %s, session: %s)",
        len(stopped.interrupts),
        names_to_log(stopped.interrupts),
        thread.session_id,
    )
    blocks = build_interrupt_blocks(stopped.interrupts)
    if isinstance(blocks, ValueError):
        raise blocks
    state = initial_collection_state(
        stopped.interrupts,
        agui_thread_id=agui_thread_id,
        agui_messages=stopped.held,
        agui_span=span,
    )
    message = build_asking_message(
        blocks, await store_if_too_large(state, paused_run_bucket, thread.session_id)
    )
    warn_of_loss(message.warning, thread.session_id)
    await client.chat_postMessage(
        channel=thread.channel_id,
        thread_ts=thread.ts,
        text=message.text,
        blocks=message.blocks,
        metadata=message.metadata,
    )


async def store_if_too_large(
    state: CollectionState, bucket: str | None, session_id: str
) -> CollectionState:
    """
    Keep a paused run in the bucket when the metadata has no room for it.

    Args:
        state (CollectionState): The collection state.
        bucket (str | None): PAUSED_RUN_BUCKET, when it is set.
        session_id (str): The runtimeSessionId of the conversation.

    Returns:
        CollectionState: The state, saying where the run went if it did.
    """
    place = bucket_to_store_in(state, bucket)
    if place is None:
        return state
    stored = await attempt(
        lambda: store_messages(place, state.agui_messages),
        failure="Failed to store a paused run (session: %s)",
        about=[session_id],
        level=logging.ERROR,
    )
    return with_stored_messages(state, stored)


def warn_of_loss(warning: str | None, session_id: str) -> None:
    """
    Log what a question's message could not keep, if anything.

    Args:
        warning (str | None): What it could not keep.
        session_id (str): The runtimeSessionId of the conversation.
    """
    if warning is not None:
        logger.warning("%s (session: %s)", warning, session_id)


@dataclass(frozen=True)
class Answered:
    """A message whose questions all have their answers."""

    state: CollectionState
    # The message's blocks, which show the answers.
    blocks: list[dict]


async def take_press(
    client: AsyncWebClient, pressed: Press, thread: Thread
) -> Answered | None:
    """
    Take the answer a press gives, and show it in the message.

    Args:
        client (AsyncWebClient): The Slack Web API client.
        pressed (Press): The press.
        thread (Thread): The thread of the message.

    Returns:
        Answered | None: The answers, once every question of the message has
            one; None while the message still waits for another press.
    """
    interrupt_id = pressed.widget.interrupt_id
    press = await read_question(client, pressed)
    if press is None:
        logger.warning(
            "Ignoring a button press on a message that is gone (session: %s)",
            thread.session_id,
        )
        return None
    state = parse_collection_state(press.message)
    if state is None:
        logger.warning(
            "Ignoring a button press without collection metadata (session: %s)",
            thread.session_id,
        )
        return None
    taken = take_answer(
        press, state, time_zone=await find_presser_time_zone(client, press, state)
    )
    match taken:
        case str():
            logger.warning(
                "Ignoring %s (interrupt: %s, session: %s)",
                taken,
                interrupt_id,
                thread.session_id,
            )
            return None
        case IncompleteForm():
            shown = show_form_answer_problems(
                press.blocks, state, interrupt_id=interrupt_id, problems=taken.problems
            )
            await update_questions(client, press, thread, shown, state)
            return None
        case AnswerTooLong():
            logger.warning(
                "An answer does not fit the message's metadata "
                "(interrupt: %s, session: %s)",
                interrupt_id,
                thread.session_id,
            )
            await client.chat_postEphemeral(
                channel=press.channel_id,
                thread_ts=press.thread_ts,
                user=press.user_id,
                text=ANSWER_TOO_LONG_TEXT,
            )
            return None
        case CollectionState():
            # One line per answer, not one per resume: a single stop can carry
            # several questions, and a line at resume time would keep only the
            # last presser. The answer itself stays out — a free-text `input`
            # carries whatever was typed.
            logger.info(
                "Interrupt answered (interrupt: %s, user: %s, session: %s)",
                interrupt_id,
                press.user_id,
                thread.session_id,
            )
            names = await display_names.fetch(client, [press.user_id])
            shown = show_answer(press, taken, names=names)
            await update_questions(client, press, thread, shown, taken)
            return Answered(taken, shown) if is_fully_answered(taken) else None
        case _:
            assert_never(taken)


async def read_question(client: AsyncWebClient, press: Press) -> Press | None:
    """
    Read the message of a press as it is now.

    What came with the press is the message as the presser saw it, which an
    answer given since may have changed.

    Args:
        client (AsyncWebClient): The Slack Web API client.
        press (Press): The press.

    Returns:
        Press | None: The press with the message, or None when it is gone.
    """
    response = await client.conversations_replies(
        channel=press.channel_id,
        ts=press.message_ts,
        latest=press.message_ts,
        inclusive=True,
        limit=1,
        include_all_metadata=True,
    )
    return with_message_now(press, response.get("messages"))


async def find_presser_time_zone(
    client: AsyncWebClient, press: Press, state: CollectionState
) -> tzinfo:
    """
    Find the presser's time zone, for a press that is read with it.

    Args:
        client (AsyncWebClient): The Slack Web API client.
        press (Press): The press.
        state (CollectionState): The collection state.

    Returns:
        tzinfo: The time zone; UTC when the press needs none, or Slack gives
            none.
    """
    user = None
    if needs_time_zone(press, state):
        response = await client.users_info(user=press.user_id)
        user = response.get("user")
    return find_time_zone(read_time_zone(user))


async def update_questions(
    client: AsyncWebClient,
    press: Press,
    thread: Thread,
    blocks: Sequence[dict],
    state: CollectionState,
) -> None:
    """
    Show new blocks in the message of a press.

    Args:
        client (AsyncWebClient): The Slack Web API client.
        press (Press): The press.
        thread (Thread): The thread of the message.
        blocks (Sequence[dict]): The blocks.
        state (CollectionState): The collection state to carry.
    """
    message = build_question_message(blocks, state)
    warn_of_loss(message.warning, thread.session_id)
    await client.chat_update(
        channel=press.channel_id,
        ts=press.message_ts,
        text=message.text,
        blocks=message.blocks,
        metadata=message.metadata,
    )
