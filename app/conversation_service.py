"""What a conversation is made of, read from its Slack thread."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from cobito import (
    DisplayNames,
    FileCache,
    ParentMentions,
    apply_history_cut,
    collect_user_ids,
    compact_to_payload_budget,
    fetch_files,
    get_replies,
    is_addressed_to_bot,
    select_files,
)
from slack_sdk.web.async_client import AsyncWebClient

from app.attempt import attempt
from app.bolt_logic import Bot, Post, Thread, is_to_be_answered
from app.converse_logic import (
    FILE_BLOCK_OVERHEAD_BYTES,
    ContentBlock,
    Message,
    ThreadSpan,
    build_file_block,
    build_messages,
    cut_to_run,
    end_before_answer,
)
from app.env_logic import Env

# What the bot has looked up about its threads, kept for the life of the
# process: the names of the people and apps they mention, and whether each
# thread's parent post mentions the bot.
display_names = DisplayNames()
_parent_mentions = ParentMentions()

# The message metadata event Welt records where a conversation was cut.
HISTORY_EVENT_TYPE = "welt_history"


async def is_for_bot(
    client: AsyncWebClient, payload: dict, post: Post, bot: Bot
) -> bool:
    """
    Tell whether a post is for the bot to answer.

    Args:
        client (AsyncWebClient): The Slack Web API client.
        payload (dict): The Slack post payload.
        post (Post): The post, as read from it.
        bot (Bot): Welt.

    Returns:
        bool: True if the post is for the bot. One nothing can be told of is
            not (`is_to_be_answered`).
    """
    told = await attempt(
        lambda: is_addressed_to_bot(
            client,
            payload,
            channel_id=post.channel_id,
            bot_user_id=bot.user_id,
            parent_mentions=_parent_mentions,
        ),
        failure=(
            "Could not tell whether a post is meant for the bot, so it is "
            "left unanswered (channel: %s, thread: %s)"
        ),
        about=[post.channel_id, post.thread_ts],
        level=logging.ERROR,
    )
    return is_to_be_answered(told)


@dataclass(frozen=True)
class Conversation:
    """A conversation, cut to what the agent is sent, and what goes with it."""

    # In chronological order.
    replies: list[dict]
    # By Slack file ID.
    file_blocks: dict[str, ContentBlock]
    # By Slack ID.
    names: dict[str, str]


async def gather_conversation(
    *,
    env: Env,
    client: AsyncWebClient,
    file_cache: FileCache | None,
    replies: list[dict],
    bot: Bot,
) -> Conversation:
    """
    Cut the thread to what the agent is sent, and fetch what goes with it.

    Args:
        env (Env): The validated configuration.
        client (AsyncWebClient): The Slack Web API client.
        file_cache (FileCache | None): The copies of files to look in before
            downloading them.
        replies (list[dict]): The thread's replies, in chronological order.
        bot (Bot): Welt.

    Returns:
        Conversation: The conversation.
    """
    replies = apply_history_cut(
        replies, bot_user_id=bot.user_id, event_type=HISTORY_EVENT_TYPE
    )
    selections = select_files(
        replies,
        bot_user_id=bot.user_id,
        bot_scopes=bot.scopes,
        allowed_modalities=env.file_input_modalities,
    )
    # Names are read before the thread is trimmed, so what the budget
    # counts is the text the payload will carry.
    names = await display_names.fetch(
        client, collect_user_ids(replies, bot_user_id=bot.user_id)
    )
    replies, selections = compact_to_payload_budget(
        replies,
        selections,
        bot_user_id=bot.user_id,
        display_names=names,
        file_overhead_bytes=FILE_BLOCK_OVERHEAD_BYTES,
    )
    file_blocks = await fetch_files(
        selections, bot_token=bot.token, build=build_file_block, cache=file_cache
    )
    return Conversation(replies, file_blocks, names)


async def read_interrupted_conversation(
    *,
    env: Env,
    client: AsyncWebClient,
    file_cache: FileCache | None,
    thread: Thread,
    asked_ts: str,
    user_id: str,
    bot: Bot,
    span: ThreadSpan | None,
) -> list[Message]:
    """
    Read the conversation that the run which asked the questions was given.

    A resumed AG-UI run carries the conversation too. What the thread has
    gained since that run started is no part of it: what people wrote is
    for turns of its own, and what the run said is among the messages held
    from it.

    Args:
        env (Env): The validated configuration.
        client (AsyncWebClient): The Slack Web API client.
        file_cache (FileCache | None): The copies of files to look in before
            downloading them.
        thread (Thread): The thread.
        asked_ts (str): The timestamp of the message with the questions.
        user_id (str): The presser's Slack user ID.
        bot (Bot): Welt.
        span (ThreadSpan | None): The stretch of the thread that run was
            given, if the questions say.

    Returns:
        list[Message]: The conversation.
    """
    replies = await get_replies(
        client,
        {"thread_ts": thread.ts},
        channel_id=thread.channel_id,
        user_id=user_id,
    )
    conversation = await gather_conversation(
        env=env,
        client=client,
        file_cache=file_cache,
        replies=cut_to_run(replies, span, asked_ts=asked_ts),
        bot=bot,
    )
    return build_messages(
        end_before_answer(conversation.replies, span, bot_user_id=bot.user_id),
        bot_user_id=bot.user_id,
        file_blocks_by_id=conversation.file_blocks,
        display_names=conversation.names,
    )
