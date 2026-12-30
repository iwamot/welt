"""A reply in a Slack thread, from its start to its end."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from cobito import (
    FileCache,
    ReplyRenderer,
    RotatingChatStream,
    streamed_reply,
    waiting_reaction,
)
from slack_sdk.web.async_client import AsyncWebClient

from app.bolt_logic import Thread
from app.env_logic import Env
from app.reply_logic import (
    ReplyFailure,
    ShownReply,
    build_reply_error,
    read_reply_failure,
    with_left,
)
from app.s3_service import open_file_cache
from app.stream_logic import (
    HeldMessages,
    Interrupt,
    RenderEvent,
    StreamError,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OpenReply:
    """What a reply is made with while it is open."""

    thread: Thread
    streamer: RotatingChatStream
    # The copies of files to look in before downloading them.
    file_cache: FileCache | None


def log_failure(failure: ReplyFailure, session_id: str) -> None:
    """
    Log what a reply failed with.

    Args:
        failure (ReplyFailure): The failure.
        session_id (str): The runtimeSessionId, which AgentCore Observability
            keys its traces by.
    """
    logger.log(
        failure.level,
        "%s (session: %s)",
        failure.reason,
        session_id,
        exc_info=failure.error,
    )


@asynccontextmanager
async def failure_logged(session_id: str) -> AsyncGenerator[None]:
    """
    Have a failure of the body end in the log.

    Args:
        session_id (str): The runtimeSessionId of the conversation.
    """
    try:
        yield
    except Exception as error:
        failure = read_reply_failure(error)
        logger.log(
            failure.level, "%s (session: %s)", failure.reason, session_id, exc_info=True
        )


@asynccontextmanager
async def open_reply(
    client: AsyncWebClient,
    env: Env,
    thread: Thread,
    *,
    recipient_user_id: str,
    waiting_ts: str,
) -> AsyncGenerator[OpenReply]:
    """
    Have a reply open in a thread while the body makes it.

    A post is marked as being worked on meanwhile. A failure of the body, and
    the app stopping, are told in the thread, and a failure goes no further
    than the log.

    Args:
        client (AsyncWebClient): The Slack Web API client.
        env (Env): The validated configuration.
        thread (Thread): The thread of the reply.
        recipient_user_id (str): Who the reply streams live for.
        waiting_ts (str): The post to mark.

    Yields:
        OpenReply: What to make the reply with.
    """
    async with (
        failure_logged(thread.session_id),
        open_file_cache(env.file_bucket, thread.team_id) as file_cache,
        streamed_reply(
            client,
            channel=thread.channel_id,
            thread_ts=thread.ts,
            recipient_team_id=thread.team_id,
            recipient_user_id=recipient_user_id,
            buffer_size=env.slack_stream_buffer_size,
            note_for=lambda error: read_reply_failure(error).text,
        ) as streamer,
        waiting_reaction(client, channel_id=thread.channel_id, message_ts=waiting_ts),
    ):
        yield OpenReply(thread, streamer, file_cache)


async def show_reply(
    streamer: RotatingChatStream,
    events: AsyncIterator[RenderEvent],
    *,
    metadata: dict | None,
) -> ShownReply:
    """
    Show a reply in its thread as it streams.

    Text deltas, tool use, tool results, and generated files go to
    `cobito.ReplyRenderer`: text is appended as Markdown, and each tool shows
    as a task, marked complete (or error) when its tool result arrives — or
    when the next text or tool does, for agents that do not send tool
    results. The model thinking shows as a task until its next text or tool. A
    generated file is uploaded to the thread, where it appears as its own
    message alongside the streamed reply. A run that rendered nothing (one that
    stopped on interrupts alone) leaves no streamed message at all.

    Args:
        streamer (RotatingChatStream): The reply's messages.
        events (AsyncIterator[RenderEvent]): The reply.
        metadata (dict | None): What the reply's last message is to keep.

    Returns:
        ShownReply: What the reply stopped on, if it did. Asking is the
            caller's move, after the reply is finalized.

    Raises:
        AgentReplyError: If the agent's stream reported an error.
    """
    renderer = ReplyRenderer(streamer)
    shown = ShownReply()
    async for event in events:
        match event:
            case StreamError():
                raise build_reply_error(event)
            case Interrupt() | HeldMessages():
                shown = with_left(shown, event)
            case _:
                await renderer.handle(event)
    await renderer.finish(metadata=metadata)
    return shown
