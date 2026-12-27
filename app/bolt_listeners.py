"""Responds to new Slack posts by streaming the agent's reply.

This is the I/O shell: it filters incoming posts, fetches conversation
history, invokes the AgentCore agent, and renders the streamed reply through
the chat streaming API (chat.startStream / appendStream / stopStream via
`RotatingChatStream`, which rolls the reply over to a follow-up message when
Slack's per-message length limit is hit). One Slack thread is one
conversation and one agent session, in channels and DMs alike. A run that
stops on interrupts gets a button message in the thread, and the presses
come back here as block_actions, resuming the agent once every question is
answered. All classification and formatting is delegated to the pure
`*_logic` modules.
"""

from __future__ import annotations

import logging
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
)
from contextlib import aclosing
from dataclasses import replace
from uuid import uuid4

from cobito import (
    TIMEOUT_TEXT,
    Arrival,
    DisplayNames,
    FileCache,
    FileToFetch,
    ParentMentions,
    QueuedRequest,
    ReplyRenderer,
    RotatingChatStream,
    WaitingReaction,
    add_request,
    apply_history_cut,
    collect_user_ids,
    compact_to_payload_budget,
    determine_thread_ts_to_reply,
    fetch_files,
    get_replies,
    is_addressed_to_bot,
    is_post_from_bot,
    report_reply_failure,
    select_files,
    send_with_resend,
)
from slack_bolt.context.base_context import BaseContext
from slack_sdk.web.async_client import AsyncWebClient

from app.agent_logic import build_runtime_session_id, build_runtime_user_id
from app.agent_service import (
    AgentBusy,
    AgentSilenceTimeout,
    AgentUnreachable,
    stream_agent_events,
    stream_agent_resume_events,
)
from app.agui_logic import build_thread_id
from app.bolt_logic import (
    extract_user_id_from_context,
)
from app.converse_logic import (
    FILE_BLOCK_OVERHEAD_BYTES,
    ContentBlock,
    Message,
    build_file_block,
    build_messages,
)
from app.env import Env
from app.file_cache_service import open_file_cache
from app.interrupt_logic import (
    CollectionState,
    add_overflow_notice,
    append_context_notice,
    build_agui_answers,
    build_collection_metadata,
    build_fallback_text,
    build_interrupt_blocks,
    fits_metadata,
    form_needs_time_zone,
    has_room_for_answers,
    initial_collection_state,
    is_fully_answered,
    parse_action_answer,
    parse_collection_state,
    read_form_answer,
    record_answer,
    replace_answered_blocks,
    replace_answered_form,
    show_form_answer_problems,
)
from app.paused_run_service import load_messages, store_messages
from app.stream_logic import (
    FinalStreamError,
    HeldMessages,
    Interrupt,
    RenderEvent,
    RunStopped,
    StreamError,
)

logger = logging.getLogger(__name__)

# What the bot has looked up about its threads, kept for the life of the
# process: the names of the people and apps they mention, and whether each
# thread's parent post mentions the bot.
_names = DisplayNames()
_parent_mentions = ParentMentions()

# The message metadata event Welt records where a conversation was cut.
HISTORY_EVENT_TYPE = "welt_history"


# The failures to invoke an agent that the conversation has no part in.
_REFUSALS = (AgentBusy, AgentUnreachable)


class AgentReplyError(Exception):
    """The agent's stream reported an error instead of completing the reply."""


class FinalReplyError(AgentReplyError):
    """An agent error that sending the conversation again cannot help."""


class RunStoppedError(FinalReplyError):
    """The agent's own side stopped the run before its reply was complete."""


# Fixed texts of Welt's own messages — deliberately not configurable, so
# the frame around the conversation reads the same on every deployment. The
# failure, timeout, and shutdown notes are cobito's, shared with every app
# built on it.
RESUME_FAILURE_TEXT = (
    ":warning: Could not resume the agent. The approval may have "
    "expired or already been answered — ask again if needed."
)
AGENT_BUSY_TEXT = ":warning: The agent is busy right now. Please try again in a moment."
AGENT_UNREACHABLE_TEXT = (
    ":warning: Could not reach the agent. Please tell whoever runs this bot."
)
RUN_STOPPED_TEXT = ":warning: The agent stopped before it finished."
# Only some agents need what did not fit, and Welt cannot tell which.
PAUSED_RUN_TOO_LARGE_TEXT = (
    ":warning: This is too large for Welt to keep with the question, so some "
    "agents may not be able to carry on after the answer."
)
# For whoever answered, with the question left open and what they typed in it.
ANSWER_TOO_LONG_TEXT = (
    ":warning: There is no room to keep this answer while other questions are "
    "open. Answer the others first, or shorten it."
)
# What stands in for a button message whose blocks read as nothing at all.
# Every message Welt builds says more than this; it is here so that `text`
# is never empty.
INTERRUPT_PROMPT_TEXT = "The agent needs your decision to continue."
FORM_TOO_LARGE_TEXT = (
    ":warning: The agent asked with a form too large for Slack to keep with "
    "the question, so it cannot be answered here."
)


