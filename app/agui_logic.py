"""Pure logic for talking to an agent over AG-UI.

AG-UI (https://docs.ag-ui.com) is the protocol agent frameworks already
serve, so an agent that speaks it needs no Welt adapter. The conversation
Welt builds becomes a `RunAgentInput`, and the events of the run become the
render events the Slack side shows.

What AG-UI leaves to the application is settled here: which thread a turn
runs on (`build_thread_id`), how a question's `responseSchema` becomes
buttons or a text field, and the `CUSTOM` event a generated file travels in.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import TypeGuard

from cobito import (
    CONVERSE_FORMATS,
    TextDelta,
    Thinking,
    ToolResult,
    ToolUse,
)

from app.converse_logic import (
    ContentBlock,
    FileSource,
    ImageBlock,
    Message,
    TextBlock,
    VideoBlock,
    is_document_block,
)
from app.interrupt_logic import MAX_OPTIONS, fits_button, parse_form_schema
from app.stream_logic import (
    Cancelled,
    FinalStreamError,
    HeldMessages,
    Interrupt,
    RenderEvent,
    RunStopped,
    StreamError,
    parse_file_output,
)

# The `CUSTOM` event name a generated file is sent under. AG-UI defines no
# event for one, and leaves what a CUSTOM event means to the application.
FILE_EVENT_NAME = "welt.file"

# How long an argument may show under an approval, shorter where there are
# many, and how long the question may get with them: what three questions in
# one message each have room for.
_ARGUMENT_LIMITS = (1000, 300, 100, 30)
_QUESTION_MAX = 3900

# The roles that are part of the conversation the agent reads. What else a
# snapshot shows, such as reasoning, is for a screen.
_HELD_ROLES = ("user", "assistant", "tool")


def build_thread_id(session_id: str, *, turn_id: str) -> str:
    """
    Choose the AG-UI thread a turn runs on.

    Welt sends the whole conversation every turn, so a turn needs no thread
    that remembers the ones before it, and gets one of its own. On a shared
    one, a question nobody has answered would refuse every later message: an
    AG-UI thread with an open interrupt takes nothing but its answer. A
    question keeps the thread it was asked on in its message's metadata, so
    it can be answered however much later.

    Args:
        session_id (str): The runtimeSessionId (Slack thread key).
        turn_id (str): An ID unique to this turn.

    Returns:
        str: The `threadId`.
    """
    return f"{session_id}-{turn_id}"


def build_run_input(
    messages: Sequence[Message],
    *,
    thread_id: str,
    run_id: str,
    message_id_prefix: str,
    held: Sequence[dict] = (),
    answers: Mapping[str, object] | None = None,
) -> dict:
    """
    Build the `RunAgentInput` of one run.

    Args:
        messages (Sequence[Message]): The conversation, Converse-shaped.
        thread_id (str): The AG-UI thread (`build_thread_id`).
        run_id (str): An ID unique to this run.
        message_id_prefix (str): What the messages' IDs start with. AG-UI
            requires one per message; Converse messages carry none.
        held (Sequence[dict]): The messages held from the run being resumed
            (`HeldMessages`), which go after the conversation.
        answers (Mapping[str, object] | None): The answers to the open
            questions by interrupt ID, for a run that resumes; `CANCELLED`
            for a question that was cancelled instead.

    Returns:
        dict: The request body.
    """
    body: dict = {
        "threadId": thread_id,
        "runId": run_id,
        "protocolVersion": "1.0",
        "state": {},
        "messages": [
            _build_message(message, f"{message_id_prefix}-{index}")
            for index, message in enumerate(messages)
        ]
        + list(held),
        "tools": [],
        "context": [],
        "forwardedProps": {},
    }
    if answers is not None:
        body["resume"] = [
            {"interruptId": interrupt_id, "status": "cancelled"}
            if isinstance(answer, Cancelled)
            else {"interruptId": interrupt_id, "status": "resolved"}
            # AG-UI has no null payload: an answer that is null is none.
            | ({} if answer is None else {"payload": answer})
            for interrupt_id, answer in answers.items()
        ]
    return body


def _build_message(message: Message, message_id: str) -> dict:
    content = message["content"]
    texts = [block["text"] for block in content if _is_text_block(block)]
    return {
        "id": message_id,
        "role": message["role"],
        # An assistant message takes nothing but a string.
        "content": (
            "\n\n".join(texts)
            if len(texts) == len(content)
            else [_build_part(block) for block in content]
        ),
    }


def _is_text_block(block: ContentBlock) -> TypeGuard[TextBlock]:
    return "text" in block


def _is_image_block(block: ContentBlock) -> TypeGuard[ImageBlock]:
    return "image" in block


def _is_video_block(block: ContentBlock) -> TypeGuard[VideoBlock]:
    return "video" in block


def _build_part(block: ContentBlock) -> dict:
    if is_document_block(block):
        document = block["document"]
        part = _build_media_part("document", document["format"], document["source"])
        return {**part, "metadata": {"filename": document["name"]}}
    if _is_image_block(block):
        image = block["image"]
        return _build_media_part("image", image["format"], image["source"])
    if _is_video_block(block):
        video = block["video"]
        return _build_media_part("video", video["format"], video["source"])
    return {"type": "text", **block}


def _build_media_part(kind: str, file_format: str, source: FileSource) -> dict:
    _, mime_types = CONVERSE_FORMATS[file_format]
    return {
        "type": kind,
        "source": {"type": "data", "value": source["bytes"], "mimeType": mime_types[0]},
    }


@dataclass(frozen=True)
class RunState:
    """What has been read of one run, with what only its snapshots show.

    AG-UI keeps the conversation with the client: a run shows it in
    MESSAGES_SNAPSHOT events, and the next run is sent it back. Welt reads
    the conversation from the thread instead, which does not show the calls
    a run stopped on, and an agent that keeps no paused run of its own
    (ag-ui-openai-agents) resumes from those. A reply the model did not
    stream is in the snapshot alone as well.
    """

    # The IDs of the messages the thread will give again when the run resumes.
    known_ids: frozenset[str] = frozenset()
    # The IDs of all the messages the run was sent, which are not its reply.
    sent_ids: frozenset[str] = frozenset()
    # The conversation, as the last snapshot showed it.
    conversation: tuple[dict, ...] = ()
    # The reply's text so far.
    streamed: str = ""
    # The text message being streamed, and whether it has ended. None when a
    # task shows after the last one.
    text_id: str | None = None
    text_closed: bool = False
    # Whether the run said it ended.
    ended: bool = False


def read_event(state: RunState, event: dict) -> tuple[RunState, list[RenderEvent]]:
    """
    Read one event of a run.

    Args:
        state (RunState): What has been read of the run so far.
        event (dict): One decoded event of the run.

    Returns:
        tuple[RunState, list[RenderEvent]]: The state with the event read,
            and what `parse_agui_event` finds, with a blank line between text
            messages. At the end of the run, the last reply goes ahead of it
            if it was not streamed, and so do the messages to hold if it
            stopped on questions.
    """
    kind = event.get("type")
    if kind == "MESSAGES_SNAPSHOT":
        shown = tuple(
            message for message in event["messages"] if message["role"] in _HELD_ROLES
        )
        state = replace(state, conversation=shown)
    if _ends_text(state, event):
        state = replace(state, text_closed=True)
    calls = {
        call["id"]: call
        for message in state.conversation
        for call in message.get("toolCalls") or []
    }
    rendered: list[RenderEvent] = []
    for each in parse_agui_event(event, calls):
        state, spaced = _with_gap(state, each, event.get("messageId"))
        rendered.append(spaced)
    if kind in ("RUN_FINISHED", "RUN_ERROR"):
        state = replace(state, ended=True)
    if kind != "RUN_FINISHED":
        return state, rendered
    ahead: list[RenderEvent] = []
    if reply := _unstreamed_reply(state):
        state, spaced = _with_gap(
            replace(state, text_closed=True), TextDelta(text=reply), "unstreamed"
        )
        ahead.append(spaced)
    if any(isinstance(each, Interrupt) for each in rendered):
        added = tuple(
            message
            for message in state.conversation
            if message["id"] not in state.known_ids
        )
        if added:
            ahead.append(HeldMessages(added))
    return state, [*ahead, *rendered]


def end_run(state: RunState) -> list[RenderEvent]:
    """
    Read the end of a run's stream.

    Args:
        state (RunState): What was read of the run.

    Returns:
        list[RenderEvent]: An error if the run never said it ended, which
            is how a reply that broke off looks, and an agent that does
            not speak AG-UI; nothing otherwise.
    """
    if state.ended:
        return []
    return [FinalStreamError("the stream ended before the AG-UI run did")]


def _ends_text(state: RunState, event: dict) -> bool:
    """
    Tell whether an event ends the text message being streamed.

    Agents at work side by side interleave their messages, and a break at
    every switch would only scatter them, so one comes only after a message
    has ended. A chunk ends it by opening the next. A sub-agent's text is not
    the reply, so it ends none of it.
    """
    if event.get("subagentRunId") is not None:
        return False
    if event.get("type") == "TEXT_MESSAGE_END":
        return True
    return (
        event.get("type") == "TEXT_MESSAGE_CHUNK"
        and bool(state.text_id)
        and event.get("messageId", state.text_id) != state.text_id
    )


def _with_gap(
    state: RunState, event: RenderEvent, message_id: str | None
) -> tuple[RunState, RenderEvent]:
    """Start a text message that follows another on a line of its own."""
    if isinstance(event, ToolUse | Thinking):
        # The task shows between the texts.
        return replace(state, text_id=None), event
    if not isinstance(event, TextDelta):
        return state, event
    # A chunk that names no message goes on with the one before it.
    message_id = message_id or state.text_id
    follows = (
        state.text_closed and state.text_id is not None and message_id != state.text_id
    )
    read = replace(
        state,
        streamed=state.streamed + event.text,
        text_id=message_id,
        text_closed=False,
    )
    return read, TextDelta(text=f"\n\n{event.text}") if follows else event


def _unstreamed_reply(state: RunState) -> str | None:
    """Find the reply the run ended on, if its text was not streamed."""
    if not state.conversation:
        return None
    last = state.conversation[-1]
    text = last.get("content")
    if last["role"] != "assistant" or last["id"] in state.sent_ids or not text:
        return None
    # The IDs a message is streamed and shown under can differ.
    return None if state.streamed.rstrip().endswith(text.strip()) else text


def parse_agui_event(
    event: dict, calls: Mapping[str, dict] = MappingProxyType({})
) -> list[RenderEvent]:
    """
    Classify one AG-UI event into render events.

    The chunk events are read alongside the events they stand for. An event
    type not named here carries nothing Welt renders.

    Args:
        event (dict): One decoded event of the run.
        calls (Mapping[str, dict]): The conversation's tool calls by ID, for
            a question to say which one it is about.

    Returns:
        list[RenderEvent]: What to render, in order: several only for a run
            that stopped on several questions, and none for an event that
            renders as nothing.
    """
    match event.get("type"):
        case "TEXT_MESSAGE_CONTENT" | "TEXT_MESSAGE_CHUNK" if (
            event.get("subagentRunId") is not None
        ):
            # A sub-agent's answer goes to the agent that called it, which
            # gives the reply.
            return []
        case "TEXT_MESSAGE_CONTENT" | "TEXT_MESSAGE_CHUNK":
            delta = event.get("delta")
            return [TextDelta(text=delta)] if delta else []
        case "REASONING_START":
            # Only that the model thinks shows: the reasoning may repeat the
            # system prompt, and some models send none of it.
            return [Thinking(thinking_id=event.get("messageId"))]
        case "TOOL_CALL_START":
            return [
                ToolUse(name=event["toolCallName"], tool_use_id=event["toolCallId"])
            ]
        case "TOOL_CALL_CHUNK":
            # Only the chunk that opens a call names the tool.
            name = event.get("toolCallName")
            return (
                [ToolUse(name=name, tool_use_id=event.get("toolCallId"))]
                if name
                else []
            )
        case "TOOL_CALL_RESULT":
            # AG-UI's result says nothing about whether the tool failed.
            return [ToolResult(tool_use_id=event["toolCallId"], error=False)]
        case "CUSTOM" if event.get("name") == FILE_EVENT_NAME:
            value = event.get("value")
            file = parse_file_output(value) if isinstance(value, dict) else None
            return [file] if file is not None else []
        case "RUN_FINISHED":
            outcome = event.get("outcome") or {}
            if outcome.get("type") == "cancelled":
                return [RunStopped("the run was cancelled")]
            if outcome.get("type") != "interrupt":
                return []
            return [_parse_interrupt(each, calls) for each in outcome["interrupts"]]
        case "RUN_ERROR":
            return [StreamError(message=event.get("message") or "unknown error")]
    return []


def _parse_interrupt(
    interrupt: dict, calls: Mapping[str, dict]
) -> Interrupt | StreamError:
    """
    Turn an AG-UI interrupt into a question Welt renders.

    The widgets are chosen so that the value an answer submits is the
    `payload` the agent asked for, which then goes back unchanged. A schema
    that one press or one text cannot answer, such as an object with two
    required fields, or a string of limited length, is asked as a form
    instead.

    Without a `responseSchema`, the question is whatever the agent's own
    code gave as its reason, read by Welt's reason contract, so an agent can
    word its buttons there. ag-ui-strands carries that reason in
    `metadata.reason`.

    Args:
        interrupt (dict): One entry of the outcome's `interrupts`.
        calls (Mapping[str, dict]): The conversation's tool calls by ID.

    Returns:
        Interrupt | StreamError: The question, or an error when neither the
            widgets nor a form can produce the answer it asks for. Asking it
            anyway would resume the agent with an answer it did not ask for.
    """
    interrupt_id = interrupt["id"]
    name = interrupt["reason"]
    message = _word_question(interrupt, calls)
    schema = interrupt.get("responseSchema")
    if schema is None:
        metadata = interrupt.get("metadata") or {}
        return Interrupt(
            id=interrupt_id, name=name, reason=metadata.get("reason", message)
        )
    asked = _inline_definitions(schema)
    chosen = _widgets_for_schema(asked)
    if chosen is None:
        # What one press or one text cannot answer is asked as a form.
        form_schema = _choose_form_schema(asked)
        if isinstance(form_schema, str):
            return FinalStreamError(
                message=(
                    f"the agent asked for an answer Welt cannot collect, "
                    f"since {form_schema} ({schema})"
                )
            )
        return Interrupt(
            id=interrupt_id,
            name=name,
            reason={"message": message},
            form_schema=form_schema,
        )
    widgets, answer_field = chosen
    return Interrupt(
        id=interrupt_id,
        name=name,
        reason={"message": message, **widgets},
        answer_field=answer_field,
    )


def _word_question(interrupt: dict, calls: Mapping[str, dict]) -> str:
    """
    Word a question so that it says what it is about.

    An approval is about a tool call, and AG-UI sends the two apart: the
    call in the conversation, and the question naming it by `toolCallId`.
    Integrations that ask for approval by themselves word no more than the
    tool's name, so the call's arguments are shown under it.

    @ag-ui/mastra holds the call back and sends no message for a tool marked
    `requireApproval`, as of 2.1.0, but says in the metadata which call it
    is; that case can go once it sends them. ag-ui-adk asks through a call
    of ADK's own, `adk_request_confirmation`, whose arguments are its
    bookkeeping, and gives the call it asks about in `metadata.adk`. Any
    other question without a message shows its metadata as it came.

    Args:
        interrupt (dict): One entry of the outcome's `interrupts`.
        calls (Mapping[str, dict]): The conversation's tool calls by ID.

    Returns:
        str: The question, as Markdown.
    """
    message = interrupt.get("message")
    metadata = interrupt.get("metadata") or {}
    asked_about = (metadata.get("adk") or {}).get("originalFunctionCall")
    if asked_about is not None:
        return _with_arguments(
            message or f"Approve call to {asked_about['name']}?",
            json.dumps(asked_about.get("args")),
        )
    call = calls.get(interrupt.get("toolCallId") or "")
    if call is not None:
        function = call["function"]
        return _with_arguments(
            message or f"Approve call to {function['name']}?", function["arguments"]
        )
    held_back = metadata.get("mastra") or {}
    if held_back.get("type") == "mastra_tool_approval":
        return _with_arguments(
            message or f"Approve call to {held_back['toolName']}?",
            json.dumps(held_back.get("args")),
        )
    if message or not metadata:
        return message or interrupt["reason"]
    details = json.dumps(metadata, ensure_ascii=False, indent=2)
    return f"{interrupt['reason']}\n{_as_code(details)}"


def _with_arguments(question: str, arguments: str) -> str:
    """
    List a tool call's arguments under a question.

    The model wrote them, so they are shown as code: read as Markdown, they
    could pass for a part of the question.

    Args:
        question (str): The question.
        arguments (str): The call's arguments, as the JSON text it carries.

    Returns:
        str: The question and the list, or the arguments as they came when
            they are not a JSON object.
    """
    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError:
        parsed = arguments
    if not parsed:
        return question
    if not isinstance(parsed, dict):
        return f"{question}\n\n{_as_code(_shorten(arguments, _ARGUMENT_LIMITS[0]))}"
    # A long value must not push the others out of what Slack shows: someone
    # would approve what they never saw.
    for limit in _ARGUMENT_LIMITS:
        items = [
            f"- {_as_name(name, limit)}: {_as_code(_shorten(_as_text(value), limit))}"
            for name, value in parsed.items()
        ]
        listed = "\n".join([question, "", *items])
        if len(listed) <= _QUESTION_MAX:
            return listed
    return f"{question}\n\n{len(parsed)} arguments, too many to show here"


def _as_name(name: str, limit: int) -> str:
    """Show an argument's name, as code unless it is a plain one."""
    if re.fullmatch(r"[\w-]{1,100}", name):
        return f"**{name}**"
    return _as_code(_shorten(_as_text(name), limit))


