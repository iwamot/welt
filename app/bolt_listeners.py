"""Responds to new Slack posts by streaming the agent's reply.

This is the I/O shell: it filters incoming posts, fetches conversation
history, invokes the AgentCore agent, and renders the streamed reply through
the chat streaming API (chat.startStream / appendStream / stopStream via
`cobito.streamed_reply`, which rolls the reply over to a follow-up message
when Slack's per-message length limit is hit). One Slack thread is one
conversation and one agent session, in channels and DMs alike. A run that
stops on interrupts gets a button message in the thread, and the presses
come back here as block_actions, resuming the agent once every question is
answered. All classification and formatting is delegated to the pure
`*_logic` modules.

The listeners take `BaseContext` — the data shared by the sync and async Bolt
contexts — so both entry points (Socket Mode and Lambda) can call them.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from uuid import uuid4

from cobito import (
    Arrival,
    QueuedRequest,
    add_request,
    get_replies,
    is_post_from_bot,
    send_with_resend,
)
from slack_bolt.context.base_context import BaseContext
from slack_sdk.web.async_client import AsyncWebClient

from app.agent_logic import build_runtime_user_id
from app.agent_service import Agent, stream_run
from app.agui_logic import build_resumed_run, build_run, build_thread_id
from app.attempt import attempt
from app.bolt_logic import (
    Bot,
    acting_user,
    log_suffix,
    read_bot,
    read_post,
    thread_at,
)
from app.conversation_service import (
    HISTORY_EVENT_TYPE,
    gather_conversation,
    is_for_bot,
    read_interrupted_conversation,
)
from app.converse_logic import (
    ThreadSpan,
    build_messages,
    drop_trailing_bot_replies,
    find_span,
)
from app.env_logic import Env
from app.interrupt_logic import (
    CollectionState,
    Press,
    RunInBucket,
    append_context_notice,
    build_agui_answers,
    find_held_messages,
    read_press,
)
from app.question_service import (
    Answered,
    ask_questions,
    one_press_at_a_time,
    take_press,
    update_questions,
)
from app.queue_logic import is_prompt_shown
from app.reply_logic import (
    ReplyFailure,
    counts_as_reply,
    may_resend,
    read_resume_start,
)
from app.reply_service import OpenReply, log_failure, open_reply, show_reply
from app.s3_service import load_messages
from app.stream_logic import AguiMessage, RenderEvent

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Welt:
    """What every reply is made with, for the life of the process."""

    env: Env
    agent: Agent


async def respond_to_new_post(
    *, welt: Welt, context: BaseContext, payload: dict, client: AsyncWebClient
) -> None:
    """
    Respond to a new Slack post.

    Filters irrelevant posts, then streams the agent's reply into the post's
    thread (see `answer_in_thread`).

    Args:
        welt (Welt): What the reply is made with.
        context (BaseContext): The Bolt context object.
        payload (dict): The payload of the incoming Slack post.
        client (AsyncWebClient): The Slack Web API client.

    Returns:
        None
    """
    if is_post_from_bot(payload):
        return
    post = read_post(
        payload,
        user_id=acting_user(
            actor_user_id=context.actor_user_id, user_id=context.user_id
        ),
    )
    if post is None:
        return
    bot = read_bot(context.authorize_result)
    if isinstance(bot, ValueError):
        raise bot
    if not await is_for_bot(client, payload, post, bot):
        return

    async def read_replies() -> list[dict]:
        return await get_replies(
            client, payload, channel_id=post.channel_id, user_id=post.user_id
        )

    async with open_reply(
        client,
        welt.env,
        thread_at(
            team_id=context.team_id, channel_id=post.channel_id, ts=post.thread_ts
        ),
        recipient_user_id=post.user_id,
        waiting_ts=post.ts,
    ) as reply:
        await answer_in_thread(
            welt,
            reply,
            client=client,
            bot=bot,
            user_id=post.user_id,
            read_replies=read_replies,
            last_is_posted=True,
        )


async def answer_queued_request(
    *,
    welt: Welt,
    client: AsyncWebClient,
    request: QueuedRequest,
    thread_ts: str,
    team_id: str | None,
    bot: Bot,
) -> None:
    """
    Answer a request that reached Welt from outside Slack.

    cobito has posted the opening of the answer; this streams the reply into
    its thread. The conversation is the thread as it stands, with the prompt
    after it as a message from nobody in particular, sent on nobody's behalf
    (`cobito.add_request`). What the thread keeps is the opening.

    Args:
        welt (Welt): What the reply is made with.
        client (AsyncWebClient): The Slack Web API client.
        request (QueuedRequest): The request.
        thread_ts (str): The thread the opening went into.
        team_id (str | None): The workspace's team ID.
        bot (Bot): Welt, as Slack knows it.

    Returns:
        None
    """

    async def read_replies() -> list[dict]:
        replies = await get_replies(
            client,
            {"thread_ts": thread_ts},
            channel_id=request.channel,
            user_id=bot.user_id,
        )
        return add_request(replies, request, bot_user_id=bot.user_id)

    async with open_reply(
        client,
        welt.env,
        thread_at(team_id=team_id, channel_id=request.channel, ts=thread_ts),
        # The stream shows live to its recipient only. A request is nobody's,
        # so that is Welt itself, and the reply appears once it is done.
        recipient_user_id=bot.user_id,
        waiting_ts=thread_ts,
    ) as reply:
        await answer_in_thread(
            welt,
            reply,
            client=client,
            bot=bot,
            # Nobody Slack verified asked, so the turn names no user.
            user_id=None,
            read_replies=read_replies,
            last_is_posted=is_prompt_shown(request),
        )


async def answer_in_thread(
    welt: Welt,
    reply: OpenReply,
    *,
    client: AsyncWebClient,
    bot: Bot,
    user_id: str | None,
    read_replies: Callable[[], Awaitable[list[dict]]],
    last_is_posted: bool,
) -> None:
    """
    Stream the agent's reply to a conversation into a Slack thread.

    Reads the conversation, cuts it to what the agent is sent, and streams the
    reply, resending a conversation the agent failed on before it replied.

    Args:
        welt (Welt): What the reply is made with.
        reply (OpenReply): The reply to make.
        client (AsyncWebClient): The Slack Web API client.
        bot (Bot): Welt, as Slack knows it.
        user_id (str | None): The verified Slack user the turn is on behalf
            of, as the agent's runtimeUserId; None for nobody.
        read_replies (Callable[[], Awaitable[list[dict]]]): Reads the
            conversation, as Slack replies in chronological order.
        last_is_posted (bool): Whether the thread shows what the last of
            those replies says.

    Returns:
        None
    """
    thread = reply.thread
    conversation = await gather_conversation(
        env=welt.env,
        client=client,
        file_cache=reply.file_cache,
        replies=await read_replies(),
        bot=bot,
    )

    # A failure before the agent sent anything is resent: once as it
    # was, then without the oldest turns (see `cobito.send_with_resend`).
    # One after it started is not, since the agent may already have run
    # tools.
    async def send(sent: list[dict], metadata: dict | None, arrival: Arrival) -> None:
        given = drop_trailing_bot_replies(sent, bot.user_id)
        # A resend gets a thread of its own too: the one the failed try
        # ran on may hold what it left there.
        agui_thread_id = build_thread_id(thread.session_id, turn_id=str(uuid4()))
        run = build_run(
            build_messages(
                given,
                bot_user_id=bot.user_id,
                file_blocks_by_id=conversation.file_blocks,
                display_names=conversation.names,
            ),
            thread_id=agui_thread_id,
            run_id=str(uuid4()),
            last_is_posted=last_is_posted,
        )
        # A failed Slack call stops the reading here, so the stream is
        # closed here too, and the agent's response with it.
        async with aclosing(
            stream_run(
                welt.agent,
                run,
                session_id=thread.session_id,
                user_id=build_runtime_user_id(team_id=thread.team_id, user_id=user_id),
            )
        ) as events:
            await show_and_ask(
                welt,
                reply,
                arrival.watch(events),
                client=client,
                agui_thread_id=agui_thread_id,
                span=find_span(given, thread_ts=thread.ts, metadata=metadata),
                metadata=metadata,
            )

    await send_with_resend(
        conversation.replies,
        send,
        bot_user_id=bot.user_id,
        event_type=HISTORY_EVENT_TYPE,
        resendable=may_resend,
        counts=counts_as_reply,
        log_suffix=log_suffix(thread),
    )


async def show_and_ask(
    welt: Welt,
    reply: OpenReply,
    events: AsyncIterator[RenderEvent],
    *,
    client: AsyncWebClient,
    agui_thread_id: str,
    span: ThreadSpan | None,
    metadata: dict | None = None,
) -> None:
    """
    Show the reply as it streams, then ask what its run stopped on, if it did.

    Args:
        welt (Welt): What the reply is made with.
        reply (OpenReply): The reply to make.
        events (AsyncIterator[RenderEvent]): What the agent replies.
        client (AsyncWebClient): The Slack Web API client.
        agui_thread_id (str): The AG-UI thread the run is on.
        span (ThreadSpan | None): The stretch of the thread the run was given.
        metadata (dict | None): What the reply's last message is to keep.

    Returns:
        None
    """
    shown = await show_reply(reply.streamer, events, metadata=metadata)
    if shown.interrupts:
        await ask_questions(
            client,
            reply.thread,
            shown,
            paused_run_bucket=welt.env.paused_run_bucket,
            agui_thread_id=agui_thread_id,
            span=span,
        )


async def respond_to_interrupt_action(
    *,
    welt: Welt,
    context: BaseContext,
    body: dict,
    payload: dict,
    client: AsyncWebClient,
) -> None:
    """
    Respond to a press of an interrupt button.

    Records the answer into the button message's metadata and replaces the
    pressed button row with a visible receipt. Once every interrupt of the stop is answered,
    the collected answers resume the agent on the same session and the
    continued reply streams into the thread as usual. Anyone who can see
    the thread may press — the trust boundary is channel membership; the
    presser is recorded in the metadata and shown next to the receipt.

    The presses in one message are handled one after another, each from the
    message as the one before left it, so a duplicate answer to one question
    (a double press, or a double Enter in the text field) is ignored. Presses
    handled by different processes at the same instant are not kept apart: a
    duplicate can resume the agent again, and one of two answers can be lost,
    which pressing again recovers.

    Args:
        welt (Welt): What the reply is made with.
        context (BaseContext): The Bolt context object.
        body (dict): The full block_actions payload (for the message).
        payload (dict): The pressed action from the block_actions payload.
        client (AsyncWebClient): The Slack Web API client.

    Returns:
        None
    """
    user_id = acting_user(actor_user_id=context.actor_user_id, user_id=context.user_id)
    press = read_press(body, payload, channel_id=context.channel_id, user_id=user_id)
    if isinstance(press, str):
        logger.warning(
            "Ignoring a button press %s (channel: %s, user: %s)",
            press,
            context.channel_id,
            user_id,
        )
        return
    bot = read_bot(context.authorize_result)
    if isinstance(bot, ValueError):
        raise bot
    # Marking the button message right away is the fastest visible
    # acknowledgment of the press.
    async with (
        one_press_at_a_time(press),
        open_reply(
            client,
            welt.env,
            thread_at(
                team_id=context.team_id, channel_id=press.channel_id, ts=press.thread_ts
            ),
            recipient_user_id=press.user_id,
            waiting_ts=press.message_ts,
        ) as reply,
    ):
        answered = await take_press(client, press, reply.thread)
        if answered is not None:
            await go_on_with_reply(
                welt, reply, client=client, bot=bot, press=press, answered=answered
            )


async def go_on_with_reply(
    welt: Welt,
    reply: OpenReply,
    *,
    client: AsyncWebClient,
    bot: Bot,
    press: Press,
    answered: Answered,
) -> None:
    """
    Go on with the reply whose questions have been answered.

    Expiry is optimistic: the resume is always attempted. The first event is
    waited for before a streaming reply opens: a resume that cannot happen at
    all (the agent's session is gone, or AGENT_ARN moved elsewhere) fails
    right there, and puts a notice under the buttons. A failure after the
    reply started streaming is told as any reply's.

    Args:
        welt (Welt): What the reply is made with.
        reply (OpenReply): The reply to go on in.
        client (AsyncWebClient): The Slack Web API client.
        bot (Bot): Welt, as Slack knows it.
        press (Press): The press that gave the last answer.
        answered (Answered): The questions, with their answers.

    Returns:
        None
    """
    state = answered.state
    async with aclosing(
        resume_run(welt, reply, client=client, bot=bot, press=press, state=state)
    ) as events:
        first = await attempt(
            lambda: anext(events, None),
            failure="No reply could be read from the resumed run (session: %s)",
            about=[reply.thread.session_id],
            level=logging.DEBUG,
        )
        start = read_resume_start(first)
        if isinstance(start, ReplyFailure):
            log_failure(start, reply.thread.session_id)
            await update_questions(
                client,
                press,
                reply.thread,
                append_context_notice(answered.blocks, start.text),
                state,
            )
            return
        await show_and_ask(
            welt,
            reply,
            with_first(start, events),
            client=client,
            agui_thread_id=state.agui_thread_id,
            span=state.agui_span,
        )


async def resume_run(
    welt: Welt,
    reply: OpenReply,
    *,
    client: AsyncWebClient,
    bot: Bot,
    press: Press,
    state: CollectionState,
) -> AsyncGenerator[RenderEvent]:
    """
    Gather what an interrupted run is resumed with, and resume it.

    A generator, so that what cannot be gathered, such as a paused run the
    bucket has let go, fails the resume where its failures are reported.

    Args:
        welt (Welt): What the reply is made with.
        reply (OpenReply): The reply to go on in.
        client (AsyncWebClient): The Slack Web API client.
        bot (Bot): Welt, as Slack knows it.
        press (Press): The press that gave the last answer.
        state (CollectionState): The collection state, fully answered.

    Yields:
        RenderEvent: The resumed reply's render events.
    """
    thread = reply.thread
    held = await gather_held_messages(state, welt.env.paused_run_bucket)
    messages = await read_interrupted_conversation(
        env=welt.env,
        client=client,
        file_cache=reply.file_cache,
        thread=thread,
        asked_ts=press.message_ts,
        user_id=press.user_id,
        bot=bot,
        span=state.agui_span,
    )
    run = build_resumed_run(
        messages,
        held=held,
        answers=build_agui_answers(state),
        thread_id=state.agui_thread_id,
        run_id=str(uuid4()),
    )
    async with aclosing(
        stream_run(
            welt.agent,
            run,
            session_id=thread.session_id,
            user_id=build_runtime_user_id(
                team_id=thread.team_id, user_id=press.user_id
            ),
        )
    ) as events:
        async for event in events:
            yield event


async def gather_held_messages(
    state: CollectionState, bucket: str | None
) -> tuple[AguiMessage, ...]:
    """
    Gather the messages held from the run that asked.

    Args:
        state (CollectionState): The collection state.
        bucket (str | None): PAUSED_RUN_BUCKET, when it is set.

    Returns:
        tuple[AguiMessage, ...]: The messages.

    Raises:
        ValueError: If they are out of reach, or not intact.
    """
    held = find_held_messages(state, bucket)
    if isinstance(held, ValueError):
        raise held
    if isinstance(held, RunInBucket):
        return await load_messages(held)
    return held


async def with_first(
    first: RenderEvent, rest: AsyncIterator[RenderEvent]
) -> AsyncIterator[RenderEvent]:
    """
    Put an event that was already read back in front of the others.

    Args:
        first (RenderEvent): The event.
        rest (AsyncIterator[RenderEvent]): The others.

    Yields:
        RenderEvent: All of them.
    """
    yield first
    async for event in rest:
        yield event