def _refusal_text(error: AgentBusy | AgentUnreachable) -> str:
    return AGENT_BUSY_TEXT if isinstance(error, AgentBusy) else AGENT_UNREACHABLE_TEXT


async def respond_to_new_post(
    *,
    env: Env,
    context: BaseContext,
    payload: dict,
    client: AsyncWebClient,
) -> None:
    """
    Respond to a new Slack post.

    Filters irrelevant posts, builds the conversation history, and streams
    the agent's reply into the thread. Takes `BaseContext` — the data shared
    by the sync and async Bolt contexts — so both entry points (Socket Mode
    and Lambda) can call it.

    Args:
        env (Env): The validated configuration.
        context (BaseContext): The Bolt context object.
        payload (dict): The payload of the incoming Slack post.
        client (AsyncWebClient): The Slack Web API client.

    Returns:
        None
    """
    if context.channel_id is None:
        raise ValueError("context.channel_id cannot be None")
    user_id = extract_user_id_from_context(context)
    if user_id is None:
        raise ValueError("User ID could not be determined from context")

    if is_post_from_bot(payload):
        return

    channel_id = context.channel_id
    reply_thread_ts = determine_thread_ts_to_reply(payload)
    try:
        addressed = await is_addressed_to_bot(
            client,
            payload,
            channel_id=channel_id,
            bot_user_id=context.bot_user_id,
            parent_mentions=_parent_mentions,
        )
    except Exception:
        # Only a post that neither mentions the bot nor is in a DM gets
        # here, so it may well be in a thread among people, where a note
        # would be noise. In the bot's own thread, a person can mention the
        # bot to be answered.
        logger.exception(
            "Could not tell whether a post is meant for the bot, so it is "
            "left unanswered (channel: %s, thread: %s)",
            channel_id,
            reply_thread_ts,
        )
        return
    if not addressed:
        return

    async def read_replies() -> list[dict]:
        return await get_replies(
            client, payload, channel_id=channel_id, user_id=user_id
        )

    await answer_in_thread(
        env=env,
        client=client,
        channel_id=channel_id,
        team_id=context.team_id,
        bot_user_id=context.bot_user_id,
        bot_token=context.bot_token,
        bot_scopes=(
            context.authorize_result.bot_scopes
            if context.authorize_result is not None
            else None
        ),
        recipient_user_id=user_id,
        runtime_user_id=user_id,
        reply_thread_ts=reply_thread_ts,
        waiting_ts=payload["ts"],
        read_replies=read_replies,
    )


async def answer_queued_request(
    *,
    env: Env,
    client: AsyncWebClient,
    request: QueuedRequest,
    thread_ts: str,
    team_id: str | None,
    bot_user_id: str,
    bot_scopes: Collection[str] | None,
) -> None:
    """
    Answer a request that reached Welt from outside Slack.

    cobito has posted the opening of the answer; this streams the reply into
    its thread. The conversation is the thread as it stands, with the prompt
    after it as a message from nobody in particular, sent on nobody's behalf
    (`cobito.add_request`). What the thread keeps is the opening.

    Args:
        env (Env): The validated configuration.
        client (AsyncWebClient): The Slack Web API client.
        request (QueuedRequest): The request.
        thread_ts (str): The thread the opening went into.
        team_id (str | None): The workspace's team ID.
        bot_user_id (str): Welt's own user ID.
        bot_scopes (Collection[str] | None): The bot token's scopes.

    Returns:
        None
    """

    async def read_replies() -> list[dict]:
        replies = await get_replies(
            client,
            {"thread_ts": thread_ts},
            channel_id=request.channel,
            user_id=bot_user_id,
        )
        return add_request(replies, request, bot_user_id=bot_user_id)

    await answer_in_thread(
        env=env,
        client=client,
        channel_id=request.channel,
        team_id=team_id,
        bot_user_id=bot_user_id,
        bot_token=env.slack_bot_token,
        bot_scopes=bot_scopes,
        # The stream shows live to its recipient only. A request is nobody's,
        # so that is Welt itself, and the reply appears once it is done.
        recipient_user_id=bot_user_id,
        # Nobody Slack verified asked, so the turn names no user.
        runtime_user_id=None,
        reply_thread_ts=thread_ts,
        waiting_ts=thread_ts,
        read_replies=read_replies,
    )