def _shorten(text: str, limit: int) -> str:
    """Cut text to a length, saying how much is left out."""
    if len(text) <= limit:
        return text
    return f"{text[:limit]}… ({len(text) - limit} more characters)"


def _as_text(value: object) -> str:
    """Give a string as it is, where that shows, and anything else as JSON."""
    if isinstance(value, str) and value.strip():
        return value
    return json.dumps(value, ensure_ascii=False)


def _as_code(text: str) -> str:
    """Quote text as Markdown code, whatever backticks it holds."""
    ticks = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
    if "\n" in text:
        fence = ticks.ljust(3, "`")
        return f"\n{fence}\n{text}\n{fence}"
    pad = " " if "`" in text else ""
    return f"{ticks}{pad}{text}{pad}{ticks}"


def _inline_definitions(schema: dict) -> dict:
    """
    Put a schema's `$defs` where it refers to them.

    Pydantic defines each enum and model there, however simple.

    Args:
        schema (dict): A JSON Schema.

    Returns:
        dict: The schema without references, save for those within the
            definition they refer to, which no widget can ask for, and those
            to anywhere else.
    """
    definitions = {
        f"#/$defs/{name}": definition
        for name, definition in schema.get("$defs", {}).items()
    }

    def inline(node: dict, within: frozenset[str]) -> dict:
        reference = node.get("$ref")
        if reference not in definitions or reference in within:
            return {key: inline_any(each, within) for key, each in node.items()}
        around = {key: each for key, each in node.items() if key != "$ref"}
        return inline({**definitions[reference], **around}, within | {reference})

    def inline_any(value: object, within: frozenset[str]) -> object:
        if isinstance(value, dict):
            return inline(value, within)
        if isinstance(value, list):
            return [inline_any(each, within) for each in value]
        return value

    return inline(
        {key: each for key, each in schema.items() if key != "$defs"}, frozenset()
    )


