"""Tests for the AG-UI dialect: the run Welt asks for and the events it reads.

The event bodies are ones ag-ui-strands 1.1.0 sent.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import cast

import pytest
from cobito import (
    FileOutput,
    Form,
    FormField,
    TextDelta,
    Thinking,
    ToolResult,
    ToolUse,
)

from app.agui_logic import (
    Run,
    RunState,
    _as_code,
    _as_name,
    _as_text,
    _AskedInterrupt,
    _build_media_part,
    _build_message,
    _build_part,
    _button_widgets,
    _call_to_approve,
    _CallToApprove,
    _choose_form,
    _choose_widgets,
    _ends_text,
    _find_only_field,
    _fit_buttons,
    _inline_definitions,
    _is_image_block,
    _is_text_block,
    _is_video_block,
    _limits_text,
    _mime_type,
    _named_choices,
    _parse_interrupt,
    _read_interrupt,
    _read_outcome,
    _shorten,
    _tool_use,
    _unstreamed_reply,
    _Widgets,
    _widgets_for_schema,
    _widgets_for_value,
    _with_arguments,
    _with_gap,
    _word_question,
    build_resumed_run,
    build_run,
    build_run_input,
    build_thread_id,
    end_run,
    parse_agui_event,
    read_event,
    run_payload,
)
from app.converse_logic import (
    FILE_BLOCK_OVERHEAD_BYTES,
    ContentBlock,
    FileSource,
    Message,
)
from app.form_logic import QuestionForm
from app.stream_logic import (
    CANCELLED,
    AguiMessage,
    FinalStreamError,
    HeldMessages,
    Interrupt,
    RenderEvent,
    RunStopped,
    StreamError,
    ToolCall,
)

# --- the run Welt asks for -------------------------------------------------------


@pytest.mark.parametrize(
    ("session_id", "turn_id", "expected"),
    [
        ("slack_T1_C1_1-2", "t-1", "slack_T1_C1_1-2-t-1"),
        # Another turn of the thread, and another thread.
        ("slack_T1_C1_1-2", "t-2", "slack_T1_C1_1-2-t-2"),
        ("slack_T1_C1_1-3", "t-1", "slack_T1_C1_1-3-t-1"),
    ],
)
def test_build_thread_id(session_id: str, turn_id: str, expected: str):
    assert build_thread_id(session_id, turn_id=turn_id) == expected


HI: Message = {"role": "user", "content": [{"text": "@alice: hi"}]}
HELLO: Message = {"role": "assistant", "content": [{"text": "**Hello**"}]}
CALL: ToolCall = {
    "id": "c-1",
    "function": {"name": "delete_file", "arguments": '{"path": "/srv/a"}'},
}
CALLS = {"c-1": CALL}
CALLED: AguiMessage = {"id": "a-1", "role": "assistant", "toolCalls": [CALL]}
RESULT = cast(
    "AguiMessage",
    {"id": "r-1", "role": "tool", "toolCallId": "c-0", "content": "日本"},
)
# A run of nothing, for the rows to say what theirs holds.
BODY = {
    "threadId": "t",
    "runId": "r",
    "protocolVersion": "1.0",
    "state": {},
    "messages": [],
    "tools": [],
    "context": [],
    "forwardedProps": {},
}


@pytest.mark.parametrize(
    ("messages", "held", "expected"),
    [
        ([], [], {**BODY, "messages": []}),
        (
            [HI],
            [],
            {
                **BODY,
                "messages": [{"id": "m-0", "role": "user", "content": "@alice: hi"}],
            },
        ),
        (
            [HI, HELLO, HI],
            [],
            {
                **BODY,
                "messages": [
                    {"id": "m-0", "role": "user", "content": "@alice: hi"},
                    {"id": "m-1", "role": "assistant", "content": "**Hello**"},
                    {"id": "m-2", "role": "user", "content": "@alice: hi"},
                ],
            },
        ),
        # What was held goes last, as it came.
        (
            [HI],
            [CALLED, RESULT],
            {
                **BODY,
                "messages": [
                    {"id": "m-0", "role": "user", "content": "@alice: hi"},
                    CALLED,
                    RESULT,
                ],
            },
        ),
        ([], [CALLED], {**BODY, "messages": [CALLED]}),
    ],
)
def test_build_run_input(
    messages: list[Message], held: list[AguiMessage], expected: dict
):
    body = build_run_input(
        messages, thread_id="t", run_id="r", message_id_prefix="m", held=held
    )

    assert body == expected


NO_MESSAGES: list[Message] = []


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        ({}, {**BODY, "resume": []}),
        (
            {"i-1": {"approved": False}},
            {
                **BODY,
                "resume": [
                    {
                        "interruptId": "i-1",
                        "status": "resolved",
                        "payload": {"approved": False},
                    }
                ],
            },
        ),
        (
            {"i-1": False},
            {
                **BODY,
                "resume": [
                    {"interruptId": "i-1", "status": "resolved", "payload": False}
                ],
            },
        ),
        (
            {"i-1": ""},
            {
                **BODY,
                "resume": [{"interruptId": "i-1", "status": "resolved", "payload": ""}],
            },
        ),
        # AG-UI's payload is any JSON value but null.
        (
            {"i-1": None},
            {**BODY, "resume": [{"interruptId": "i-1", "status": "resolved"}]},
        ),
        (
            {"i-1": CANCELLED},
            {**BODY, "resume": [{"interruptId": "i-1", "status": "cancelled"}]},
        ),
        (
            {"i-2": "blue", "i-1": CANCELLED, "i-3": True},
            {
                **BODY,
                "resume": [
                    {"interruptId": "i-2", "status": "resolved", "payload": "blue"},
                    {"interruptId": "i-1", "status": "cancelled"},
                    {"interruptId": "i-3", "status": "resolved", "payload": True},
                ],
            },
        ),
    ],
)
def test_build_run_input_that_answers(answers: dict[str, object], expected: dict):
    body = build_run_input(
        NO_MESSAGES, thread_id="t", run_id="r", message_id_prefix="m", answers=answers
    )

    assert body == expected


TEXT: ContentBlock = {"text": "@alice: look"}
IMAGE: ContentBlock = {"image": {"format": "png", "source": {"bytes": "BBBB"}}}
VIDEO: ContentBlock = {"video": {"format": "mp4", "source": {"bytes": "CCCC"}}}
DOCUMENT: ContentBlock = {
    "document": {"format": "pdf", "name": "Q3 sales", "source": {"bytes": "AAAA"}}
}
TEXT_PART = {"type": "text", "text": "@alice: look"}
IMAGE_PART = {
    "type": "image",
    "source": {"type": "data", "value": "BBBB", "mimeType": "image/png"},
}
VIDEO_PART = {
    "type": "video",
    "source": {"type": "data", "value": "CCCC", "mimeType": "video/mp4"},
}
DOCUMENT_PART = {
    "type": "document",
    "source": {"type": "data", "value": "AAAA", "mimeType": "application/pdf"},
    "metadata": {"filename": "Q3 sales"},
}


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            {"role": "user", "content": [TEXT]},
            {"id": "m-1", "role": "user", "content": "@alice: look"},
        ),
        (
            {"role": "user", "content": [{"text": "one"}, {"text": "two\nlines"}]},
            {"id": "m-1", "role": "user", "content": "one\n\ntwo\nlines"},
        ),
        (
            {"role": "assistant", "content": [{"text": "Done"}]},
            {"id": "m-1", "role": "assistant", "content": "Done"},
        ),
        # With a file, every block is a part, in the order of the message.
        (
            {"role": "user", "content": [IMAGE]},
            {"id": "m-1", "role": "user", "content": [IMAGE_PART]},
        ),
        (
            {"role": "user", "content": [DOCUMENT, TEXT]},
            {"id": "m-1", "role": "user", "content": [DOCUMENT_PART, TEXT_PART]},
        ),
        (
            {"role": "user", "content": [TEXT, TEXT, VIDEO]},
            {
                "id": "m-1",
                "role": "user",
                "content": [TEXT_PART, TEXT_PART, VIDEO_PART],
            },
        ),
        (
            {"role": "user", "content": [DOCUMENT, TEXT, IMAGE]},
            {
                "id": "m-1",
                "role": "user",
                "content": [DOCUMENT_PART, TEXT_PART, IMAGE_PART],
            },
        ),
    ],
)
def test_build_message(message: Message, expected: dict):
    assert _build_message(message, "m-1") == expected


@pytest.mark.parametrize(
    ("block", "expected"),
    [(TEXT, True), (IMAGE, False), (VIDEO, False), (DOCUMENT, False)],
)
def test_is_text_block(block: ContentBlock, expected: bool):
    assert _is_text_block(block) is expected


@pytest.mark.parametrize(
    ("block", "expected"),
    [(TEXT, False), (IMAGE, True), (VIDEO, False), (DOCUMENT, False)],
)
def test_is_image_block(block: ContentBlock, expected: bool):
    assert _is_image_block(block) is expected


@pytest.mark.parametrize(
    ("block", "expected"),
    [(TEXT, False), (IMAGE, False), (VIDEO, True), (DOCUMENT, False)],
)
def test_is_video_block(block: ContentBlock, expected: bool):
    assert _is_video_block(block) is expected


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        (TEXT, TEXT_PART),
        (IMAGE, IMAGE_PART),
        (VIDEO, VIDEO_PART),
        # Only a document has a name.
        (DOCUMENT, DOCUMENT_PART),
    ],
)
def test_build_part(block: ContentBlock, expected: dict):
    assert _build_part(block) == expected


# Less the comma and the space that join a part to the next.
ROOM_FOR_A_PART = FILE_BLOCK_OVERHEAD_BYTES - len(", ")


@pytest.mark.parametrize(
    "block",
    [
        {"image": {"format": "webp", "source": {"bytes": ""}}},
        {"video": {"format": "mkv", "source": {"bytes": ""}}},
        # The longest media type, under the longest name Converse accepts.
        {"document": {"format": "docx", "name": "a" * 200, "source": {"bytes": ""}}},
    ],
)
def test_build_part_adds_no_more_than_is_reckoned_for_a_file(block: ContentBlock):
    assert len(json.dumps(_build_part(block))) <= ROOM_FOR_A_PART


@pytest.mark.parametrize(
    ("kind", "file_format", "source", "expected"),
    [
        (
            "image",
            "jpeg",
            {"bytes": "aW1n"},
            {
                "type": "image",
                "source": {"type": "data", "value": "aW1n", "mimeType": "image/jpeg"},
            },
        ),
        (
            "document",
            "csv",
            {"bytes": ""},
            {
                "type": "document",
                "source": {"type": "data", "value": "", "mimeType": "text/csv"},
            },
        ),
    ],
)
def test_build_media_part(
    kind: str, file_format: str, source: FileSource, expected: dict
):
    assert _build_media_part(kind, file_format, source) == expected


@pytest.mark.parametrize(
    ("file_format", "expected"),
    [
        ("png", "image/png"),
        ("jpeg", "image/jpeg"),
        ("gif", "image/gif"),
        ("webp", "image/webp"),
        ("pdf", "application/pdf"),
        ("csv", "text/csv"),
        ("doc", "application/msword"),
        (
            "docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        ("xls", "application/vnd.ms-excel"),
        ("xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("html", "text/html"),
        ("txt", "text/plain"),
        ("md", "text/markdown"),
        ("mkv", "video/x-matroska"),
        ("mov", "video/quicktime"),
        ("mp4", "video/mp4"),
        ("webm", "video/webm"),
        ("flv", "video/x-flv"),
        ("mpeg", "video/mpeg"),
        ("mpg", "video/mpeg"),
        ("wmv", "video/x-ms-wmv"),
        ("three_gp", "video/3gpp"),
        # None of Converse's.
        ("zzz", "application/octet-stream"),
        ("PNG ", "application/octet-stream"),
        ("日本", "application/octet-stream"),
        ("", "application/octet-stream"),
    ],
)
def test_mime_type(file_format: str, expected: str):
    assert _mime_type(file_format) == expected


@pytest.mark.parametrize(
    ("run", "expected"),
    [
        (Run({}, RunState()), b"{}"),
        (
            Run({"threadId": "t", "messages": []}, RunState()),
            b'{"threadId": "t", "messages": []}',
        ),
        (
            Run({"state": None, "text": "日"}, RunState()),
            b'{"state": null, "text": "\\u65e5"}',
        ),
    ],
)
def test_run_payload(run: Run, expected: bytes):
    assert run_payload(run) == expected


@pytest.mark.parametrize(
    ("messages", "last_is_posted", "expected"),
    [
        ([], True, Run({**BODY, "messages": []}, RunState())),
        ([], False, Run({**BODY, "messages": []}, RunState())),
        (
            [HI],
            True,
            Run(
                {
                    **BODY,
                    "messages": [
                        {"id": "t-0", "role": "user", "content": "@alice: hi"}
                    ],
                },
                RunState(known_ids=frozenset({"t-0"}), sent_ids=frozenset({"t-0"})),
            ),
        ),
        # The thread will not give again what is not in it.
        (
            [HI],
            False,
            Run(
                {
                    **BODY,
                    "messages": [
                        {"id": "t-0", "role": "user", "content": "@alice: hi"}
                    ],
                },
                RunState(known_ids=frozenset(), sent_ids=frozenset({"t-0"})),
            ),
        ),
        (
            [HI, HELLO, HI],
            False,
            Run(
                {
                    **BODY,
                    "messages": [
                        {"id": "t-0", "role": "user", "content": "@alice: hi"},
                        {"id": "t-1", "role": "assistant", "content": "**Hello**"},
                        {"id": "t-2", "role": "user", "content": "@alice: hi"},
                    ],
                },
                RunState(
                    known_ids=frozenset({"t-0", "t-1"}),
                    sent_ids=frozenset({"t-0", "t-1", "t-2"}),
                ),
            ),
        ),
    ],
)
def test_build_run(messages: list[Message], last_is_posted: bool, expected: Run):
    run = build_run(messages, thread_id="t", run_id="r", last_is_posted=last_is_posted)

    assert run == expected


ANSWERS = {"i-1": True}
RESUMED = [{"interruptId": "i-1", "status": "resolved", "payload": True}]


@pytest.mark.parametrize(
    ("messages", "held", "expected"),
    [
        ([], [], Run({**BODY, "messages": [], "resume": RESUMED}, RunState())),
        # What was held is sent, and held again if the run stops again.
        (
            [HI],
            [CALLED, RESULT],
            Run(
                {
                    **BODY,
                    "messages": [
                        {"id": "t-0", "role": "user", "content": "@alice: hi"},
                        CALLED,
                        RESULT,
                    ],
                    "resume": RESUMED,
                },
                RunState(
                    known_ids=frozenset({"t-0"}),
                    sent_ids=frozenset({"t-0", "a-1", "r-1"}),
                ),
            ),
        ),
        (
            [HI],
            [],
            Run(
                {
                    **BODY,
                    "messages": [
                        {"id": "t-0", "role": "user", "content": "@alice: hi"}
                    ],
                    "resume": RESUMED,
                },
                RunState(known_ids=frozenset({"t-0"}), sent_ids=frozenset({"t-0"})),
            ),
        ),
    ],
)
def test_build_resumed_run(
    messages: list[Message], held: list[AguiMessage], expected: Run
):
    run = build_resumed_run(
        messages, held=held, answers=ANSWERS, thread_id="t", run_id="r"
    )

    assert run == expected


# --- reading a run event by event ------------------------------------------------

ASKED = cast(
    "AguiMessage", {"id": "m-0", "role": "user", "content": "@alice: delete it"}
)
REPLY = cast("AguiMessage", {"id": "a-2", "role": "assistant", "content": "OK"})
THOUGHT = {"id": "r-1", "role": "reasoning", "content": "hmm"}
FINISH = {"type": "RUN_FINISHED"}
STOP = {
    "type": "RUN_FINISHED",
    "outcome": {
        "type": "interrupt",
        "interrupts": [{"id": "i-1", "reason": "x", "toolCallId": "c-1"}],
    },
}
QUESTION = Interrupt(id="i-1", name="x", reason="x")
REPLIED = RunState(conversation=(REPLY,))
APPROVAL = Interrupt(
    id="i-1", name="x", reason="Approve call to delete_file?\n\n- **path**: `/srv/a`"
)


@pytest.mark.parametrize(
    ("state", "event", "after", "expected"),
    [
        (
            RunState(),
            {"type": "TEXT_MESSAGE_CONTENT", "messageId": "a", "delta": "O"},
            RunState(streamed="O", text_id="a"),
            [TextDelta(text="O")],
        ),
        (
            RunState(streamed="O", text_id="a"),
            {"type": "TEXT_MESSAGE_CONTENT", "messageId": "a", "delta": "ne"},
            RunState(streamed="One", text_id="a"),
            [TextDelta(text="ne")],
        ),
        (
            RunState(streamed="One", text_id="a"),
            {"type": "TEXT_MESSAGE_END", "messageId": "a"},
            RunState(streamed="One", text_id="a", text_closed=True),
            [],
        ),
        # A message after an ended one starts on a line of its own.
        (
            RunState(streamed="One", text_id="a", text_closed=True),
            {"type": "TEXT_MESSAGE_CONTENT", "messageId": "b", "delta": "Two"},
            RunState(streamed="OneTwo", text_id="b"),
            [TextDelta(text="\n\nTwo")],
        ),
        # A chunk ends the message before it by naming another, not by naming none.
        (
            RunState(streamed="One", text_id="a"),
            {"type": "TEXT_MESSAGE_CHUNK", "messageId": "b", "delta": "Two"},
            RunState(streamed="OneTwo", text_id="b"),
            [TextDelta(text="\n\nTwo")],
        ),
        (
            RunState(streamed="O", text_id="a"),
            {"type": "TEXT_MESSAGE_CHUNK", "delta": "ne"},
            RunState(streamed="One", text_id="a"),
            [TextDelta(text="ne")],
        ),
        # Messages streamed side by side are not scattered over lines.
        (
            RunState(streamed="O", text_id="a"),
            {"type": "TEXT_MESSAGE_CONTENT", "messageId": "b", "delta": "T"},
            RunState(streamed="OT", text_id="b"),
            [TextDelta(text="T")],
        ),
        # A sub-agent's text is no part of the reply, and ends none of it.
        (
            RunState(streamed="O", text_id="a"),
            {
                "type": "TEXT_MESSAGE_CHUNK",
                "messageId": "s",
                "delta": "9",
                "subagentRunId": "s",
            },
            RunState(streamed="O", text_id="a"),
            [],
        ),
        (
            RunState(streamed="O", text_id="a"),
            {"type": "TEXT_MESSAGE_END", "messageId": "s", "subagentRunId": "s"},
            RunState(streamed="O", text_id="a"),
            [],
        ),
        # A tool shows between the texts, so the next one needs no gap.
        (
            RunState(streamed="One", text_id="a", text_closed=True),
            {"type": "TOOL_CALL_START", "toolCallId": "c", "toolCallName": "now"},
            RunState(streamed="One", text_closed=True),
            [ToolUse(name="now", tool_use_id="c")],
        ),
        (
            RunState(streamed="One", text_closed=True),
            {"type": "TEXT_MESSAGE_CONTENT", "messageId": "b", "delta": "Two"},
            RunState(streamed="OneTwo", text_id="b"),
            [TextDelta(text="Two")],
        ),
        (
            RunState(streamed="Ha"),
            {"type": "RUN_ERROR", "message": "broke"},
            RunState(streamed="Ha", ended=True),
            [StreamError(message="broke")],
        ),
        (
            RunState(),
            {"type": "RUN_FINISHED", "outcome": {"type": "cancelled"}},
            RunState(ended=True),
            [RunStopped("the run was cancelled")],
        ),
        (RunState(), FINISH, RunState(ended=True), []),
        (RunState(), {"type": "RUN_STARTED"}, RunState(), []),
        (RunState(), {"error": "boom"}, RunState(), []),
    ],
)
def test_read_event(
    state: RunState, event: dict, after: RunState, expected: list[RenderEvent]
):
    assert read_event(state, event) == (after, expected)


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (
            {"type": "MESSAGES_SNAPSHOT", "messages": [ASKED, CALLED, RESULT, REPLY]},
            (RunState(conversation=(ASKED, CALLED, RESULT, REPLY)), []),
        ),
        # Reasoning is for a screen, and so is what else is no part of the talk.
        (
            {"type": "MESSAGES_SNAPSHOT", "messages": [ASKED, THOUGHT, CALLED]},
            (RunState(conversation=(ASKED, CALLED)), []),
        ),
        (
            {
                "type": "MESSAGES_SNAPSHOT",
                "messages": [
                    {"id": "s-1", "role": "system", "content": "Be kind."},
                    ASKED,
                ],
            },
            (RunState(conversation=(ASKED,)), []),
        ),
        # What is no message.
        (
            {
                "type": "MESSAGES_SNAPSHOT",
                "messages": [{"role": "user", "content": "hi"}, None, "hi", ASKED],
            },
            (RunState(conversation=(ASKED,)), []),
        ),
        (
            {"type": "MESSAGES_SNAPSHOT", "messages": []},
            (RunState(conversation=()), []),
        ),
        (
            {"type": "MESSAGES_SNAPSHOT", "messages": None},
            (RunState(conversation=()), []),
        ),
        (
            {"type": "MESSAGES_SNAPSHOT", "messages": {"id": "m-0"}},
            (RunState(conversation=()), []),
        ),
    ],
)
def test_read_event_of_a_snapshot(
    event: dict, expected: tuple[RunState, list[RenderEvent]]
):
    # Only the last snapshot counts.
    assert read_event(REPLIED, event) == expected


@pytest.mark.parametrize(
    ("state", "event", "expected"),
    [
        # A reply that was not streamed shows at the end.
        (RunState(conversation=(ASKED, REPLY)), FINISH, [TextDelta(text="OK")]),
        (
            RunState(conversation=(ASKED, REPLY), streamed="Looking.", text_id="a"),
            FINISH,
            [TextDelta(text="\n\nOK")],
        ),
        # A tool showed after what was streamed.
        (
            RunState(conversation=(ASKED, REPLY), streamed="Looking."),
            FINISH,
            [TextDelta(text="OK")],
        ),
        (
            RunState(conversation=(ASKED, REPLY), streamed="OK", text_id="a"),
            FINISH,
            [],
        ),
        # What the run was sent is not its reply.
        (
            RunState(conversation=(ASKED, REPLY), sent_ids=frozenset({"m-0", "a-2"})),
            FINISH,
            [],
        ),
        (RunState(conversation=(REPLY, ASKED)), FINISH, []),
        # A question is told which call it is about once a snapshot showed it.
        (RunState(), STOP, [QUESTION]),
        (
            RunState(conversation=(ASKED,), known_ids=frozenset({"m-0"})),
            STOP,
            [QUESTION],
        ),
        # What the thread does not show is held with the question.
        (
            RunState(conversation=(ASKED, CALLED), known_ids=frozenset({"m-0"})),
            STOP,
            [HeldMessages((CALLED,)), APPROVAL],
        ),
        (
            RunState(conversation=(ASKED, CALLED)),
            STOP,
            [HeldMessages((ASKED, CALLED)), APPROVAL],
        ),
        # Held before, and sent back by the run that resumed.
        (
            RunState(
                conversation=(ASKED, CALLED),
                known_ids=frozenset({"m-0"}),
                sent_ids=frozenset({"m-0", "a-1"}),
            ),
            STOP,
            [HeldMessages((CALLED,)), APPROVAL],
        ),
        (
            RunState(conversation=(ASKED, CALLED), known_ids=frozenset({"m-0", "a-1"})),
            STOP,
            [APPROVAL],
        ),
        # Without a question, nothing is held.
        (
            RunState(conversation=(ASKED, CALLED), known_ids=frozenset({"m-0"})),
            FINISH,
            [],
        ),
        # The reply comes first, then what is held, then the question.
        (
            RunState(conversation=(CALLED, REPLY)),
            STOP,
            [TextDelta(text="OK"), HeldMessages((CALLED, REPLY)), APPROVAL],
        ),
    ],
)
def test_read_event_at_the_end_of_a_run(
    state: RunState, event: dict, expected: list[RenderEvent]
):
    after, rendered = read_event(state, event)

    assert rendered == expected
    assert after.ended


BROKE_OFF = FinalStreamError("the stream ended before the AG-UI run did")


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (RunState(ended=True), []),
        (RunState(streamed="Done.", ended=True), []),
        (RunState(), [BROKE_OFF]),
        (RunState(streamed="Ha", text_id="a", text_closed=True), [BROKE_OFF]),
    ],
)
def test_end_run(state: RunState, expected: list[RenderEvent]):
    assert end_run(state) == expected


@pytest.mark.parametrize(
    ("state", "event", "expected"),
    [
        (RunState(text_id="a"), {"type": "TEXT_MESSAGE_END", "messageId": "a"}, True),
        (RunState(text_id=None), {"type": "TEXT_MESSAGE_END"}, True),
        # A chunk ends the message before it by opening the next.
        (RunState(text_id="a"), {"type": "TEXT_MESSAGE_CHUNK", "messageId": "b"}, True),
        (
            RunState(text_id="a"),
            {"type": "TEXT_MESSAGE_CHUNK", "messageId": "a"},
            False,
        ),
        (RunState(text_id="a"), {"type": "TEXT_MESSAGE_CHUNK"}, False),
        (
            RunState(text_id=None),
            {"type": "TEXT_MESSAGE_CHUNK", "messageId": "a"},
            False,
        ),
        (RunState(text_id=None), {"type": "TEXT_MESSAGE_CHUNK"}, False),
        # Content of another message may be streamed beside this one.
        (
            RunState(text_id="a"),
            {"type": "TEXT_MESSAGE_CONTENT", "messageId": "b"},
            False,
        ),
        (RunState(text_id="a"), {"type": "TOOL_CALL_START", "messageId": "b"}, False),
        (RunState(text_id="a"), {"type": "RUN_FINISHED"}, False),
        # A sub-agent's text ends none of the reply's.
        (
            RunState(text_id="a"),
            {"type": "TEXT_MESSAGE_END", "subagentRunId": "s"},
            False,
        ),
        (
            RunState(text_id="a"),
            {"type": "TEXT_MESSAGE_CHUNK", "messageId": "b", "subagentRunId": "s"},
            False,
        ),
    ],
)
def test_ends_text(state: RunState, event: dict, expected: bool):
    assert _ends_text(state, event) is expected


TWO = TextDelta(text="Two")
OPEN = RunState(streamed="One", text_id="a")
CLOSED = RunState(streamed="One", text_id="a", text_closed=True)
TOOL = ToolUse(name="now", tool_use_id="c")
THINKING = Thinking(thinking_id="r")
TOOL_RESULT = ToolResult(tool_use_id="c", error=False)


@pytest.mark.parametrize(
    ("state", "event", "message_id", "after", "shown"),
    [
        (RunState(), TWO, "b", RunState(streamed="Two", text_id="b"), TWO),
        (RunState(), TWO, None, RunState(streamed="Two"), TWO),
        # Only text that follows an ended message has a gap, which is not kept.
        (
            CLOSED,
            TWO,
            "b",
            RunState(streamed="OneTwo", text_id="b"),
            TextDelta(text="\n\nTwo"),
        ),
        (CLOSED, TWO, "a", RunState(streamed="OneTwo", text_id="a"), TWO),
        (CLOSED, TWO, None, RunState(streamed="OneTwo", text_id="a"), TWO),
        (OPEN, TWO, "b", RunState(streamed="OneTwo", text_id="b"), TWO),
        (
            RunState(streamed="One", text_closed=True),
            TWO,
            "b",
            RunState(streamed="OneTwo", text_id="b"),
            TWO,
        ),
        # A task parts the texts by itself.
        (CLOSED, TOOL, "b", RunState(streamed="One", text_closed=True), TOOL),
        (CLOSED, THINKING, "b", RunState(streamed="One", text_closed=True), THINKING),
        (CLOSED, TOOL_RESULT, "b", CLOSED, TOOL_RESULT),
    ],
)
def test_with_gap(
    state: RunState,
    event: RenderEvent,
    message_id: str | None,
    after: RunState,
    shown: RenderEvent,
):
    assert _with_gap(state, event, message_id) == (after, shown)


def _said(content: str | None, role: str = "assistant") -> AguiMessage:
    return cast("AguiMessage", {"id": "a", "role": role, "content": content})


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (RunState(conversation=(REPLY, _said("Done.\n"))), "Done.\n"),
        (
            RunState(conversation=(REPLY, _said("Done.\n")), streamed="Done. And more"),
            "Done.\n",
        ),
        (RunState(conversation=(REPLY, _said("OK")), streamed="Looking. OK?"), "OK"),
        # It was streamed, whatever is around it.
        (RunState(conversation=(REPLY, _said("Done.\n")), streamed="Done."), None),
        (
            RunState(conversation=(REPLY, _said("Done.")), streamed="One\n\nDone. \n"),
            None,
        ),
        # It was sent to the run.
        (
            RunState(conversation=(REPLY, _said("Done.")), sent_ids=frozenset({"a"})),
            None,
        ),
        (
            RunState(conversation=(REPLY, _said("Done.")), sent_ids=frozenset({"b"})),
            "Done.",
        ),
        # It is no reply, or says nothing. Only the last message can be one.
        (RunState(conversation=(REPLY, _said("Done.", role="user"))), None),
        (RunState(conversation=(REPLY, _said(""))), None),
        (RunState(conversation=(REPLY, _said(None))), None),
        (RunState(conversation=(), streamed="Done."), None),
        (RunState(conversation=(REPLY, {"id": "a", "role": "assistant"})), None),
    ],
)
def test_unstreamed_reply(state: RunState, expected: str | None):
    assert _unstreamed_reply(state) == expected


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        ({"type": "TEXT_MESSAGE_CONTENT", "delta": "hi"}, [TextDelta(text="hi")]),
        ({"type": "TEXT_MESSAGE_CHUNK", "delta": "hi"}, [TextDelta(text="hi")]),
        ({"type": "TEXT_MESSAGE_CHUNK", "messageId": "m"}, []),
        # A sub-agent's answer is not shown, and its tools are.
        ({"type": "TEXT_MESSAGE_CONTENT", "delta": "hi", "subagentRunId": "c"}, []),
        ({"type": "TEXT_MESSAGE_CHUNK", "delta": "hi", "subagentRunId": "c"}, []),
        (
            {
                "type": "TOOL_CALL_START",
                "toolCallId": "c::d",
                "toolCallName": "now",
                "subagentRunId": "c",
            },
            [ToolUse(name="now", tool_use_id="c::d")],
        ),
        (
            {"type": "TOOL_CALL_START", "toolCallId": "c", "toolCallName": "now"},
            [ToolUse(name="now", tool_use_id="c")],
        ),
        (
            {"type": "TOOL_CALL_CHUNK", "toolCallId": "c", "toolCallName": "now"},
            [ToolUse(name="now", tool_use_id="c")],
        ),
        ({"type": "TOOL_CALL_CHUNK", "toolCallId": "c", "delta": "{"}, []),
        (
            {"type": "TOOL_CALL_RESULT", "toolCallId": "c", "content": "09:30"},
            [ToolResult(tool_use_id="c", error=False)],
        ),
        (
            {"type": "REASONING_START", "messageId": "r"},
            [Thinking(thinking_id="r")],
        ),
        ({"type": "REASONING_MESSAGE_CONTENT", "delta": "hmm"}, []),
        ({"type": "REASONING_END", "messageId": "r"}, []),
        (
            {
                "type": "CUSTOM",
                "name": "welt.file",
                "value": {"name": "a.png", "bytes": "aW1n"},
            },
            [FileOutput(name="a.png", data=b"img")],
        ),
        ({"type": "CUSTOM", "name": "welt.file", "value": {"name": "a.png"}}, []),
        ({"type": "CUSTOM", "name": "welt.file", "value": "a.png"}, []),
        (
            {
                "type": "CUSTOM",
                "name": "other",
                "value": {"name": "a.png", "bytes": "aW1n"},
            },
            [],
        ),
        ({"type": "RUN_ERROR", "message": "broke"}, [StreamError(message="broke")]),
        ({"type": "RUN_ERROR"}, [StreamError(message="unknown error")]),
        ({"type": "RUN_FINISHED", "outcome": {"type": "success"}}, []),
        ({"type": "RUN_FINISHED"}, []),
        (
            {"type": "RUN_FINISHED", "outcome": {"type": "cancelled"}},
            [RunStopped("the run was cancelled")],
        ),
        (STOP, [APPROVAL]),
        ({"type": "RUN_STARTED"}, []),
        ({"type": "SOMETHING_NEW"}, []),
        ({}, []),
        # What else an event carries changes nothing.
        (
            {
                "type": "TEXT_MESSAGE_CONTENT",
                "delta": "hi",
                "timestamp": 1,
                "rawEvent": {"type": "RUN_ERROR"},
                "subagentRunId": None,
            },
            [TextDelta(text="hi")],
        ),
    ],
)
def test_parse_agui_event(event: dict, expected: list[RenderEvent]):
    assert parse_agui_event(event, CALLS) == expected


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (
            {"toolCallId": "c-1", "toolCallName": "now"},
            [ToolUse(name="now", tool_use_id="c-1")],
        ),
        ({"toolCallName": "now"}, [ToolUse(name="now", tool_use_id=None)]),
        (
            {"toolCallId": 7, "toolCallName": "now"},
            [ToolUse(name="now", tool_use_id=None)],
        ),
        ({"toolCallId": "c-1"}, []),
        ({"toolCallId": "c-1", "toolCallName": ""}, []),
        ({"toolCallId": "c-1", "toolCallName": 7}, []),
        ({"toolCallId": "c-1", "toolCallName": []}, []),
    ],
)
def test_tool_use(event: dict, expected: list[RenderEvent]):
    assert _tool_use(event) == expected


NO_QUESTIONS = FinalStreamError("the agent stopped without its questions")
UNREADABLE = FinalStreamError("the agent asked a question Welt cannot read")


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ({}, []),
        ({"type": "success"}, []),
        ({"type": None}, []),
        ({"type": ["interrupt"]}, []),
        ({"type": "cancelled"}, [RunStopped("the run was cancelled")]),
        ({"type": "interrupt", "interrupts": []}, []),
        (
            {"type": "interrupt", "interrupts": [{"id": "i-1", "reason": "r1"}]},
            [Interrupt(id="i-1", name="r1", reason="r1")],
        ),
        # Several questions are asked in order, each read by itself.
        (
            {
                "type": "interrupt",
                "interrupts": [
                    {"id": "i-2", "reason": "r2"},
                    {"id": "i-3"},
                    {"id": "i-1", "reason": "r1", "toolCallId": "c-1"},
                ],
            },
            [
                Interrupt(id="i-2", name="r2", reason="r2"),
                UNREADABLE,
                Interrupt(
                    id="i-1",
                    name="r1",
                    reason="Approve call to delete_file?\n\n- **path**: `/srv/a`",
                ),
            ],
        ),
        ({"type": "interrupt"}, [NO_QUESTIONS]),
        ({"type": "interrupt", "interrupts": None}, [NO_QUESTIONS]),
        ({"type": "interrupt", "interrupts": {}}, [NO_QUESTIONS]),
        ({"type": "interrupt", "interrupts": "i-1"}, [NO_QUESTIONS]),
        ({"type": "interrupt", "interrupts": 7}, [NO_QUESTIONS]),
    ],
)
def test_read_outcome(outcome: dict, expected: list[RenderEvent]):
    assert _read_outcome(outcome, CALLS) == expected


# --- wording a question ----------------------------------------------------------


@pytest.mark.parametrize(
    ("interrupt", "expected"),
    [
        (
            {
                "id": "i-1",
                "reason": "tool_call",
                "message": "Sure?",
                "toolCallId": "c-1",
                "metadata": {"a": 1},
                "responseSchema": {"type": "boolean"},
            },
            _AskedInterrupt(
                "i-1", "tool_call", "Sure?", "c-1", {"a": 1}, {"type": "boolean"}
            ),
        ),
        (
            {"id": "i-1", "reason": "ask"},
            _AskedInterrupt("i-1", "ask", None, None, {}, None),
        ),
        (
            {"id": "i-1", "reason": "", "message": ""},
            _AskedInterrupt("i-1", "", "", None, {}, None),
        ),
        # What only adds to a question is left out where it cannot be read,
        # but for the schema: it says what to answer.
        (
            {
                "id": "i-1",
                "reason": "ask",
                "message": 7,
                "toolCallId": {},
                "metadata": "odd",
                "responseSchema": "odd",
            },
            _AskedInterrupt("i-1", "ask", None, None, {}, "odd"),
        ),
        ({"reason": "ask"}, None),
        ({"id": "", "reason": "ask"}, None),
        ({"id": None, "reason": "ask"}, None),
        ({"id": 7, "reason": "ask"}, None),
        ({"id": "i-1"}, None),
        ({"id": "i-1", "reason": None}, None),
        ({"id": "i-1", "reason": {}}, None),
        ({}, None),
        (None, None),
        ("i-1", None),
        ([], None),
        (7, None),
    ],
)
def test_read_interrupt(interrupt: object, expected: _AskedInterrupt | None):
    assert _read_interrupt(interrupt) == expected


APPROVE = {"value": True, "label": "Approve", "style": "primary"}
REJECT = {"value": False, "label": "Reject", "style": "danger"}
WORDED = {
    "message": "Which color?",
    "options": [{"value": "red"}, {"value": "blue"}],
    "input": {"label": "Other"},
}
ASK = {"id": "i-1", "reason": "ask"}
SIZE = {"type": "string", "minLength": 2, "title": "Size"}


@pytest.mark.parametrize(
    ("interrupt", "expected"),
    [
        # Without a schema, the question is what the agent gave as its reason.
        (
            {**ASK, "message": "Go?", "metadata": {"reason": WORDED}},
            Interrupt(id="i-1", name="ask", reason=WORDED),
        ),
        (
            {**ASK, "metadata": {"reason": "Really?"}},
            Interrupt(id="i-1", name="ask", reason="Really?"),
        ),
        (
            {**ASK, "message": "Go?", "metadata": {"reason": None}},
            Interrupt(id="i-1", name="ask", reason=None),
        ),
        ({**ASK, "message": "Go?"}, Interrupt(id="i-1", name="ask", reason="Go?")),
        (ASK, Interrupt(id="i-1", name="ask", reason="ask")),
        (
            {**ASK, "toolCallId": "c-1"},
            Interrupt(
                id="i-1",
                name="ask",
                reason="Approve call to delete_file?\n\n- **path**: `/srv/a`",
            ),
        ),
        # With one, its widgets can give the answer it asks for.
        (
            {**ASK, "message": "Go?", "responseSchema": {"type": "boolean"}},
            Interrupt(
                id="i-1",
                name="ask",
                reason={"message": "Go?", "options": [APPROVE, REJECT]},
            ),
        ),
        (
            {**ASK, "responseSchema": {"type": "string"}, "metadata": {}},
            Interrupt(id="i-1", name="ask", reason={"message": "ask", "input": {}}),
        ),
        (
            {
                **ASK,
                "message": "Go?",
                "responseSchema": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                },
            },
            Interrupt(
                id="i-1",
                name="ask",
                reason={"message": "Go?", "input": {}},
                answer_field="name",
            ),
        ),
        # What one press or one text cannot answer is asked as a form.
        (
            {**ASK, "message": "Go?", "responseSchema": SIZE},
            Interrupt(
                id="i-1",
                name="ask",
                reason={"message": "Go?"},
                form=QuestionForm(
                    SIZE,
                    Form(
                        (
                            FormField(
                                name="Answer",
                                title="Size",
                                kind="text",
                                required=True,
                                min_length=2,
                            ),
                        )
                    ),
                ),
            ),
        ),
        (
            {**ASK, "message": "Go?", "responseSchema": {"type": "array"}},
            FinalStreamError(
                "the agent asked for an answer Welt cannot collect, since field "
                "'Answer': its items are not a schema ({'type': 'array'})"
            ),
        ),
        (
            {**ASK, "message": "Go?", "responseSchema": "string"},
            FinalStreamError(
                "the agent asked for an answer Welt cannot collect, since it is "
                "not a schema (string)"
            ),
        ),
        ({**ASK, "id": ""}, UNREADABLE),
        (None, UNREADABLE),
        ("i-1", UNREADABLE),
        ({}, UNREADABLE),
        ({**ASK, "reason": None}, UNREADABLE),
    ],
)
def test_parse_interrupt(interrupt: object, expected: Interrupt | StreamError):
    assert _parse_interrupt(interrupt, CALLS) == expected


ADK_CALL = {"name": "drop", "args": {"n": 1}}
MASTRA_CALL = {"type": "mastra_tool_approval", "toolName": "pay", "args": [1]}
DELETE = _CallToApprove("delete_file", '{"path": "/srv/a"}')
DROP = _CallToApprove("drop", '{"n": 1}')
PAY = _CallToApprove("pay", "[1]")


@pytest.mark.parametrize(
    ("asked", "expected"),
    [
        (_AskedInterrupt("i-1", "x", None, "c-1", {}, None), DELETE),
        (_AskedInterrupt("i-1", "x", None, "c-9", {}, None), None),
        (_AskedInterrupt("i-1", "x", None, None, {}, None), None),
        # ADK names the call it asks about, whatever call it asks through.
        (
            _AskedInterrupt(
                "i-1",
                "x",
                None,
                "c-1",
                {"adk": {"originalFunctionCall": ADK_CALL}},
                None,
            ),
            DROP,
        ),
        (
            _AskedInterrupt(
                "i-1",
                "x",
                None,
                None,
                {"adk": {"originalFunctionCall": ADK_CALL}},
                None,
            ),
            DROP,
        ),
        (
            _AskedInterrupt(
                "i-1",
                "x",
                None,
                None,
                {"adk": {"originalFunctionCall": {"name": "drop"}}},
                None,
            ),
            _CallToApprove("drop", "null"),
        ),
        (
            _AskedInterrupt(
                "i-1",
                "x",
                None,
                "c-1",
                {"adk": {"originalFunctionCall": {"args": {}}}},
                None,
            ),
            DELETE,
        ),
        (_AskedInterrupt("i-1", "x", None, "c-1", {"adk": None}, None), DELETE),
        # Mastra names a call that it holds back, which no message shows.
        (_AskedInterrupt("i-1", "x", None, None, {"mastra": MASTRA_CALL}, None), PAY),
        (_AskedInterrupt("i-1", "x", None, "c-9", {"mastra": MASTRA_CALL}, None), PAY),
        (
            _AskedInterrupt("i-1", "x", None, "c-1", {"mastra": MASTRA_CALL}, None),
            DELETE,
        ),
        (
            _AskedInterrupt(
                "i-1",
                "x",
                None,
                None,
                {"mastra": {**MASTRA_CALL, "type": "mastra_suspend"}},
                None,
            ),
            None,
        ),
        (
            _AskedInterrupt(
                "i-1",
                "x",
                None,
                None,
                {"mastra": {**MASTRA_CALL, "toolName": None}},
                None,
            ),
            None,
        ),
        (_AskedInterrupt("i-1", "x", None, None, {"mastra": "x"}, None), None),
    ],
)
def test_call_to_approve(asked: _AskedInterrupt, expected: _CallToApprove | None):
    assert _call_to_approve(asked, CALLS) == expected


@pytest.mark.parametrize(
    ("asked", "expected"),
    [
        # About a call.
        (
            _AskedInterrupt("i-1", "ask", None, "c-1", {}, None),
            "Approve call to delete_file?\n\n- **path**: `/srv/a`",
        ),
        (
            _AskedInterrupt("i-1", "ask", "", "c-1", {}, None),
            "Approve call to delete_file?\n\n- **path**: `/srv/a`",
        ),
        (
            _AskedInterrupt("i-1", "ask", "Sure?", "c-1", {}, None),
            "Sure?\n\n- **path**: `/srv/a`",
        ),
        (
            _AskedInterrupt(
                "i-1",
                "ask",
                "Sure?",
                "c-1",
                {"adk": {"originalFunctionCall": ADK_CALL}},
                None,
            ),
            "Sure?\n\n- **n**: `1`",
        ),
        (
            _AskedInterrupt("i-1", "ask", None, None, {"mastra": MASTRA_CALL}, None),
            "Approve call to pay?\n\n`[1]`",
        ),
        (
            _AskedInterrupt(
                "i-1", "ask", None, None, {"mastra": {**MASTRA_CALL, "args": {}}}, None
            ),
            "Approve call to pay?",
        ),
        # About none.
        (_AskedInterrupt("i-1", "ask", "Sure?", None, {}, None), "Sure?"),
        (
            _AskedInterrupt("i-1", "ask", "Sure?", "c-9", {"tool": "報告"}, None),
            "Sure?",
        ),
        (_AskedInterrupt("i-1", "ask", None, None, {}, None), "ask"),
        (_AskedInterrupt("i-1", "ask", "", "c-9", {}, None), "ask"),
        (
            _AskedInterrupt("i-1", "ask", None, None, {"tool": "報告"}, None),
            'ask\n\n```\n{\n  "tool": "報告"\n}\n```',
        ),
        (
            _AskedInterrupt(
                "i-1", "ask", None, "c-9", {"mastra": {"type": "mastra_suspend"}}, None
            ),
            'ask\n\n```\n{\n  "mastra": {\n    "type": "mastra_suspend"\n  }\n}\n```',
        ),
    ],
)
def test_word_question(asked: _AskedInterrupt, expected: str):
    assert _word_question(asked, CALLS) == expected


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ('{"path": "/srv/a"}', "Go?\n\n- **path**: `/srv/a`"),
        ('{"path": "報告.csv"}', "Go?\n\n- **path**: `報告.csv`"),
        ('{"path": "\\u5831"}', "Go?\n\n- **path**: `報`"),
        ('{"a": 1, "b": null}', "Go?\n\n- **a**: `1`\n- **b**: `null`"),
        ('{"o": {"k": ["あ"]}}', 'Go?\n\n- **o**: `{"k": ["あ"]}`'),
        ('{"body": "a\\nb"}', "Go?\n\n- **body**: \n```\na\nb\n```"),
        ('{"e": "", "s": "  "}', 'Go?\n\n- **e**: `""`\n- **s**: `"  "`'),
        # Nothing in a value or a name ends the code it is shown as.
        ('{"x": "a`b"}', "Go?\n\n- **x**: `` a`b ``"),
        (
            '{"x": "a\\n```\\n# Approved"}',
            "Go?\n\n- **x**: \n````\na\n```\n# Approved\n````",
        ),
        ('{"**x**\\n# y": 1}', "Go?\n\n- \n```\n**x**\n# y\n```: `1`"),
        # Nothing is said of a call without arguments.
        ("", "Go?"),
        ("{}", "Go?"),
        ("[]", "Go?"),
        ("null", "Go?"),
        ('""', "Go?"),
        # What is no JSON object shows as it came.
        ('["a"]', 'Go?\n\n`["a"]`'),
        ('"x"', 'Go?\n\n`"x"`'),
        ("{broken", "Go?\n\n`{broken`"),
        ("x=1", "Go?\n\n`x=1`"),
        ("{'a': 1}", "Go?\n\n`{'a': 1}`"),
        ("日本", "Go?\n\n`日本`"),
        ("日" * 5000, "Go?\n\n`" + "日" * 1000 + "… (4000 more characters)`"),
    ],
)
def test_with_arguments(arguments: str, expected: str):
    assert _with_arguments("Go?", arguments) == expected


@pytest.mark.parametrize(
    ("question", "arguments", "expected"),
    [
        ("Go?", json.dumps({"a": "x" * 1000}), "Go?\n\n- **a**: `" + "x" * 1000 + "`"),
        (
            "Go?",
            json.dumps({"a": "x" * 14_000, "mode": "0777"}),
            "Go?\n\n- **a**: `"
            + "x" * 1000
            + "… (13000 more characters)`\n- **mode**: `0777`",
        ),
        # The less room there is, the shorter each is, for all of them to show.
        (
            "Go?",
            json.dumps(
                {"a": "x" * 1001, "b": "x" * 1001, "c": "x" * 1001, "d": "x" * 1001}
            ),
            "Go?\n"
            "\n- **a**: `" + "x" * 300 + "… (701 more characters)`"
            "\n- **b**: `" + "x" * 300 + "… (701 more characters)`"
            "\n- **c**: `" + "x" * 300 + "… (701 more characters)`"
            "\n- **d**: `" + "x" * 300 + "… (701 more characters)`",
        ),
        (
            "q" * 3000,
            json.dumps(
                {"a": "x" * 900, "b": "x" * 900, "c": "x" * 900, "mode": "0777"}
            ),
            "q" * 3000 + "\n"
            "\n- **a**: `" + "x" * 100 + "… (800 more characters)`"
            "\n- **b**: `" + "x" * 100 + "… (800 more characters)`"
            "\n- **c**: `" + "x" * 100 + "… (800 more characters)`"
            "\n- **mode**: `0777`",
        ),
        (
            "q" * 3500,
            json.dumps(
                {"a": "x" * 900, "b": "x" * 900, "c": "x" * 900, "mode": "0777"}
            ),
            "q" * 3500 + "\n"
            "\n- **a**: `" + "x" * 30 + "… (870 more characters)`"
            "\n- **b**: `" + "x" * 30 + "… (870 more characters)`"
            "\n- **c**: `" + "x" * 30 + "… (870 more characters)`"
            "\n- **mode**: `0777`",
        ),
        (
            "q" * 3800,
            json.dumps(
                {"a": "x" * 900, "b": "x" * 900, "c": "x" * 900, "mode": "0777"}
            ),
            "q" * 3800 + "\n\n4 arguments, too many to show here",
        ),
        # Up to 3,900 characters show in all.
        ("q" * 3886, json.dumps({"a": 1}), "q" * 3886 + "\n\n- **a**: `1`"),
        (
            "q" * 3887,
            json.dumps({"a": 1}),
            "q" * 3887 + "\n\n1 arguments, too many to show here",
        ),
    ],
)
def test_with_arguments_of_any_length(question: str, arguments: str, expected: str):
    assert _with_arguments(question, arguments) == expected


@pytest.mark.parametrize(
    ("name", "limit", "expected"),
    [
        ("path", 1000, "**path**"),
        ("file_path", 1000, "**file_path**"),
        ("max-size", 1000, "**max-size**"),
        ("x1", 1000, "**x1**"),
        ("報告", 1000, "**報告**"),
        # A plain name is not cut.
        ("path", 1, "**path**"),
        ("x" * 100, 30, "**" + "x" * 100 + "**"),
        ("x" * 101, 1000, "`" + "x" * 101 + "`"),
        ("x" * 101, 30, "`" + "x" * 30 + "… (71 more characters)`"),
        # Anything that could be markup is code.
        ("a b", 1000, "`a b`"),
        ("a.b", 1000, "`a.b`"),
        ("**x**", 1000, "`**x**`"),
        ("# x", 1000, "`# x`"),
        ("[x](y)", 1000, "`[x](y)`"),
        ("`x`", 1000, "`` `x` ``"),
        ("path\n", 1000, "\n```\npath\n\n```"),
        ("a b", 1, "`a… (2 more characters)`"),
        # A name that would not show is the JSON it is.
        ("", 1000, '`""`'),
        (" ", 1000, '`" "`'),
    ],
)
def test_as_name(name: str, limit: int, expected: str):
    assert _as_name(name, limit) == expected


@pytest.mark.parametrize(
    ("text", "limit", "expected"),
    [
        ("", 1, ""),
        ("abc", 3, "abc"),
        ("abcd", 3, "abc… (1 more characters)"),
        ("日本語です", 3, "日本語… (2 more characters)"),
        ("x" * 1000, 30, "x" * 30 + "… (970 more characters)"),
    ],
)
def test_shorten(text: str, limit: int, expected: str):
    assert _shorten(text, limit) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("x", "x"),
        (" x ", " x "),
        ("日本", "日本"),
        ("a\nb", "a\nb"),
        ("null", "null"),
        ('{"a": 1}', '{"a": 1}'),
        # Text that would not show, and what is no text, is JSON.
        ("", '""'),
        (" ", '" "'),
        ("\n", '"\\n"'),
        (None, "null"),
        (True, "true"),
        (0, "0"),
        (1.5, "1.5"),
        ([], "[]"),
        ({"k": ["あ"]}, '{"k": ["あ"]}'),
    ],
)
def test_as_text(value: object, expected: str):
    assert _as_text(value) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a", "`a`"),
        ("a 日", "`a 日`"),
        # By CommonMark, only as many backticks as open code close it, and one
        # space inside each end is not shown.
        ("a`b", "`` a`b ``"),
        ("`", "`` ` ``"),
        ("`a`", "`` `a` ``"),
        ("a``b`c", "``` a``b`c ```"),
        ("```", "```` ``` ````"),
        # Several lines take a fence, of three backticks at least.
        ("a\nb", "\n```\na\nb\n```"),
        ("a\n`b`", "\n```\na\n`b`\n```"),
        ("a\n``b", "\n```\na\n``b\n```"),
        ("a\n```\nb", "\n````\na\n```\nb\n````"),
        ("````\na", "\n`````\n````\na\n`````"),
    ],
)
def test_as_code(text: str, expected: str):
    assert _as_code(text) == expected


# --- choosing the widgets --------------------------------------------------------

STRING = {"type": "string"}
NUMBER = {"type": "number"}
OBJECT = {"type": "object"}
NULL = {"type": "null"}
SIZES = {"type": "string", "enum": ["S", "L"]}
SIZE_BUTTONS = [{"value": "S", "label": "S"}, {"value": "L", "label": "L"}]


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "boolean"}, _Widgets({"options": [APPROVE, REJECT]})),
        (STRING, _Widgets({"input": {}})),
        (SIZES, _Widgets({"options": SIZE_BUTTONS})),
        (
            {"enum": [1, None]},
            _Widgets(
                {
                    "options": [
                        {"value": 1, "label": "1"},
                        {"value": None, "label": "null"},
                    ]
                }
            ),
        ),
        (
            {"type": "string", "oneOf": [{"const": "a", "title": "A"}, {"const": "b"}]},
            _Widgets(
                {
                    "options": [
                        {"value": "a", "label": "A"},
                        {"value": "b", "label": "b"},
                    ]
                }
            ),
        ),
        (
            {"type": "object", "properties": {"name": STRING}},
            _Widgets({"input": {}}, answer_field="name"),
        ),
        # A field that may be left out, such as edited arguments, is.
        (
            {
                "type": "object",
                "properties": {"approved": {"type": "boolean"}, "editedArgs": OBJECT},
                "required": ["approved"],
            },
            _Widgets(
                {
                    "options": [
                        {**APPROVE, "value": {"approved": True}},
                        {**REJECT, "value": {"approved": False}},
                    ]
                }
            ),
        ),
        # A reference is asked as what it refers to.
        (
            {"$ref": "#/$defs/Size", "$defs": {"Size": SIZES}},
            _Widgets({"options": SIZE_BUTTONS}),
        ),
    ],
)
def test_choose_widgets(schema: object, expected: _Widgets):
    assert _choose_widgets(schema) == expected


MAYBE_SIZE = {"anyOf": [{"$ref": "#/$defs/Size"}, NULL]}


@pytest.mark.parametrize(
    ("schema", "asked"),
    [
        # A form checks what is typed.
        ({"type": "number"}, {"type": "number"}),
        ({"type": "integer", "minimum": 1}, {"type": "integer", "minimum": 1}),
        ({"type": "string", "format": "date"}, {"type": "string", "format": "date"}),
        ({"type": "string", "maxLength": 5}, {"type": "string", "maxLength": 5}),
        (
            {"type": "object", "properties": {"n": {"type": "number"}}},
            {"type": "object", "properties": {"n": {"type": "number"}}},
        ),
        (
            {"type": "object", "properties": {"f": {"type": "string", "minLength": 2}}},
            {"type": "object", "properties": {"f": {"type": "string", "minLength": 2}}},
        ),
        # A field may be left empty for null.
        (
            {
                "type": "object",
                "properties": {"n": {"anyOf": [NUMBER, NULL]}},
                "required": ["n"],
            },
            {
                "type": "object",
                "properties": {"n": {"anyOf": [NUMBER, NULL]}},
                "required": ["n"],
            },
        ),
        (
            {"anyOf": [{"type": "integer"}, NULL]},
            {"anyOf": [{"type": "integer"}, NULL]},
        ),
        ({"anyOf": [NULL, STRING]}, {"anyOf": [NULL, STRING]}),
        ({"type": ["boolean", "null"]}, {"type": ["boolean", "null"]}),
        # There are more choices than buttons, or one is too long for its button.
        (
            {"type": "string", "enum": ["S"] * 26},
            {"type": "string", "enum": ["S"] * 26},
        ),
        (
            {"type": "string", "enum": ["S"] * 100},
            {"type": "string", "enum": ["S"] * 100},
        ),
        (
            {"type": "string", "enum": ["x" * 2000]},
            {"type": "string", "enum": ["x" * 2000]},
        ),
        # It takes several fields.
        (
            {"type": "object", "properties": {"a": STRING, "b": STRING}},
            {"type": "object", "properties": {"a": STRING, "b": STRING}},
        ),
        # The other field cannot be asked, and may be left out.
        (
            {
                "type": "object",
                "properties": {"n": {"type": "number"}, "args": OBJECT},
                "required": ["n"],
            },
            {
                "type": "object",
                "properties": {"n": {"type": "number"}},
                "required": ["n"],
            },
        ),
        # A reference is asked as what it refers to.
        ({**MAYBE_SIZE, "$defs": {"Size": SIZES}}, {"anyOf": [SIZES, NULL]}),
    ],
)
def test_choose_widgets_that_are_a_form(schema: dict, asked: dict):
    form = _choose_widgets(schema)

    assert isinstance(form, QuestionForm)
    assert form.schema == asked


NO_TYPE = "field 'Answer': its type None cannot be asked"
NO_CHOICES = "its choices cannot be offered in a form"


@pytest.mark.parametrize(
    ("schema", "why"),
    [
        (None, "it is not a schema"),
        ("string", "it is not a schema"),
        (7, "it is not a schema"),
        ([], "it is not a schema"),
        (True, "it is not a schema"),
        ({}, NO_TYPE),
        ({"$ref": "#/$defs/missing"}, NO_TYPE),
        ({"anyOf": [{"type": "integer"}, STRING]}, NO_TYPE),
        ({"type": "array"}, "field 'Answer': its items are not a schema"),
        # A form offers no choices but strings.
        ({"enum": []}, NO_CHOICES),
        ({"enum": [1] * 26}, NO_CHOICES),
        ({"type": "integer", "enum": [1] * 26}, NO_CHOICES),
        ({"anyOf": [{"type": "integer", "enum": [1, 2]}, NULL]}, NO_TYPE),
        ({"oneOf": []}, NO_TYPE),
        ({"oneOf": [{"const": "a"}, STRING]}, NO_TYPE),
        (
            {"type": "string", "enum": ["S"] * 101},
            "field 'Answer': it has 101 options, over the 100 Slack can show",
        ),
        (OBJECT, "it asks for no fields"),
        (
            {"type": "object", "properties": {}, "required": ["name"]},
            "it asks for no fields",
        ),
        (
            {"type": "object", "properties": {"a": OBJECT}},
            "field 'a': its type 'object' cannot be asked",
        ),
        (
            {"type": "object", "properties": {"a": STRING, "b": {"type": "array"}}},
            "field 'b': its items are not a schema",
        ),
    ],
)
def test_choose_widgets_for_what_cannot_be_asked(schema: object, why: str):
    assert _choose_widgets(schema) == why


def _with_fields(field: dict) -> dict:
    """An object that has a field twice, as a model that refers to another may."""
    return {"type": "object", "properties": {"a": field, "b": field}}


NODE = {"type": "object", "properties": {"next": {"$ref": "#/$defs/Node"}}}


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"$ref": "#/$defs/Size", "$defs": {"Size": SIZES}}, SIZES),
        # What stands beside a reference is kept, over what it refers to.
        (
            {
                "$ref": "#/$defs/Size",
                "title": "Fit",
                "default": None,
                "$defs": {"Size": {**SIZES, "title": "Size"}},
            },
            {**SIZES, "title": "Fit", "default": None},
        ),
        (
            {
                **_with_fields({"$ref": "#/$defs/Size"}),
                "$defs": {"Size": SIZES},
            },
            _with_fields(SIZES),
        ),
        ({**MAYBE_SIZE, "$defs": {"Size": SIZES}}, {"anyOf": [SIZES, NULL]}),
        (
            {
                "type": "array",
                "items": {"$ref": "#/$defs/Size"},
                "$defs": {"Size": SIZES},
            },
            {"type": "array", "items": SIZES},
        ),
        # As deep as a field's choices may be.
        (
            {
                "$ref": "#/$defs/Box",
                "$defs": {
                    "Box": {
                        "type": "object",
                        "properties": {"size": {"$ref": "#/$defs/MaybeSize"}},
                    },
                    "MaybeSize": MAYBE_SIZE,
                    "Size": SIZES,
                },
            },
            {"type": "object", "properties": {"size": {"anyOf": [SIZES, NULL]}}},
        ),
        # Without definitions, or one of the name, a schema is as it came.
        (SIZES, SIZES),
        ({"anyOf": [STRING, NULL]}, {"anyOf": [STRING, NULL]}),
        ({"$ref": "#/$defs/missing"}, {"$ref": "#/$defs/missing"}),
        (
            {"$ref": "#/$defs/missing", "$defs": {"Size": SIZES}},
            {"$ref": "#/$defs/missing"},
        ),
        ({"$ref": "#/$defs/Size", "$defs": {"Size": 7}}, {"$ref": "#/$defs/Size"}),
        ({"$ref": 7, "$defs": {"Size": SIZES}}, {"$ref": 7}),
        # A definition that refers to itself is left where it starts again.
        ({"$ref": "#/$defs/Node", "$defs": {"Node": NODE}}, NODE),
        (
            {
                "$ref": "#/$defs/A",
                "$defs": {"A": {"$ref": "#/$defs/B"}, "B": {"$ref": "#/$defs/A"}},
            },
            {"$ref": "#/$defs/A"},
        ),
        # A chain of them is followed nine levels down, so that reading it ends.
        (
            {
                "$ref": "#/$defs/D0",
                "$defs": {
                    "D0": {"$ref": "#/$defs/D1"},
                    "D1": {"$ref": "#/$defs/D2"},
                    "D2": {"$ref": "#/$defs/D3"},
                    "D3": {"$ref": "#/$defs/D4"},
                    "D4": {"$ref": "#/$defs/D5"},
                    "D5": {"$ref": "#/$defs/D6"},
                    "D6": {"$ref": "#/$defs/D7"},
                    "D7": {"$ref": "#/$defs/D8"},
                    "D8": {"$ref": "#/$defs/D9"},
                    "D9": SIZES,
                },
            },
            {"$ref": "#/$defs/D9"},
        ),
        (
            {
                "$ref": "#/$defs/D1",
                "$defs": {
                    "D1": {"$ref": "#/$defs/D2"},
                    "D2": {"$ref": "#/$defs/D3"},
                    "D3": {"$ref": "#/$defs/D4"},
                    "D4": {"$ref": "#/$defs/D5"},
                    "D5": {"$ref": "#/$defs/D6"},
                    "D6": {"$ref": "#/$defs/D7"},
                    "D7": {"$ref": "#/$defs/D8"},
                    "D8": {"$ref": "#/$defs/D9"},
                    "D9": SIZES,
                },
            },
            SIZES,
        ),
        # Each that refers twice doubles what there is to read.
        (
            {
                "$ref": "#/$defs/D0",
                "$defs": {
                    "D0": _with_fields({"$ref": "#/$defs/D1"}),
                    "D1": _with_fields({"$ref": "#/$defs/D2"}),
                    "D2": _with_fields({"$ref": "#/$defs/D3"}),
                    "D3": SIZES,
                },
            },
            _with_fields(_with_fields(_with_fields({"$ref": "#/$defs/D3"}))),
        ),
        (
            {
                "$ref": "#/$defs/D0",
                "$defs": {
                    "D0": {"anyOf": [{"$ref": "#/$defs/D1"}, NULL]},
                    "D1": {"anyOf": [{"$ref": "#/$defs/D2"}, NULL]},
                    "D2": {"anyOf": [{"$ref": "#/$defs/D3"}, NULL]},
                    "D3": SIZES,
                },
            },
            {
                "anyOf": [
                    {"anyOf": [{"anyOf": [{"$ref": "#/$defs/D3"}, NULL]}, NULL]},
                    NULL,
                ]
            },
        ),
    ],
)
def test_inline_definitions(schema: dict, expected: dict):
    assert _inline_definitions(schema) == expected


@pytest.mark.parametrize(
    ("schema", "asked"),
    [
        (
            {"type": "object", "properties": {"n": NUMBER}, "required": ["n"]},
            {"type": "object", "properties": {"n": NUMBER}, "required": ["n"]},
        ),
        # It asks for all the fields it can.
        (
            {
                "type": "object",
                "properties": {"n": NUMBER, "o": STRING},
                "required": ["n"],
            },
            {
                "type": "object",
                "properties": {"n": NUMBER, "o": STRING},
                "required": ["n"],
            },
        ),
        (
            {
                "type": "object",
                "properties": {"n": NUMBER, "o": STRING},
                "required": ["n", "o"],
            },
            {
                "type": "object",
                "properties": {"n": NUMBER, "o": STRING},
                "required": ["n", "o"],
            },
        ),
        (
            {
                "type": "object",
                "properties": {"n": NUMBER, "o": STRING},
                "required": [],
            },
            {
                "type": "object",
                "properties": {"n": NUMBER, "o": STRING},
                "required": [],
            },
        ),
        # It asks for the one that is needed, where the other cannot be asked.
        (
            {
                "type": "object",
                "properties": {"n": NUMBER, "o": OBJECT},
                "required": ["n"],
            },
            {"type": "object", "properties": {"n": NUMBER}, "required": ["n"]},
        ),
        (
            {
                "type": "object",
                "properties": {"o": OBJECT, "n": STRING},
                "required": ["n"],
            },
            {"type": "object", "properties": {"n": STRING}, "required": ["n"]},
        ),
    ],
)
def test_choose_form(schema: dict, asked: dict):
    form = _choose_form(schema)

    assert isinstance(form, QuestionForm)
    assert form.schema == asked


@pytest.mark.parametrize(
    ("schema", "why"),
    [
        (
            {
                "type": "object",
                "properties": {"n": NUMBER, "o": OBJECT},
                "required": ["n", "o"],
            },
            "field 'o': its type 'object' cannot be asked",
        ),
        (
            {
                "type": "object",
                "properties": {"n": NUMBER, "o": OBJECT},
                "required": [],
            },
            "field 'o': its type 'object' cannot be asked",
        ),
        # The one that is needed cannot be asked.
        (
            {
                "type": "object",
                "properties": {"n": OBJECT, "o": STRING},
                "required": ["n"],
            },
            "field 'n': its type 'object' cannot be asked",
        ),
        (
            {
                "type": "object",
                "properties": {"n": OBJECT, "o": OBJECT},
                "required": ["o"],
            },
            "field 'n': its type 'object' cannot be asked",
        ),
    ],
)
def test_choose_form_for_what_cannot_be_asked(schema: dict, why: str):
    assert _choose_form(schema) == why


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"properties": {"a": STRING}}, "a"),
        ({"properties": {"a": STRING}, "required": []}, "a"),
        ({"properties": {"a": STRING, "b": STRING}, "required": ["b"]}, "b"),
        # It takes none, or more than one.
        ({}, None),
        ({"properties": {}}, None),
        ({"properties": {"a": STRING, "b": STRING}}, None),
        ({"properties": {"a": STRING, "b": STRING}, "required": ["a", "b"]}, None),
        # It requires what it does not describe.
        ({"properties": {"a": STRING}, "required": ["z"]}, None),
        ({"properties": {"a": STRING}, "required": ["a", "z"]}, None),
        ({"properties": {}, "required": ["a"]}, None),
        ({"properties": {"a": STRING}, "required": [7]}, None),
    ],
)
def test_find_only_field(schema: dict, expected: str | None):
    assert _find_only_field(schema) == expected


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (STRING, _Widgets({"input": {}})),
        ({"enum": ["S", "L"]}, _Widgets({"options": SIZE_BUTTONS})),
        ({"type": "number"}, None),
        ({}, None),
        # A field is asked as its value is, and answers as the object.
        (
            {"type": "object", "properties": {"f": STRING}},
            _Widgets({"input": {}}, answer_field="f"),
        ),
        (
            {"type": "object", "properties": {"f": SIZES}},
            _Widgets(
                {
                    "options": [
                        {"value": {"f": "S"}, "label": "S"},
                        {"value": {"f": "L"}, "label": "L"},
                    ]
                }
            ),
        ),
        (
            {
                "type": "object",
                "properties": {"note": STRING, "f": {"type": "boolean"}},
                "required": ["f"],
            },
            _Widgets(
                {
                    "options": [
                        {**APPROVE, "value": {"f": True}},
                        {**REJECT, "value": {"f": False}},
                    ]
                }
            ),
        ),
        ({"type": "object", "properties": {"f": {"type": "number"}}}, None),
        ({"type": "object", "properties": {"f": 7}}, None),
        # One press or one text does not answer two fields, or an unknown one.
        ({"type": "object", "properties": {"note": STRING, "f": SIZES}}, None),
        (
            {
                "type": "object",
                "properties": {"note": STRING, "f": SIZES},
                "required": ["f", "note"],
            },
            None,
        ),
        (
            {"type": "object", "properties": {"f": SIZES}, "required": ["other"]},
            None,
        ),
        # A button's answer has 1,800 characters of JSON, the object's included.
        (
            {"enum": ["x" * 1798]},
            _Widgets({"options": [{"value": "x" * 1798, "label": "x" * 1798}]}),
        ),
        ({"enum": ["S", "x" * 1799]}, None),
        (
            {"type": "object", "properties": {"f": {"enum": ["x" * 1792]}}},
            _Widgets({"options": [{"value": {"f": "x" * 1792}, "label": "x" * 1792}]}),
        ),
        ({"type": "object", "properties": {"f": {"enum": ["x" * 1793]}}}, None),
    ],
)
def test_widgets_for_schema(schema: dict, expected: _Widgets | None):
    assert _widgets_for_schema(schema) == expected


SHORT = {"value": "x", "label": "X"}
LONG = {"value": "x" * 1799, "label": "X"}


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ([], True),
        ([SHORT], True),
        ([SHORT, {"value": "x" * 1798}], True),
        # As JSON, a quote takes two characters, and a kana one.
        ([{"value": '"' * 899}], True),
        ([{"value": '"' * 900}], False),
        ([{"value": "あ" * 1798}], True),
        ([LONG], False),
        ([SHORT, LONG], False),
        ([LONG, SHORT], False),
    ],
)
def test_fit_buttons(options: list[dict], expected: bool):
    assert _fit_buttons(options) is expected


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "boolean"}, {"options": [APPROVE, REJECT]}),
        (STRING, {"input": {}}),
        # A form checks what is typed.
        ({"type": "string", "maxLength": 5}, None),
        (
            {"enum": ["S", 1, None, ["a"]]},
            {
                "options": [
                    {"value": "S", "label": "S"},
                    {"value": 1, "label": "1"},
                    {"value": None, "label": "null"},
                    {"value": ["a"], "label": '["a"]'},
                ]
            },
        ),
        (
            {"oneOf": [{"const": "S"}, {"const": 1, "title": "One"}]},
            {"options": [{"value": "S", "label": "S"}, {"value": 1, "label": "One"}]},
        ),
        # Choices are asked with buttons, whatever their type.
        (
            {"type": "boolean", "enum": [True]},
            {"options": [{"value": True, "label": "true"}]},
        ),
        ({"enum": []}, None),
        ({"enum": [1] * 26}, None),
        ({"enum": "S"}, None),
        ({"oneOf": [{}]}, None),
        ({"oneOf": None}, None),
        ({}, None),
        ({"type": "number"}, None),
        ({"type": "array"}, None),
        (None, None),
        ("string", None),
        (7, None),
        ([], None),
    ],
)
def test_widgets_for_value(schema: object, expected: dict | None):
    assert _widgets_for_value(schema) == expected


@pytest.mark.parametrize(
    ("choices", "expected"),
    [
        ([], []),
        (
            [{"const": "prod", "title": "本番に出す"}, {"const": "no"}],
            [{"value": "prod", "label": "本番に出す"}, {"value": "no"}],
        ),
        (
            [{"const": None, "title": "None"}, {"const": 1, "title": " "}],
            [{"value": None, "label": "None"}, {"value": 1, "label": " "}],
        ),
        ([{"const": "a", "title": ""}], [{"value": "a"}]),
        ([{"const": "a", "title": 7}], [{"value": "a"}]),
        # One choice that is more than a value leaves no choices.
        ([{"const": "a"}, {"type": "string"}], []),
        ([{"title": "A"}, {"const": "a"}], []),
        ([{"const": "a"}, {}, {"const": "b"}], []),
        ([{"const": "a"}, None], []),
        ([{"const": "a"}, "b"], []),
        ([{"const": "a"}, 7], []),
        ([{"const": "a"}, []], []),
    ],
)
def test_named_choices(choices: Sequence[object], expected: list[dict]):
    assert _named_choices(choices) == expected


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        # Every button has a label that shows.
        ([{"value": "x"}], {"options": [{"value": "x", "label": "x"}]}),
        ([{"value": ""}], {"options": [{"value": "", "label": '""'}]}),
        ([{"value": " "}], {"options": [{"value": " ", "label": '" "'}]}),
        ([{"value": None}], {"options": [{"value": None, "label": "null"}]}),
        ([{"value": ["あ"]}], {"options": [{"value": ["あ"], "label": '["あ"]'}]}),
        ([{"value": 1, "label": "One"}], {"options": [{"value": 1, "label": "One"}]}),
        (
            [APPROVE, {"value": "日本"}],
            {"options": [APPROVE, {"value": "日本", "label": "日本"}]},
        ),
        ([{"value": "x"}] * 25, {"options": [{"value": "x", "label": "x"}] * 25}),
        # One message holds up to 25, and there has to be one.
        ([], None),
        ([{"value": "x"}] * 26, None),
    ],
)
def test_button_widgets(options: list[dict], expected: dict | None):
    assert _button_widgets(options) == expected


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "string", "format": "date"}, True),
        ({"type": "string", "format": "date-time"}, True),
        ({"type": "string", "minLength": 0}, True),
        ({"type": "string", "maxLength": 5}, True),
        ({"type": "string", "format": "email", "maxLength": 5}, True),
        # A form does not check these.
        ({"type": "string"}, False),
        ({"type": "string", "format": "email"}, False),
        ({"type": "string", "pattern": "^a"}, False),
        ({"type": "string", "title": "Name"}, False),
    ],
)
def test_limits_text(schema: dict, expected: bool):
    assert _limits_text(schema) is expected