async def answer_in_thread(
    *,
    env: Env,
    client: AsyncWebClient,
    channel_id: str,
    team_id: str | None,
    bot_user_id: str | None,
    bot_token: str | None,
    bot_scopes: Collection[str] | None,
    recipient_user_id: str,
    runtime_user_id: str | None,
    reply_thread_ts: str,
    waiting_ts: str,
    read_replies: Callable[[], Awaitable[list[dict]]],
) -> None:
    """
    Stream the agent's reply to a conversation into a Slack thread.

    Marks the post being worked on, reads the conversation, cuts it to what
    the agent is sent, and streams the reply, resending a conversation the
    agent failed on before it replied. A failure is reported in the thread.

    Args:
        env (Env): The validated configuration.
        client (AsyncWebClient): The Slack Web API client.
        channel_id (str): The channel to reply in.
        team_id (str | None): The workspace's team ID.
        bot_user_id (str | None): Welt's own user ID.
        bot_token (str | None): The bot token, for downloading files.
        bot_scopes (Collection[str] | None): The bot token's scopes.
        recipient_user_id (str): Who the reply streams live for.
        runtime_user_id (str | None): The verified Slack user the turn is
            on behalf of, as the agent's runtimeUserId; None for nobody.
        reply_thread_ts (str): The thread to reply in.
        waiting_ts (str): The post to mark while the reply is worked on.
        read_replies (Callable[[], Awaitable[list[dict]]]): Reads the
            conversation, as Slack replies in chronological order.

    Returns:
        None
    """
    # Built here rather than at the invoke below so the log lines in this
    # handler — the failure path included — carry the same value AgentCore
    # Observability keys its traces by.
    session_id = build_runtime_session_id(
        team_id=team_id,
        channel_id=channel_id,
        thread_ts=reply_thread_ts,
    )
    streamer = None
    waiting = None
    file_cache = None
    try:
        file_cache = open_file_cache(env.file_bucket, team_id)
        waiting = WaitingReaction(client, channel_id=channel_id, message_ts=waiting_ts)
        await waiting.add()
        thread = await read_replies()
        replies, file_blocks, display_names = await gather_conversation(
            env=env,
            client=client,
            file_cache=file_cache,
            replies=thread,
            bot_user_id=bot_user_id,
            bot_token=bot_token,
            bot_scopes=bot_scopes,
        )
        streamer = RotatingChatStream(
            client,
            channel=channel_id,
            thread_ts=reply_thread_ts,
            recipient_team_id=team_id,
            recipient_user_id=recipient_user_id,
            buffer_size=env.slack_stream_buffer_size,
        )

        # A failure before the agent sent anything is resent: once as it
        # was, then without the oldest turns (see `cobito.send_with_resend`).
        # One after it started is not, since the agent may already have run
        # tools, and neither is Welt's own silence timeout or an agent that is
        # busy or unreachable, which no overflow causes.
        async def send(
            sent: list[dict], metadata: dict | None, arrival: Arrival
        ) -> None:
            # A resend gets a thread of its own too: the one the failed try
            # ran on may hold what it left there.
            agui_thread_id = build_thread_id(session_id, turn_id=str(uuid4()))
            # A failed Slack call stops the reading here, so the stream is
            # closed here too, and the agent's response with it.
            async with aclosing(
                stream_agent_events(
                    agent_arn=env.agent_arn,
                    agent_qualifier=env.agent_qualifier,
                    messages=build_messages(
                        sent,
                        bot_user_id=bot_user_id,
                        file_blocks_by_id=file_blocks,
                        display_names=display_names,
                    ),
                    session_id=session_id,
                    user_id=(
                        None
                        if runtime_user_id is None
                        else build_runtime_user_id(
                            team_id=team_id, user_id=runtime_user_id
                        )
                    ),
                    thread_id=agui_thread_id,
                    # Only a queued request is asked by nobody.
                    last_is_posted=runtime_user_id is not None,
                )
            ) as stream:
                await stream_reply_with_interrupt_prompt(
                    env=env,
                    client=client,
                    channel_id=channel_id,
                    thread_ts=reply_thread_ts,
                    streamer=streamer,
                    events=arrival.watch(stream),
                    session_id=session_id,
                    metadata=metadata,
                    agui_thread_id=agui_thread_id,
                )

        await send_with_resend(
            replies,
            send,
            bot_user_id=bot_user_id,
            event_type=HISTORY_EVENT_TYPE,
            resendable=lambda error: (
                not isinstance(
                    error, (AgentSilenceTimeout, FinalReplyError, *_REFUSALS)
                )
            ),
            # A RUN_ERROR is how an agent reports the failure itself — a
            # conversation its model refused among them — so it does not count
            # as the agent having started on the reply.
            counts=lambda event: not isinstance(event, StreamError),
            log_suffix=f" (session: {session_id})",
        )
    except AgentSilenceTimeout:
        logger.warning("The agent went quiet (session: %s)", session_id)
        await report_reply_failure(
            client,
            channel_id=channel_id,
            thread_ts=reply_thread_ts,
            streamer=streamer,
            text=TIMEOUT_TEXT,
        )
    except _REFUSALS as error:
        logger.exception("Failed to invoke the agent (session: %s)", session_id)
        await report_reply_failure(
            client,
            channel_id=channel_id,
            thread_ts=reply_thread_ts,
            streamer=streamer,
            text=_refusal_text(error),
        )
    except RunStoppedError:
        logger.warning("The agent stopped the run (session: %s)", session_id)
        await report_reply_failure(
            client,
            channel_id=channel_id,
            thread_ts=reply_thread_ts,
            streamer=streamer,
            text=RUN_STOPPED_TEXT,
        )
    except Exception:
        logger.exception("Failed to reply (session: %s)", session_id)
        await report_reply_failure(
            client,
            channel_id=channel_id,
            thread_ts=reply_thread_ts,
            streamer=streamer,
        )
    finally:
        if waiting is not None:
            await waiting.clear()
        if file_cache is not None:
            await file_cache.settle()