def _choose_form_schema(schema: dict) -> dict | str:
    """
    Choose what of a response schema to ask as a form.

    Args:
        schema (dict): The interrupt's `responseSchema`.

    Returns:
        dict | str: The schema, or the one field it takes alone where a form
            cannot ask for the others, which may be left out; or why neither
            can be asked.
    """
    form = parse_form_schema(schema)
    if not isinstance(form, str):
        return schema
    name = _find_only_field(schema)
    if name is None:
        return form
    alone = {**schema, "properties": {name: schema["properties"][name]}}
    return form if isinstance(parse_form_schema(alone), str) else alone


def _find_only_field(schema: dict) -> str | None:
    """Find the field of an object that takes one, and None for any other."""
    properties = schema.get("properties") or {}
    # The fields that are not required, such as an approval's edited
    # arguments, are left out.
    names = schema.get("required") or list(properties)
    return names[0] if len(names) == 1 and names[0] in properties else None


def _widgets_for_schema(schema: dict) -> tuple[dict, str | None] | None:
    """
    Choose the widgets whose answers fit a response schema.

    Args:
        schema (dict): The interrupt's `responseSchema`, a JSON Schema.

    Returns:
        tuple[dict, str | None] | None: The widget keys of Welt's reason
            contract, and the field a typed answer goes into; None for a
            schema that asks for more than one press or one text, offers a
            choice too long for a button to carry, or limits what may be
            typed.
    """
    if schema.get("type") != "object":
        widgets = _widgets_for_value(schema)
        if widgets is None or not _fit_buttons(widgets.get("options", ())):
            return None
        return widgets, None
    name = _find_only_field(schema)
    if name is None:
        return None
    widgets = _widgets_for_value(schema["properties"][name])
    if widgets is None:
        return None
    if "input" in widgets:
        return widgets, name
    options = [
        {**option, "value": {name: option["value"]}} for option in widgets["options"]
    ]
    return ({"options": options}, None) if _fit_buttons(options) else None


