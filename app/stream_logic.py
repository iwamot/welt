"""The render model of the agent's reply, and reading its SSE lines.

The agent's AG-UI events arrive as SSE (`data: {json}\\n\\n`), which
`agui_logic` reads into the small render model here — a text delta, a
tool-use indicator, a generated file, a question, or a stream error.
"""

from __future__ import annotations

import base64
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import NotRequired, TypedDict, TypeGuard

from cobito import FileOutput, TextDelta, Thinking, ToolResult, ToolUse

from app.form_logic import QuestionForm
from app.json_logic import fields_in, read_json, text_in


@dataclass(frozen=True)
class Interrupt:
    """A question the agent stopped on, to render as buttons in the thread."""

    id: str
    name: str
    reason: object
    # The field a typed answer goes into, for an AG-UI question that takes an
    # object; None sends it as it was typed.
    answer_field: str | None = field(default=None, repr=False)
    # The form of an AG-UI question asked with one, one input per field under
    # Send and Cancel; None for a question asked with buttons or a text field.
    form: QuestionForm | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Cancelled:
    """The answer to a question that was cancelled instead of answered."""


CANCELLED = Cancelled()


class ToolCallFunction(TypedDict):
    """What a tool call runs."""

    name: str
    # The JSON text the model wrote.
    arguments: str


class ToolCall(TypedDict):
    """A tool call of an AG-UI message."""

    id: str
    function: ToolCallFunction


class AguiMessage(TypedDict):
    """
    A message of an AG-UI conversation, as far as Welt reads it.

    What else it holds is the agent's, and goes back to the agent as it came.
    """

    id: str
    role: str
    # An assistant message's calls, and a tool message's call.
    toolCalls: NotRequired[list[ToolCall] | None]
    toolCallId: NotRequired[str]


def is_message(value: object) -> TypeGuard[AguiMessage]:
    """
    Tell whether a value is a message Welt can read.

    Args:
        value (object): What should be one, from the agent or from metadata.

    Returns:
        TypeGuard[AguiMessage]: True when what Welt reads of it is well-formed.
    """
    if not isinstance(value, dict):
        return False
    calls = value.get("toolCalls")
    return (
        text_in(value, "id") is not None
        and text_in(value, "role") is not None
        and ("toolCallId" not in value or text_in(value, "toolCallId") is not None)
        and (
            calls is None
            or (isinstance(calls, list) and all(_is_tool_call(call) for call in calls))
        )
    )


def _is_tool_call(value: object) -> bool:
    """Tell whether a value is a tool call Welt can read."""
    function = fields_in(value, "function")
    return (
        text_in(value, "id") is not None
        and text_in(function, "name") is not None
        and text_in(function, "arguments") is not None
    )


@dataclass(frozen=True)
class HeldMessages:
    """What an AG-UI run that stopped on a question added to the conversation.

    The run that answers the question is sent them back, after the stretch
    of the thread that this one was given (`ThreadSpan`), so they are kept
    with the question. That stretch holds none of them: the text said before
    the question is in the thread too, but after it.
    """

    messages: tuple[AguiMessage, ...]


@dataclass(frozen=True)
class StreamError:
    """An error the AgentCore Runtime SDK reported mid-stream."""

    message: str


class FinalStreamError(StreamError):
    """An error that sending the conversation again cannot help."""


class RunStopped(FinalStreamError):
    """The agent's own side stopped the run, which is no failure of it."""


RenderEvent = (
    TextDelta
    | ToolUse
    | Thinking
    | ToolResult
    | FileOutput
    | Interrupt
    | HeldMessages
    | StreamError
)


def split_lines(chunks: Iterable[bytes]) -> Iterator[bytes]:
    """
    Split a byte stream, read in chunks of any size, into its lines.

    A chunk ends wherever the read did, mid-line or mid-character, so a line
    is yielded only once its newline arrives, and the text after the last
    newline when the stream ends.

    Args:
        chunks (Iterable[bytes]): The stream, in the chunks it was read in.

    Yields:
        bytes: Each line, without its newline.
    """
    pending = b""
    for chunk in chunks:
        *lines, pending = (pending + chunk).split(b"\n")
        yield from lines
    if pending:
        yield pending


class UnreadableLineError(ValueError):
    """A line of the agent's stream that says something, but holds no event."""


def read_sse_line(line: bytes) -> dict | UnreadableLineError | None:
    """
    Read one SSE line as the event it carries.

    AgentCore Runtime emits each yielded event as a `data: {json}` line.

    Args:
        line (bytes): A single line of the SSE response stream.

    Returns:
        dict | UnreadableLineError | None: The event; for a line that says
            something else, that, as an error returned rather than raised,
            since the agent usually yielded what the Runtime SDK could not
            keep as JSON, which it degrades to a quoted string; None for a
            blank line.
    """
    text = line.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    event = read_json(text.removeprefix("data:")) if text.startswith("data:") else None
    return event if isinstance(event, dict) else UnreadableLineError(text)


def parse_file_output(file: dict) -> FileOutput | None:
    """
    Decode a `welt.file` event's base64 bytes into an upload-ready event.

    Args:
        file (dict): The `value` of a `welt.file` CUSTOM event.

    Returns:
        FileOutput | None: The named file content, or None when the name or
            the base64 payload is missing or malformed. An empty file is
            left to `cobito.ReplyRenderer`, which skips it with a warning.
    """
    name, data = text_in(file, "name"), text_in(file, "bytes")
    if not name or data is None:
        return None
    try:
        decoded = base64.b64decode(data, validate=True)
    except ValueError:
        return None
    return FileOutput(name=name, data=decoded)