async def gather_conversation(
    *,
    env: Env,
    client: AsyncWebClient,
    file_cache: FileCache | None,
    replies: list[dict],
    bot_user_id: str | None,
    bot_token: str | None,
    bot_scopes: Collection[str] | None,
) -> tuple[list[dict], dict[str, ContentBlock], dict[str, str]]:
    """
    Cut the thread to what the agent is sent, and fetch what goes with it.

    Args:
        env (Env): The validated configuration.
        client (AsyncWebClient): The Slack Web API client.
        file_cache (FileCache | None): The copies of files to look in before
            downloading them.
        replies (list[dict]): The thread's replies, in chronological order.
        bot_user_id (str | None): Welt's own user ID.
        bot_token (str | None): The bot token, for downloading files.
        bot_scopes (Collection[str] | None): The bot token's scopes.

    Returns:
        tuple[list[dict], dict[str, ContentBlock], dict[str, str]]: The
            replies to send, their files by Slack file ID, and the names by
            Slack ID.
    """
    replies = apply_history_cut(
        replies,
        bot_user_id=bot_user_id,
        event_type=HISTORY_EVENT_TYPE,
    )
    selections = select_files(
        replies,
        bot_user_id=bot_user_id,
        bot_scopes=bot_scopes,
        allowed_modalities=env.file_input_modalities,
    )
    # Names are read before the thread is trimmed, so what the budget
    # counts is the text the payload will carry.
    display_names = await _names.fetch(
        client, collect_user_ids(replies, bot_user_id=bot_user_id)
    )
    replies, selections = compact_to_payload_budget(
        replies,
        selections,
        bot_user_id=bot_user_id,
        display_names=display_names,
        file_overhead_bytes=FILE_BLOCK_OVERHEAD_BYTES,
    )
    file_blocks = await fetch_file_blocks_for_selections(
        bot_token, selections, file_cache
    )
    return replies, file_blocks, display_names


async def fetch_file_blocks_for_selections(
    bot_token: str | None,
    selections: list[FileToFetch],
    file_cache: FileCache | None,
) -> dict[str, ContentBlock]:
    """
    Download the selected files.

    Args:
        bot_token (str | None): The bot token.
        selections (list[FileToFetch]): The files that survived the trim.
        file_cache (FileCache | None): The copies of files to look in before
            downloading them.

    Returns:
        dict[str, ContentBlock]: Content blocks keyed by Slack file ID.
    """
    if not selections:
        return {}
    if bot_token is None:
        raise ValueError("bot_token cannot be None")
    return await fetch_files(
        selections, bot_token=bot_token, build=build_file_block, cache=file_cache
    )


async def stream_reply_with_interrupt_prompt(
    *,
    env: Env,
    client: AsyncWebClient,
    channel_id: str,
    thread_ts: str,
    streamer: RotatingChatStream,
    events: AsyncIterator[RenderEvent],
    session_id: str,
    agui_thread_id: str,
    metadata: dict | None = None,
) -> None:
    """
    Render the reply stream, then prompt for its interrupts, if any.

    A run that stopped for human input ends its stream with interrupt
    events; after the streamed reply is finalized, they become one
    button-carrying message in the thread, its metadata holding the
    collection state the button presses fill in. The interrupt ids and names
    go to the log only — the rendering is derived from each reason.

    Takes the session ID already built rather than the parts to build it
    from, so the correlation ID has one place it is assembled.

    Args:
        env (Env): The validated configuration.
        client (AsyncWebClient): The Slack Web API client.
        channel_id (str): The ID of the channel being replied in.
        thread_ts (str): The thread timestamp being replied to.
        streamer (RotatingChatStream): The stream helper for this reply.
        events (AsyncIterator[RenderEvent]): Parsed agent stream events.
        session_id (str): The AgentCore session ID for this conversation.
        agui_thread_id (str): The AG-UI thread the run is on, for its
            questions to be answered on.
        metadata (dict | None): Message metadata for the streamed reply.

    Returns:
        None
    """
    interrupts, held = await stream_agent_reply_to_slack(
        streamer=streamer,
        events=events,
        metadata=metadata,
    )
    if not interrupts:
        return
    logger.info(
        "Prompting for %d interrupt(s) (interrupts: %s, session: %s)",
        len(interrupts),
        {interrupt.id: interrupt.name for interrupt in interrupts},
        session_id,
    )
    blocks = build_interrupt_blocks(interrupts)
    state = initial_collection_state(
        interrupts, agui_thread_id=agui_thread_id, agui_messages=held
    )
    if held and env.paused_run_bucket is not None and not fits_metadata(state):
        try:
            key = await store_messages(env.paused_run_bucket, held)
            state = replace(state, agui_messages=(), agui_messages_key=key)
        except Exception:
            # What fits the metadata is kept all the same.
            logger.exception("Failed to store a paused run (session: %s)", session_id)
    if state.agui_forms and not has_room_for_answers(state):
        # Slack would drop the metadata, and the form's schema with it.
        logger.warning(
            "A form does not fit the question's metadata (session: %s)", session_id
        )
        await client.chat_postMessage(
            channel=channel_id, thread_ts=thread_ts, text=FORM_TOO_LARGE_TEXT
        )
        return
    question_metadata = build_collection_metadata(state)
    kept = question_metadata["event_payload"].keys()
    if held and not kept & {"agui_messages", "agui_messages_key"}:
        blocks = add_overflow_notice(blocks, PAUSED_RUN_TOO_LARGE_TEXT)
    await client.chat_postMessage(
        channel=channel_id,
        thread_ts=thread_ts,
        text=build_fallback_text(blocks, default=INTERRUPT_PROMPT_TEXT),
        blocks=blocks,
        metadata=question_metadata,
    )