def _fit_buttons(options: Sequence[dict]) -> bool:
    """Tell whether every option's answer fits the button it is pressed on."""
    return all(fits_button(option["value"]) for option in options)


def _widgets_for_value(schema: dict) -> dict | None:
    """Choose the widgets for a value that is not an object."""
    options: list[dict] | None = None
    if "enum" in schema:
        options = [{"value": choice} for choice in schema["enum"]]
    elif "oneOf" in schema:
        # JSON Schema's way to name the choices, as MCP's elicitation does.
        if not all("const" in choice for choice in schema["oneOf"]):
            return None
        options = [
            {"value": choice["const"]}
            | ({"label": choice["title"]} if choice.get("title") else {})
            for choice in schema["oneOf"]
        ]
    elif schema.get("type") == "boolean":
        options = [
            {"value": True, "label": "Approve", "style": "primary"},
            {"value": False, "label": "Reject", "style": "danger"},
        ]
    elif schema.get("type") == "string" and not _limits_text(schema):
        return {"input": {}}
    if options is None or not 0 < len(options) <= MAX_OPTIONS:
        return None
    # A value in an object has no label of its own to fall back on.
    return {
        "options": [
            {"label": _as_text(choice)} | option
            for option in options
            for choice in [option["value"]]
        ]
    }


def _limits_text(schema: dict) -> bool:
    """Tell whether a string is limited in a way that a form checks."""
    return schema.get("format") in ("date", "date-time") or bool(
        {"minLength", "maxLength"} & schema.keys()
    )
