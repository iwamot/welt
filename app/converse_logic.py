"""Pure logic for reading a Slack thread as a conversation.

Welt reads the thread into Bedrock Converse-shaped messages (JSON-safe),
which `agui_logic` turns into the AG-UI request. Image / document / video
blocks carry base64 in the `bytes` slot, as AG-UI's data sources do.
"""

from __future__ import annotations

import math
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Literal, TypedDict, TypeGuard

from cobito import FileToFetch, build_reply_text, is_bot_reply

from app.json_logic import entries_in, fields_in, text_in


class TextBlock(TypedDict):
    """A Converse text content block."""

    text: str


class FileSource(TypedDict):
    """A Converse bytes source, base64-encoded for the JSON wire."""

    bytes: str


class ImageContent(TypedDict):
    """The inner value of a Converse image content block."""

    format: str
    source: FileSource


class ImageBlock(TypedDict):
    """A Converse image content block."""

    image: ImageContent


class DocumentContent(TypedDict):
    """The inner value of a Converse document content block."""

    format: str
    name: str
    source: FileSource


class DocumentBlock(TypedDict):
    """A Converse document content block."""

    document: DocumentContent


class VideoContent(TypedDict):
    """The inner value of a Converse video content block."""

    format: str
    source: FileSource


class VideoBlock(TypedDict):
    """A Converse video content block."""

    video: VideoContent


ContentBlock = TextBlock | ImageBlock | DocumentBlock | VideoBlock

# What the JSON around one file's content block adds to the payload, at most,
# for `cobito.compact_to_payload_budget`. The largest is a document in an
# AG-UI message, at about 380 bytes once its name runs to the 200 characters
# Converse allows; a Converse document block is 268 and an image block 53.
FILE_BLOCK_OVERHEAD_BYTES = 400


class Message(TypedDict):
    """A Bedrock Converse message."""

    role: Literal["user", "assistant"]
    content: list[ContentBlock]


@dataclass(frozen=True)
class ThreadSpan:
    """The stretch of a thread that a run was given.

    A run that stops on a question is given the conversation again with the
    answer, and people and Welt may have written in the thread since it
    started.
    """

    newest_ts: str
    # Where the conversation was shortened to; None when it was not, and
    # starts wherever the thread is read from.
    oldest_ts: str | None = None


# The longest document name Converse accepts.
DOCUMENT_NAME_MAX_LENGTH = 200


def build_messages(
    replies: list[dict],
    *,
    bot_user_id: str | None,
    file_blocks_by_id: dict[str, ContentBlock] | None = None,
    display_names: Mapping[str, str] | None = None,
) -> list[Message]:
    """
    Convert Slack replies (chronological order) into Converse-shaped messages.

    A reply is read from its blocks where it has any and from its text
    where it has none, whoever sent it. Blocks are the message as the
    thread shows it — what Welt streamed as Markdown, what another app
    assembled, what a person composed — while the `text` beside them is a
    summary Slack writes, which flattens headings into the paragraph
    below, drops tables outright, and appends a notice of its own where the
    message holds a widget. A message with no blocks is one posted as text,
    and then its text is all there is.

    What opens the answer to a request from outside Slack is Welt's post but
    not its words (`cobito.is_bot_reply`), so it becomes a `user` message with
    no name in front; the rest of Welt's become `assistant` messages. A post of
    Welt's that says nothing, or only whitespace, is skipped so no blank
    content block is sent. Everyone else becomes a `user` message prefixed with
    their name so the model can attribute turns — always, even where the
    message says nothing (e.g. a mention-only call): the prefix keeps the text
    block non-blank for Converse, and the model sees who pinged it without
    saying anything. That text block is also what lets a reply carry a document
    at all: Converse refuses a message holding a document and no text ("A text
    block must be included when using documents"). File blocks go on the user
    message of the reply that carried the file, documents ahead of the text and
    images and videos behind it — an order Welt keeps for readability, since
    Converse accepts any. Documents sharing a name are renamed apart, because
    Converse rejects a request whose messages carry two documents under one
    name — a thread where the same file name is uploaded twice would otherwise
    fail.

    Args:
        replies (list[dict]): Slack replies in chronological order.
        bot_user_id (str | None): The bot's own user ID.
        file_blocks_by_id (dict[str, ContentBlock] | None): Fetched file
            blocks keyed by Slack file ID.
        display_names (Mapping[str, str] | None): Names by Slack ID, for
            the people and apps the thread mentions.

    Returns:
        list[Message]: The conversation as Converse-shaped messages.
    """
    messages: list[Message] = []
    for reply in replies:
        message = _reply_to_message(
            reply,
            bot_user_id=bot_user_id,
            file_blocks_by_id=file_blocks_by_id or {},
            display_names=display_names or {},
        )
        if message is not None:
            messages.append(message)
    return _with_unique_document_names(messages)