async def stream_agent_reply_to_slack(
    *,
    streamer: RotatingChatStream,
    events: AsyncIterator[RenderEvent],
    metadata: dict | None = None,
) -> tuple[list[Interrupt], tuple[dict, ...]]:
    """
    Render the agent's event stream into the streaming reply.

    Text deltas, tool use, tool results, and generated files go to
    `cobito.ReplyRenderer`: text is appended as Markdown, and each tool shows
    as a task, marked complete (or error) when its tool result arrives — or
    when the next text or tool does, for agents that do not send tool
    results. The model thinking shows as a task until its next text or tool. A generated file is uploaded to the thread, where it appears as
    its own message alongside the streamed reply. The message
    is finalized with chat.stopStream; a run that rendered nothing (one that
    stopped on interrupts alone) leaves no streamed message at all. A reply
    that outgrows Slack's
    per-message limit continues in a follow-up message (see
    `RotatingChatStream`). Interrupt events are collected and handed back —
    posting the button prompt is the caller's move, after the reply is
    finalized.

    Args:
        streamer (RotatingChatStream): The stream helper for this reply.
        events (AsyncIterator[RenderEvent]): Parsed agent stream events.
        metadata (dict | None): Message metadata for the finished reply.

    Returns:
        tuple[list[Interrupt], tuple[dict, ...]]: The interrupts the run
            stopped on, stream order, and the messages to hold with them.
    """
    renderer = ReplyRenderer(streamer)
    interrupts: list[Interrupt] = []
    held: tuple[dict, ...] = ()
    async for event in events:
        if isinstance(event, StreamError):
            if isinstance(event, RunStopped):
                raise RunStoppedError(event.message)
            error = (
                FinalReplyError
                if isinstance(event, FinalStreamError)
                else AgentReplyError
            )
            raise error(f"The agent reported an error: {event.message}")
        if isinstance(event, Interrupt):
            interrupts.append(event)
            continue
        if isinstance(event, HeldMessages):
            held = event.messages
            continue
        await renderer.handle(event)
    await renderer.finish(metadata=metadata)
    return interrupts, held


