"""The render model of the agent's reply, and reading its SSE lines.

The agent's AG-UI events arrive as SSE (`data: {json}\\n\\n`), which
`agui_logic` reads into the small render model here — a text delta, a
tool-use indicator, a generated file, a question, or a stream error.
"""

from __future__ import annotations

import base64
import binascii
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from cobito import FileOutput, TextDelta, Thinking, ToolResult, ToolUse


@dataclass(frozen=True)
class Interrupt:
    """A question the agent stopped on, to render as buttons in the thread."""

    id: str
    name: str
    reason: object
    # The field a typed answer goes into, for an AG-UI question that takes an
    # object; None sends it as it was typed.
    answer_field: str | None = field(default=None, repr=False)
    # The `responseSchema` of an AG-UI question asked as a form, one input
    # per field under Send and Cancel; None for a question asked with
    # buttons or a text field.
    form_schema: dict | None = field(default=None, repr=False)


@dataclass(frozen=True)
class Cancelled:
    """The answer to a question that was cancelled instead of answered."""


CANCELLED = Cancelled()


@dataclass(frozen=True)
class HeldMessages:
    """What an AG-UI run that stopped on a question added to the conversation.

    The run that answers the question is sent them back, after the stretch
    of the thread that this one was given (`ThreadSpan`), so they are kept
    with the question. That stretch holds none of them: the text said before
    the question is in the thread too, but after it.
    """

    messages: tuple[dict, ...]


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


def parse_sse_data_line(line: str) -> dict | None:
    """
    Parse one SSE line into its JSON object.

    AgentCore Runtime emits each yielded event as a `data: {json}` line. Returns
    the decoded object for a `data:` line carrying a JSON object, or None for
    anything else (comments, blank lines, non-object or malformed JSON).

    Args:
        line (str): A single line from the SSE response stream.

    Returns:
        dict | None: The decoded event object, or None if not applicable.
    """
    line = line.strip()
    if not line.startswith("data:"):
        return None
    payload = line[len("data:") :].strip()
    if not payload:
        return None
    try:
        decoded = json.loads(payload)
    except json.JSONDecodeError:
        return None
    return decoded if isinstance(decoded, dict) else None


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
    name = file.get("name")
    data = file.get("bytes")
    if not isinstance(name, str) or not name or not isinstance(data, str):
        return None
    try:
        decoded = base64.b64decode(data, validate=True)
    except binascii.Error:
        return None
    return FileOutput(name=name, data=decoded)