def _with_unique_document_names(messages: list[Message]) -> list[Message]:
    """
    Rename repeated document names apart, across the whole conversation.

    Args:
        messages (list[Message]): The conversation as Converse-shaped messages.

    Returns:
        list[Message]: The messages, each document under a name of its own;
            blocks that keep their name are returned as they came.
    """
    taken: set[str] = set()
    renamed: list[Message] = []
    for message in messages:
        content: list[ContentBlock] = []
        for block in message["content"]:
            named = _uniquely_named(block, taken)
            if is_document_block(named):
                taken.add(named["document"]["name"])
            content.append(named)
        renamed.append({"role": message["role"], "content": content})
    return renamed


def _uniquely_named(block: ContentBlock, taken: Collection[str]) -> ContentBlock:
    """
    Rename a document block if its name is already taken.

    Args:
        block (ContentBlock): The content block to name.
        taken (Collection[str]): The document names used so far.

    Returns:
        ContentBlock: The block, renamed only if its name was taken; blocks
            other than documents pass through (only documents carry a name).
    """
    if not is_document_block(block):
        return block
    document = block["document"]
    name = _unique_document_name(document["name"], taken)
    if name == document["name"]:
        return block
    return {
        "document": {
            "format": document["format"],
            "name": name,
            "source": document["source"],
        }
    }


def is_document_block(block: ContentBlock) -> TypeGuard[DocumentBlock]:
    """
    Tell whether a content block is a document block.

    Args:
        block (ContentBlock): The content block to check.

    Returns:
        TypeGuard[DocumentBlock]: Whether the block carries a document.
    """
    return "document" in block


def _unique_document_name(name: str, taken: Collection[str]) -> str:
    """
    Find a document name that is free, counting up from the given one.

    Args:
        name (str): The document's own name.
        taken (Collection[str]): The document names used so far.

    Returns:
        str: The name itself when free, else it with the first free ` (n)`
            suffix — the stem trimmed if the suffix would overrun the length
            Converse accepts.
    """
    if name not in taken:
        return name
    counter = 2
    while True:
        suffix = f" ({counter})"
        stem = name[: DOCUMENT_NAME_MAX_LENGTH - len(suffix)].strip()
        candidate = f"{stem}{suffix}"
        if candidate not in taken:
            return candidate
        counter += 1


def drop_trailing_bot_replies(
    replies: list[dict], bot_user_id: str | None
) -> list[dict]:
    """
    Drop the bot's posts a conversation would end on.

    Such a post (e.g. a stale loading message) is not what is being
    answered, and models that take no assistant prefill, Claude Sonnet 4.6
    among them, refuse a conversation that ends on an assistant message.

    Args:
        replies (list[dict]): Slack replies in chronological order.
        bot_user_id (str | None): The bot's own user ID.

    Returns:
        list[dict]: The replies up to the last the bot did not post.
    """
    result = list(replies)
    if bot_user_id is None:
        return result
    while result and result[-1].get("user") == bot_user_id:
        result.pop()
    return result


def read_span(value: object) -> ThreadSpan | None:
    """
    Read a stretch back from a message's metadata.

    Args:
        value (object): What the metadata holds of it.

    Returns:
        ThreadSpan | None: The stretch, or None when it is not intact.
    """
    newest, oldest = text_in(value, "newest_ts"), text_in(value, "oldest_ts")
    if not isinstance(value, dict) or _seconds(newest) is None:
        return None
    if value.get("oldest_ts") is not None and _seconds(oldest) is None:
        return None
    return None if newest is None else ThreadSpan(newest_ts=newest, oldest_ts=oldest)


def find_span(
    replies: list[dict], *, thread_ts: str, metadata: dict | None
) -> ThreadSpan | None:
    """
    Find the stretch of the thread that a run is given.

    Args:
        replies (list[dict]): The replies the run is given, in chronological
            order. A queued request has the timestamp of the newest post
            before it.
        thread_ts (str): The thread's timestamp, which is that of a post that
            starts a thread: it carries none of its own.
        metadata (dict | None): Where the conversation was shortened to, when
            older replies were left out for the agent to take it
            (`cobito.send_with_resend`).

    Returns:
        ThreadSpan | None: The stretch, or None for no replies.
    """
    if not replies:
        return None
    return ThreadSpan(
        newest_ts=text_in(replies[-1], "ts") or thread_ts,
        oldest_ts=text_in(fields_in(metadata, "event_payload"), "oldest_ts"),
    )


def cut_to_run(
    replies: list[dict], span: ThreadSpan | None, *, asked_ts: str
) -> list[dict]:
    """
    Keep the part of a thread that a run was given.

    Args:
        replies (list[dict]): The thread's replies.
        span (ThreadSpan | None): The stretch the run was given. None for
            questions an earlier version of Welt asked, which get the thread
            up to them.
        asked_ts (str): The timestamp of the message that asks the questions.

    Returns:
        list[dict]: The replies within the stretch, both ends included. One
            whose timestamp cannot be read is in no stretch.
    """
    asked = _seconds(asked_ts)
    if span is None:
        return [
            reply
            for reply in replies
            if (at := _seconds(reply.get("ts"))) is not None
            and (asked is None or at < asked)
        ]
    oldest, newest = _seconds(span.oldest_ts), _seconds(span.newest_ts)
    return [
        reply
        for reply in replies
        if (at := _seconds(reply.get("ts"))) is not None
        and (oldest is None or oldest <= at)
        and (newest is None or at <= newest)
    ]