async def respond_to_interrupt_action(
    *,
    env: Env,
    context: BaseContext,
    body: dict,
    payload: dict,
    client: AsyncWebClient,
) -> None:
    """
    Respond to a press of an interrupt button.

    Records the answer into the button message's metadata and replaces the
    pressed button row with a visible receipt (which doubles as the guard
    against double presses). Once every interrupt of the stop is answered,
    the collected answers resume the agent on the same session and the
    continued reply streams into the thread as usual. Anyone who can see
    the thread may press — the trust boundary is channel membership; the
    presser is recorded in the metadata and shown next to the receipt.
    Expiry is optimistic: the resume is always attempted, and one that
    fails outright (the agent's session is gone, or AGENT_ARN moved
    elsewhere) puts a notice under the buttons; a failure after the reply
    started streaming takes the usual reply-failure route.

    Near-simultaneous presses on different rows can lose one metadata
    update; accepted for now — pressing the lost row again recovers. So
    is a duplicate answer to one question (a double press, or a double
    Enter in the text field): both handlers see the pre-answer message,
    so the duplicate's resume loses against the consumed interrupt and
    puts the resume-failure notice under the questions — misleading only
    until the first resume's reply streams in. Deduplicating would take
    state outside the message (Welt keeps none), so the notice's wording
    covers it instead.

    Args:
        env (Env): The validated configuration.
        context (BaseContext): The Bolt context object.
        body (dict): The full block_actions payload (for the message).
        payload (dict): The pressed action from the block_actions payload.
        client (AsyncWebClient): The Slack Web API client.

    Returns:
        None
    """
    if context.channel_id is None:
        raise ValueError("context.channel_id cannot be None")
    user_id = extract_user_id_from_context(context)
    if user_id is None:
        raise ValueError("User ID could not be determined from context")

    message = body.get("message")
    # No thread to key a session on, so these two carry the channel and the
    # presser instead: the press was dropped, and the one person who knows
    # what was clicked is the one who clicked it.
    if not isinstance(message, dict):
        logger.warning(
            "Ignoring a button press that carried no message (channel: %s, user: %s)",
            context.channel_id,
            user_id,
        )
        return
    message_ts = message.get("ts")
    thread_ts = message.get("thread_ts")
    if not isinstance(message_ts, str) or not isinstance(thread_ts, str):
        logger.warning(
            "Ignoring a button press without message timestamps "
            "(channel: %s, user: %s)",
            context.channel_id,
            user_id,
        )
        return

    # Built here rather than at the resume invoke below so the log lines in
    # this handler — the ignored presses and the failure path included —
    # carry the same value AgentCore Observability keys its traces by.
    session_id = build_runtime_session_id(
        team_id=context.team_id,
        channel_id=context.channel_id,
        thread_ts=thread_ts,
    )
    streamer = None
    waiting = None
    events: AsyncGenerator[RenderEvent, None] | None = None
    file_cache = None
    try:
        file_cache = open_file_cache(env.file_bucket, context.team_id)
        action_id = payload.get("action_id")
        if not isinstance(action_id, str):
            logger.warning(
                "Ignoring a button press without an action id (session: %s)",
                session_id,
            )
            return
        pressed = parse_action_answer(payload)
        if pressed is None:
            logger.warning(
                "Ignoring a button press with an unreadable answer (session: %s)",
                session_id,
            )
            return
        interrupt_id, choice, source = pressed
        original_blocks = message.get("blocks")
        if not isinstance(original_blocks, list):
            logger.warning(
                "Ignoring a button press whose message has no blocks (session: %s)",
                session_id,
            )
            return
        # Marking the button message right away is the fastest visible
        # acknowledgment of the press, which softens the double-press
        # window the docstring describes.
        waiting = WaitingReaction(
            client, channel_id=context.channel_id, message_ts=message_ts
        )
        await waiting.add()

        state = parse_collection_state(message)
        if state is None:
            # Some surfaces omit metadata from the block_actions payload;
            # re-fetch the message with metadata included.
            state = parse_collection_state(
                await fetch_button_message(
                    client=client,
                    channel_id=context.channel_id,
                    message_ts=message_ts,
                )
            )
        if state is None:
            logger.warning(
                "Ignoring a button press without collection metadata (session: %s)",
                session_id,
            )
            return
        if source == "form":
            time_zone = None
            if form_needs_time_zone(state, interrupt_id):
                user = (await client.users_info(user=user_id))["user"]
                time_zone = user.get("tz")
            read = read_form_answer(
                state,
                interrupt_id=interrupt_id,
                press_state=body.get("state"),
                time_zone=time_zone,
            )
            if read is None:
                logger.warning(
                    "Ignoring a Send for a question not asked as a form "
                    "(interrupt: %s, session: %s)",
                    interrupt_id,
                    session_id,
                )
                return
            if isinstance(read, list):
                shown = show_form_answer_problems(
                    original_blocks, state, interrupt_id=interrupt_id, problems=read
                )
                await client.chat_update(
                    channel=context.channel_id,
                    ts=message_ts,
                    text=build_fallback_text(shown, default=INTERRUPT_PROMPT_TEXT),
                    blocks=shown,
                    metadata=build_collection_metadata(state),
                )
                return
            choice = read
        updated = record_answer(
            state,
            interrupt_id=interrupt_id,
            value=choice,
            source=source,
            user_id=user_id,
        )
        if updated is None:
            logger.warning(
                "Ignoring a button press for an unknown interrupt "
                "(interrupt: %s, session: %s)",
                interrupt_id,
                session_id,
            )
            return
        # The last answer goes straight to the agent, so it needs no room.
        if not is_fully_answered(updated) and not has_room_for_answers(updated):
            logger.warning(
                "An answer does not fit the message's metadata "
                "(interrupt: %s, session: %s)",
                interrupt_id,
                session_id,
            )
            await client.chat_postEphemeral(
                channel=context.channel_id,
                thread_ts=thread_ts,
                user=user_id,
                text=ANSWER_TOO_LONG_TEXT,
            )
            return
        # One line per answer, not one per resume: a single stop can carry
        # several questions, and a line at resume time would keep only the
        # last presser. The answer itself stays out — a free-text `input`
        # carries whatever was typed.
        logger.info(
            "Interrupt answered (interrupt: %s, user: %s, session: %s)",
            interrupt_id,
            user_id,
            session_id,
        )

        presser_name = await fetch_display_name(client=client, user_id=user_id)
        if source in ("form", "cancel"):
            replaced_blocks = replace_answered_form(
                original_blocks,
                state,
                interrupt_id=interrupt_id,
                presser_name=presser_name,
                answer=choice,
            )
        else:
            replaced_blocks = replace_answered_blocks(
                original_blocks,
                action_id=action_id,
                presser_name=presser_name,
                answer=choice,
            )
        shown_blocks = (
            replaced_blocks if replaced_blocks is not None else original_blocks
        )
        await client.chat_update(
            channel=context.channel_id,
            ts=message_ts,
            text=build_fallback_text(shown_blocks, default=INTERRUPT_PROMPT_TEXT),
            blocks=shown_blocks,
            metadata=build_collection_metadata(updated),
        )

        if not is_fully_answered(updated):
            return
        runtime_user_id = build_runtime_user_id(
            team_id=context.team_id, user_id=user_id
        )
        events = resume_run(
            env=env,
            context=context,
            client=client,
            file_cache=file_cache,
            channel_id=context.channel_id,
            thread_ts=thread_ts,
            message_ts=message_ts,
            user_id=user_id,
            state=updated,
            session_id=session_id,
            runtime_user_id=runtime_user_id,
        )
        # Peek at the first event before opening a streaming reply: a resume
        # that cannot happen at all (the agent's session is gone, AGENT_ARN
        # moved elsewhere) fails right here, and gets a notice under the
        # buttons instead of an empty reply bubble. A failure after the
        # reply started streaming takes the usual reply-failure route below.
        first: RenderEvent | None = None
        notice_text = RESUME_FAILURE_TEXT
        try:
            first = await anext(aiter(events), None)
        except AgentSilenceTimeout:
            logger.warning("The agent went quiet on resume (session: %s)", session_id)
            notice_text = TIMEOUT_TEXT
        except _REFUSALS as error:
            logger.exception("Failed to invoke the agent (session: %s)", session_id)
            notice_text = _refusal_text(error)
        except Exception:
            logger.exception("Failed to resume the agent (session: %s)", session_id)
        if first is None or isinstance(first, StreamError):
            if isinstance(first, RunStopped):
                notice_text = RUN_STOPPED_TEXT
            if isinstance(first, StreamError):
                logger.error(
                    "The agent reported an error on resume (error: %s, session: %s)",
                    first.message,
                    session_id,
                )
            noticed_blocks = append_context_notice(shown_blocks, notice_text)
            await client.chat_update(
                channel=context.channel_id,
                ts=message_ts,
                text=build_fallback_text(noticed_blocks, default=INTERRUPT_PROMPT_TEXT),
                blocks=noticed_blocks,
                metadata=build_collection_metadata(updated),
            )
            return
        streamer = RotatingChatStream(
            client,
            channel=context.channel_id,
            thread_ts=thread_ts,
            recipient_team_id=context.team_id,
            recipient_user_id=user_id,
            buffer_size=env.slack_stream_buffer_size,
        )
        await stream_reply_with_interrupt_prompt(
            env=env,
            client=client,
            channel_id=context.channel_id,
            thread_ts=thread_ts,
            streamer=streamer,
            events=_with_first(first, events),
            session_id=session_id,
            agui_thread_id=updated.agui_thread_id,
        )
    except AgentSilenceTimeout:
        logger.warning("The agent went quiet (session: %s)", session_id)
        await report_reply_failure(
            client,
            channel_id=context.channel_id,
            thread_ts=thread_ts,
            streamer=streamer,
            text=TIMEOUT_TEXT,
        )
    except RunStoppedError:
        logger.warning("The agent stopped the run (session: %s)", session_id)
        await report_reply_failure(
            client,
            channel_id=context.channel_id,
            thread_ts=thread_ts,
            streamer=streamer,
            text=RUN_STOPPED_TEXT,
        )
    except Exception:
        logger.exception("Failed to reply (session: %s)", session_id)
        await report_reply_failure(
            client,
            channel_id=context.channel_id,
            thread_ts=thread_ts,
            streamer=streamer,
        )
    finally:
        # The resumed reply is read no further, whether it ended, failed, or
        # stopped at its first event: its response is closed here rather than
        # whenever the stream is collected.
        if events is not None:
            await events.aclose()
        if waiting is not None:
            await waiting.clear()
        if file_cache is not None:
            await file_cache.settle()


async def resume_run(
    *,
    env: Env,
    context: BaseContext,
    client: AsyncWebClient,
    file_cache: FileCache | None,
    channel_id: str,
    thread_ts: str,
    message_ts: str,
    user_id: str,
    state: CollectionState,
    session_id: str,
    runtime_user_id: str,
) -> AsyncGenerator[RenderEvent, None]:
    """
    Gather what an interrupted run is resumed with, and resume it.

    A generator, so that what cannot be gathered, such as a paused run the
    bucket has let go, fails the resume where its failures are reported.

    Args:
        env (Env): The validated configuration.
        context (BaseContext): The Bolt context of the press.
        client (AsyncWebClient): The Slack Web API client.
        file_cache (FileCache | None): The copies of files to look in before
            downloading them.
        channel_id (str): The channel of the thread.
        thread_ts (str): The thread's timestamp.
        message_ts (str): The timestamp of the message with the questions.
        user_id (str): The presser's Slack user ID.
        state (CollectionState): The collection state, fully answered.
        session_id (str): The AgentCore session ID for this conversation.
        runtime_user_id (str): The presser's runtimeUserId.

    Yields:
        RenderEvent: The resumed reply's render events.
    """
    held = state.agui_messages
    if state.agui_messages_key is not None:
        if env.paused_run_bucket is None:
            raise RuntimeError("The paused run is in a bucket that is no longer set")
        held = await load_messages(env.paused_run_bucket, state.agui_messages_key)
    messages = await read_interrupted_conversation(
        env=env,
        context=context,
        client=client,
        file_cache=file_cache,
        channel_id=channel_id,
        thread_ts=thread_ts,
        message_ts=message_ts,
        user_id=user_id,
    )
    async with aclosing(
        stream_agent_resume_events(
            agent_arn=env.agent_arn,
            agent_qualifier=env.agent_qualifier,
            messages=messages,
            held=held,
            answers=build_agui_answers(state),
            thread_id=state.agui_thread_id,
            session_id=session_id,
            user_id=runtime_user_id,
        )
    ) as events:
        async for event in events:
            yield event