def _seconds(ts: object) -> float | None:
    """Read a Slack timestamp as a time, None for what is none."""
    if not isinstance(ts, str):
        return None
    try:
        seconds = float(ts)
    except ValueError:
        return None
    return seconds if math.isfinite(seconds) else None


def end_before_answer(
    replies: list[dict], span: ThreadSpan | None, *, bot_user_id: str
) -> list[dict]:
    """
    End the conversation of a run that asked questions where the run's did.

    Args:
        replies (list[dict]): The conversation, in chronological order.
        span (ThreadSpan | None): The stretch the run was given, which ends on
            what it answered. Without one, what Welt posted before it asked is
            still at the end.
        bot_user_id (str): Welt's own user ID.

    Returns:
        list[dict]: The replies to send.
    """
    if span is not None:
        return replies
    return drop_trailing_bot_replies(replies, bot_user_id)


def _reply_to_message(
    reply: dict,
    *,
    bot_user_id: str | None,
    file_blocks_by_id: dict[str, ContentBlock],
    display_names: Mapping[str, str],
) -> Message | None:
    text = build_reply_text(reply, bot_user_id=bot_user_id, display_names=display_names)
    if not text.strip():
        return None
    if is_bot_reply(reply, bot_user_id):
        return {"role": "assistant", "content": [{"text": text}]}
    document_blocks, media_blocks = _file_blocks_of(reply, file_blocks_by_id)
    text_block: TextBlock = {"text": text}
    return {
        "role": "user",
        "content": [*document_blocks, text_block, *media_blocks],
    }


def _file_blocks_of(
    reply: dict, file_blocks_by_id: dict[str, ContentBlock]
) -> tuple[list[ContentBlock], list[ContentBlock]]:
    document_blocks: list[ContentBlock] = []
    media_blocks: list[ContentBlock] = []
    for file in entries_in(reply, "files"):
        file_id = text_in(file, "id")
        block = None if file_id is None else file_blocks_by_id.get(file_id)
        if block is None:
            continue
        if "document" in block:
            document_blocks.append(block)
        else:
            media_blocks.append(block)
    return document_blocks, media_blocks


def build_file_block(selection: FileToFetch, data_base64: str) -> ContentBlock:
    """
    Shape a downloaded file into the wire block its modality calls for.

    Args:
        selection (FileToFetch): The file, as selected for download.
        data_base64 (str): The downloaded content, base64-encoded.

    Returns:
        ContentBlock: The image, video, or document block for the JSON wire.
    """
    if selection.modality == "image":
        return build_image_block(image_format=selection.format, data_base64=data_base64)
    if selection.modality == "video":
        return build_video_block(video_format=selection.format, data_base64=data_base64)
    return build_document_block(
        document_format=selection.format,
        name=selection.name,
        data_base64=data_base64,
    )


def build_image_block(*, image_format: str, data_base64: str) -> ImageBlock:
    """
    Build a Converse image content block for the JSON wire.

    Args:
        image_format (str): The Converse image format (png / jpeg / gif / webp).
        data_base64 (str): The image bytes, base64-encoded.

    Returns:
        ImageBlock: The image content block.
    """
    return {"image": {"format": image_format, "source": {"bytes": data_base64}}}


def build_video_block(*, video_format: str, data_base64: str) -> VideoBlock:
    """
    Build a Converse video content block for the JSON wire.

    Args:
        video_format (str): The Converse video format (e.g. mp4).
        data_base64 (str): The video bytes, base64-encoded.

    Returns:
        VideoBlock: The video content block.
    """
    return {"video": {"format": video_format, "source": {"bytes": data_base64}}}


def build_document_block(
    *, document_format: str, name: str | None, data_base64: str
) -> DocumentBlock:
    """
    Build a Converse document content block for the JSON wire.

    Args:
        document_format (str): The Converse document format (e.g. pdf).
        name (str | None): The file name; sanitized to what Converse allows.
        data_base64 (str): The document bytes, base64-encoded.

    Returns:
        DocumentBlock: The document content block.
    """
    return {
        "document": {
            "format": document_format,
            "name": sanitize_document_name(name),
            "source": {"bytes": data_base64},
        }
    }


def sanitize_document_name(name: str | None) -> str:
    """
    Sanitize a file name to what the Converse document block accepts.

    Converse allows only alphanumeric characters, single whitespace, hyphens,
    parentheses, and square brackets in a document name, up to 200 characters.

    Args:
        name (str | None): The original file name.

    Returns:
        str: A non-empty sanitized name.
    """
    sanitized = re.sub(r"[^0-9A-Za-z\-()\[\] ]", "-", name or "")
    sanitized = re.sub(r"\s+", " ", sanitized).strip()
    sanitized = sanitized[:DOCUMENT_NAME_MAX_LENGTH].strip()
    return sanitized or "document"