async def read_interrupted_conversation(
    *,
    env: Env,
    context: BaseContext,
    client: AsyncWebClient,
    file_cache: FileCache | None,
    channel_id: str,
    thread_ts: str,
    message_ts: str,
    user_id: str,
) -> list[Message]:
    """
    Read the conversation as it stood when the agent asked its questions.

    A resumed AG-UI run carries the conversation too. What people
    have written since the questions were posted is not part of the turn
    being resumed, so it is left for the next one.

    Args:
        env (Env): The validated configuration.
        context (BaseContext): The Bolt context of the press.
        client (AsyncWebClient): The Slack Web API client.
        file_cache (FileCache | None): The copies of files to look in before
            downloading them.
        channel_id (str): The channel of the thread.
        thread_ts (str): The thread's timestamp.
        message_ts (str): The timestamp of the message with the questions.
        user_id (str): The presser's Slack user ID.

    Returns:
        list[Message]: The conversation.
    """
    replies = await get_replies(
        client, {"thread_ts": thread_ts}, channel_id=channel_id, user_id=user_id
    )
    replies, file_blocks, display_names = await gather_conversation(
        env=env,
        client=client,
        file_cache=file_cache,
        replies=[reply for reply in replies if float(reply["ts"]) < float(message_ts)],
        bot_user_id=context.bot_user_id,
        bot_token=context.bot_token,
        bot_scopes=(
            context.authorize_result.bot_scopes
            if context.authorize_result is not None
            else None
        ),
    )
    return build_messages(
        replies,
        bot_user_id=context.bot_user_id,
        file_blocks_by_id=file_blocks,
        display_names=display_names,
    )


async def _with_first(
    first: RenderEvent, rest: AsyncIterator[RenderEvent]
) -> AsyncIterator[RenderEvent]:
    # Reattach the peeked-at first event in front of the remaining stream.
    yield first
    async for event in rest:
        yield event


async def fetch_button_message(
    *,
    client: AsyncWebClient,
    channel_id: str,
    message_ts: str,
) -> dict | None:
    """
    Fetch a button message with its metadata included.

    Args:
        client (AsyncWebClient): The Slack Web API client.
        channel_id (str): The ID of the channel holding the message.
        message_ts (str): The timestamp of the button message.

    Returns:
        dict | None: The message, or None if it could not be found.
    """
    response = await client.conversations_replies(
        channel=channel_id,
        ts=message_ts,
        latest=message_ts,
        inclusive=True,
        limit=1,
        include_all_metadata=True,
    )
    messages: list = response.get("messages", [])
    for message in messages:
        if isinstance(message, dict) and message.get("ts") == message_ts:
            return message
    return None


async def fetch_display_name(*, client: AsyncWebClient, user_id: str) -> str:
    """
    Fetch a user's display name for the pressed-button receipt.

    The name is a decoration on the receipt line: the answer is already
    recorded by the time it is asked for, so a lookup that fails for any
    reason leaves the raw ID in place rather than failing the press.

    Args:
        client (AsyncWebClient): The Slack Web API client.
        user_id (str): The presser's Slack user ID.

    Returns:
        str: The display name, falling back to the raw user ID when the
            profile is unreadable (for example, an install that predates
            the users:read scope).
    """
    names = await _names.fetch(client, [user_id])
    return names.get(user_id, user_id)
