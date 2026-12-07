"""Tests for the AG-UI dialect: the run Welt asks for and the events it reads.

The event bodies are ones ag-ui-strands 1.1.0 sent.
"""

from __future__ import annotations

import json
from copy import deepcopy
from itertools import product

import pytest
from cobito import (
    CONVERSE_FORMATS,
    FileOutput,
    TextDelta,
    Thinking,
    ToolResult,
    ToolUse,
)

from app.agui_logic import (
    AguiRunReader,
    build_run_input,
    build_thread_id,
    parse_agui_event,
)
from app.converse_logic import (
    Message,
    build_document_block,
    build_image_block,
    build_video_block,
)
from app.interrupt_logic import build_interrupt_blocks, parse_action_answer
from app.stream_logic import (
    CANCELLED,
    FinalStreamError,
    HeldMessages,
    Interrupt,
    RunStopped,
    StreamError,
)


def test_every_turn_runs_on_a_thread_of_its_own():
    threads = {
        build_thread_id(session, turn_id=turn)
        for session, turn in product(("s-1", "s-2"), ("t-1", "t-2"))
    }
    assert len(threads) == 4


def test_a_run_carries_the_conversation_in_order():
    messages: list[Message] = [
        {"role": "assistant", "content": [{"text": "**Report**"}]},
        {"role": "user", "content": [{"text": "@alice: hi"}]},
    ]
    before = deepcopy(messages)

    body = build_run_input(
        messages, thread_id="thread", run_id="run", message_id_prefix="m"
    )

    assert body == {
        "threadId": "thread",
        "runId": "run",
        "protocolVersion": "1.0",
        "state": {},
        "messages": [
            {"id": "m-0", "role": "assistant", "content": "**Report**"},
            {"id": "m-1", "role": "user", "content": "@alice: hi"},
        ],
        "tools": [],
        "context": [],
        "forwardedProps": {},
    }
    assert messages == before


def test_a_resuming_run_answers_every_question():
    answers = {"i-1": {"approved": False}, "i-2": "blue", "i-3": None}

    body = build_run_input(
        [], thread_id="t", run_id="r", message_id_prefix="m", answers=answers
    )

    assert body["resume"] == [
        {"interruptId": "i-1", "status": "resolved", "payload": {"approved": False}},
        {"interruptId": "i-2", "status": "resolved", "payload": "blue"},
        {"interruptId": "i-3", "status": "resolved", "payload": None},
    ]


def test_a_cancelled_question_is_resumed_as_cancelled():
    answers = {"i-1": CANCELLED, "i-2": {"name": "Ann"}}

    body = build_run_input(
        [], thread_id="t", run_id="r", message_id_prefix="m", answers=answers
    )

    assert body["resume"] == [
        {"interruptId": "i-1", "status": "cancelled"},
        {"interruptId": "i-2", "status": "resolved", "payload": {"name": "Ann"}},
    ]


@pytest.mark.parametrize("file_format", CONVERSE_FORMATS)
def test_a_file_travels_as_the_part_of_its_kind(file_format: str):
    kind, mime_types = CONVERSE_FORMATS[file_format]
    block = {
        "image": build_image_block(image_format=file_format, data_base64="aW1n"),
        "video": build_video_block(video_format=file_format, data_base64="aW1n"),
        "document": build_document_block(
            document_format=file_format, name="Q3 sales", data_base64="aW1n"
        ),
    }[kind]

    body = build_run_input(
        [{"role": "user", "content": [{"text": "@alice: look"}, block]}],
        thread_id="t",
        run_id="r",
        message_id_prefix="m",
    )

    text, part = body["messages"][0]["content"]
    assert text == {"type": "text", "text": "@alice: look"}
    assert part["type"] == kind
    assert part["source"] == {
        "type": "data",
        "value": "aW1n",
        "mimeType": mime_types[0],
    }
    assert part.get("metadata") == (
        {"filename": "Q3 sales"} if kind == "document" else None
    )


@pytest.mark.parametrize(
    "event, expected",
    [
        ({"type": "TEXT_MESSAGE_CONTENT", "delta": "hi"}, [TextDelta(text="hi")]),
        ({"type": "TEXT_MESSAGE_CHUNK", "delta": "hi"}, [TextDelta(text="hi")]),
        ({"type": "TEXT_MESSAGE_CHUNK", "messageId": "m"}, []),
        ({"type": "TEXT_MESSAGE_CONTENT", "delta": "hi", "subagentRunId": "c"}, []),
        ({"type": "TEXT_MESSAGE_CHUNK", "delta": "hi", "subagentRunId": "c"}, []),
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
        ({"type": "RUN_FINISHED", "outcome": {"type": "success"}}, []),
        (
            {"type": "RUN_FINISHED", "outcome": {"type": "cancelled"}},
            [RunStopped("the run was cancelled")],
        ),
        ({"type": "RUN_FINISHED"}, []),
        ({"type": "RUN_STARTED"}, []),
        (
            {"type": "REASONING_START", "messageId": "r"},
            [Thinking(thinking_id="r")],
        ),
        ({"type": "REASONING_MESSAGE_CONTENT", "delta": "hmm"}, []),
        ({"type": "REASONING_END", "messageId": "r"}, []),
        ({"type": "SOMETHING_NEW"}, []),
        ({}, []),
    ],
)
def test_events_render(event: dict, expected: list):
    assert parse_agui_event(event) == expected


def _stopped_on(*interrupts: dict) -> list:
    return parse_agui_event(
        {
            "type": "RUN_FINISHED",
            "outcome": {"type": "interrupt", "interrupts": list(interrupts)},
        }
    )


def _answers_offered(question: Interrupt) -> list:
    """What each widget in the thread answers with, a typed answer as 'typed'."""
    answers = []
    for block in build_interrupt_blocks([question]):
        for action in block.get("elements", [block.get("element")]):
            if action is None:
                continue
            if action["type"] == "plain_text_input":
                action = {**action, "value": "typed"}
            parsed = parse_action_answer(action)
            assert parsed is not None
            assert parsed[0] == question.id
            answers.append(parsed[1])
    return answers


@pytest.mark.parametrize(
    "schema, answers",
    [
        (
            {
                "type": "object",
                "properties": {"approved": {"type": "boolean"}},
                "required": ["approved"],
            },
            [{"approved": True}, {"approved": False}],
        ),
        (
            {
                "type": "object",
                "properties": {
                    "approved": {"type": "boolean"},
                    "editedArgs": {"type": "object"},
                },
                "required": ["approved"],
            },
            [{"approved": True}, {"approved": False}],
        ),
        (
            {
                "type": "object",
                "properties": {"size": {"type": "string", "enum": ["S", "L"]}},
            },
            [{"size": "S"}, {"size": "L"}],
        ),
        ({"type": "object", "properties": {"name": {"type": "string"}}}, ["typed"]),
        ({"type": "boolean"}, [True, False]),
        ({"type": "string"}, ["typed"]),
        ({"type": "string", "enum": ["red", "blue"]}, ["red", "blue"]),
        ({"enum": [1, None]}, [1, None]),
        (
            {"type": "string", "oneOf": [{"const": "a", "title": "A"}, {"const": "b"}]},
            ["a", "b"],
        ),
    ],
)
def test_a_question_offers_exactly_the_answers_its_schema_takes(schema, answers):
    [question] = _stopped_on(
        {
            "id": "i-1",
            "reason": "tool_call",
            "message": "Approve call to delete_file?",
            "responseSchema": schema,
        }
    )

    assert isinstance(question, Interrupt)
    assert _answers_offered(question) == answers
    assert build_interrupt_blocks([question])[0]["text"] == (
        "Approve call to delete_file?"
    )


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "number"},
        {"type": "array"},
        {},
        {"enum": []},
        {"oneOf": []},
        {"oneOf": [{"const": "a"}, {"type": "string"}]},
        {"enum": list(range(26))},
        {"type": "object"},
        {"type": "object", "properties": {}, "required": ["name"]},
        {"type": "object", "properties": {"a": {"type": "object"}}},
        {
            "type": "object",
            "properties": {"a": {"type": "string"}, "b": {"type": "array"}},
        },
    ],
)
def test_a_question_neither_widgets_nor_a_form_can_answer_is_an_error(schema: dict):
    [event] = _stopped_on({"id": "i-1", "reason": "x", "responseSchema": schema})

    assert isinstance(event, FinalStreamError)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object", "properties": {"size": {"type": "number"}}},
        {
            "type": "object",
            "properties": {"a": {"type": "string"}, "b": {"type": "string"}},
        },
        {
            "type": "object",
            "properties": {"a": {"type": "boolean"}, "b": {"type": "boolean"}},
            "required": ["a", "b"],
        },
    ],
)
def test_a_question_one_press_or_text_cannot_answer_is_asked_as_a_form(schema: dict):
    [event] = _stopped_on(
        {"id": "i-1", "reason": "x", "message": "Fill in", "responseSchema": schema}
    )

    assert event == Interrupt(
        id="i-1", name="x", reason={"message": "Fill in"}, form_schema=schema
    )


@pytest.mark.parametrize(
    "interrupt, text, answers",
    [
        # ag-ui-strands carries what the tool gave as its reason here.
        (
            {
                "metadata": {
                    "reason": {
                        "message": "Which color?",
                        "options": [{"value": "red"}, {"value": "blue"}],
                        "input": {"label": "Other"},
                    }
                }
            },
            "Which color?",
            ["red", "blue", "typed"],
        ),
        ({"metadata": {"reason": "Deploy?"}}, "Deploy?", [True, False]),
        ({"message": "Deploy?"}, "Deploy?", [True, False]),
        ({"message": "Deploy?", "metadata": {"other": 1}}, "Deploy?", [True, False]),
        ({}, "color", [True, False]),
    ],
)
def test_a_question_without_a_schema_is_read_as_its_reason(interrupt, text, answers):
    [question] = _stopped_on({"id": "i-1", "reason": "color", **interrupt})

    assert isinstance(question, Interrupt)
    assert build_interrupt_blocks([question])[0]["text"] == text
    assert _answers_offered(question) == answers


def test_a_run_that_stopped_on_several_questions_asks_them_all():
    questions = _stopped_on({"id": "i-1", "reason": "a"}, {"id": "i-2", "reason": "b"})

    assert [question.id for question in questions] == ["i-1", "i-2"]


_STOP = {
    "type": "RUN_FINISHED",
    "outcome": {"type": "interrupt", "interrupts": [{"id": "c-1", "reason": "x"}]},
}
_ASKED = {"id": "m-0", "role": "user", "content": "@alice: delete it"}
_CALLED = {
    "id": "a-1",
    "role": "assistant",
    "toolCalls": [
        {"id": "c-1", "function": {"name": "delete_file", "arguments": "{}"}}
    ],
}


def _snapshot(*messages: dict) -> dict:
    return {"type": "MESSAGES_SNAPSHOT", "messages": list(messages)}


def test_a_stopped_run_holds_what_the_thread_does_not_have():
    reader = AguiRunReader(["m-0"])
    thought = {"id": "r-1", "role": "reasoning", "content": "hmm"}

    assert reader(_snapshot(_ASKED)) == []
    assert reader(_snapshot(_ASKED, thought, _CALLED)) == []
    held, question = reader(_STOP)

    assert held == HeldMessages((_CALLED,))
    assert isinstance(question, Interrupt)


def test_a_request_the_thread_never_showed_is_held_too():
    reader = AguiRunReader([])

    reader(_snapshot(_ASKED, _CALLED))

    assert reader(_STOP)[0] == HeldMessages((_ASKED, _CALLED))


def test_nothing_is_held_without_a_question_or_without_anything_new():
    finished = AguiRunReader(["m-0"])
    finished(_snapshot(_ASKED, _CALLED))
    assert finished({"type": "RUN_FINISHED", "outcome": {"type": "success"}}) == []

    for snapshots in ([], [_snapshot(_ASKED)]):
        reader = AguiRunReader(["m-0"])
        for snapshot in snapshots:
            reader(snapshot)
        assert [type(each) for each in reader(_STOP)] == [Interrupt]


def test_held_messages_go_back_after_the_conversation():
    body = build_run_input(
        [{"role": "user", "content": [{"text": "@alice: delete it"}]}],
        thread_id="t",
        run_id="r",
        message_id_prefix="m",
        held=(_CALLED,),
        answers={"c-1": {"approved": True}},
    )

    assert body["messages"] == [_ASKED, _CALLED]


def test_a_reply_is_rendered_once_whether_or_not_it_was_streamed():
    reply = {"id": "a-9", "role": "assistant", "content": "Done."}
    thought = {"id": "r-9", "role": "reasoning", "content": "hmm"}
    finish = {"type": "RUN_FINISHED"}
    streamed = {"type": "TEXT_MESSAGE_CONTENT", "delta": "Done."}
    for events in (
        [_snapshot(_ASKED, reply), finish],
        [_snapshot(_ASKED), _snapshot(_ASKED, reply, thought), finish],
        [streamed, _snapshot(_ASKED, reply), finish],
        [streamed, finish],
    ):
        reader = AguiRunReader(["m-0"])
        rendered = [each for event in events for each in reader(event)]
        assert rendered == [TextDelta(text="Done.")]


def test_a_run_that_said_nothing_renders_nothing():
    # An earlier reply of the agent's is not this run's.
    earlier = {"id": "a-0", "role": "assistant", "content": "Hello."}
    for messages in ([], [earlier, _ASKED], [_ASKED, _CALLED]):
        reader = AguiRunReader(["m-0"])
        reader(_snapshot(*messages))
        assert reader({"type": "RUN_FINISHED"}) == []


def test_a_question_without_a_message_still_says_what_it_is_about():
    approval = {
        "type": "mastra_tool_approval",
        "toolName": "delete_file",
        "args": {"path": "報告.csv"},
        "runId": "run-1",
    }
    asked = "Approve call to delete_file?\n\n- **path**: `報告.csv`"
    for more, text in (
        ({"metadata": {"mastra": approval}}, asked),
        (
            {"metadata": {"mastra": {**approval, "args": {}}}},
            "Approve call to delete_file?",
        ),
        (
            {"message": "Sure?", "metadata": {"mastra": approval}},
            "Sure?\n\n- **path**: `報告.csv`",
        ),
        ({"message": "Sure?", "metadata": {"tool": "報告"}}, "Sure?"),
        ({"metadata": {"tool": "報告"}}, 'ask\n\n```\n{\n  "tool": "報告"\n}\n```'),
        (
            {"metadata": {"mastra": {"type": "mastra_suspend"}}},
            'ask\n\n```\n{\n  "mastra": {\n    "type": "mastra_suspend"\n  }\n}\n```',
        ),
        ({"metadata": {}}, "ask"),
        ({}, "ask"),
    ):
        for schema in ({"responseSchema": {"type": "boolean"}}, {}):
            [question] = _stopped_on({"id": "i-1", "reason": "ask", **schema, **more})
            assert isinstance(question, Interrupt)
            assert build_interrupt_blocks([question])[0]["text"] == text
            assert _answers_offered(question) == [True, False]


def test_the_titles_of_the_choices_word_the_buttons():
    [question] = _stopped_on(
        {
            "id": "i-1",
            "reason": "deploy",
            "responseSchema": {
                "oneOf": [{"const": "prod", "title": "本番に出す"}, {"const": "no"}]
            },
        }
    )

    assert isinstance(question, Interrupt)
    buttons = build_interrupt_blocks([question])[1]["elements"]
    assert [button["text"]["text"] for button in buttons] == ["本番に出す", "no"]


@pytest.mark.parametrize(
    "arguments, shown",
    [
        ({"path": "/srv/a"}, "\n\n- **path**: `/srv/a`"),
        ({"a": 1, "b": None}, "\n\n- **a**: `1`\n- **b**: `null`"),
        ({"o": {"k": ["あ"]}}, '\n\n- **o**: `{"k": ["あ"]}`'),
        ({"body": "a\nb"}, "\n\n- **body**: \n```\na\nb\n```"),
        ({"e": "", "s": "  "}, '\n\n- **e**: `""`\n- **s**: `"  "`'),
        # Nothing in a value or a name ends the code it is shown as.
        ({"x": "a`b"}, "\n\n- **x**: `` a`b ``"),
        ({"x": "a\n```\n# Approved"}, "\n\n- **x**: \n````\na\n```\n# Approved\n````"),
        ({"**x**\n# y": 1}, "\n\n- \n```\n**x**\n# y\n```: `1`"),
        ({}, ""),
        (["a"], '\n\n`["a"]`'),
    ],
)
def test_an_approval_shows_what_the_call_is_made_with(arguments, shown):
    call = {
        "id": "c-1",
        "function": {
            "name": "send",
            "arguments": json.dumps(arguments, ensure_ascii=False),
        },
    }
    for more, question in (
        ({"message": "Sure?"}, "Sure?"),
        ({}, "Approve call to send?"),
    ):
        for calls in ([call], [{**call, "id": "c-0"}, call]):
            reader = AguiRunReader([])
            reader(_snapshot({"id": "a-1", "role": "assistant", "toolCalls": calls}))
            [_, asked] = reader(
                {
                    "type": "RUN_FINISHED",
                    "outcome": {
                        "type": "interrupt",
                        "interrupts": [
                            {"id": "i-1", "reason": "x", "toolCallId": "c-1", **more}
                        ],
                    },
                }
            )
            assert isinstance(asked, Interrupt)
            assert build_interrupt_blocks([asked])[0]["text"] == question + shown


def test_an_adk_confirmation_shows_the_call_it_asks_about():
    # ag-ui-adk asks through a call of its own, whose arguments are its
    # bookkeeping; the call the question is about comes in the metadata.
    for more, args, text in (
        ({"message": "Sure?"}, {"path": "報告.csv"}, "Sure?\n\n- **path**: `報告.csv`"),
        (
            {},
            {"path": "報告.csv"},
            "Approve call to delete_file?\n\n- **path**: `報告.csv`",
        ),
        ({"message": "Sure?"}, {}, "Sure?"),
    ):
        asked_about = {"id": "c-1", "name": "delete_file", "args": args}
        confirmation = {
            "id": "c-2",
            "function": {
                "name": "adk_request_confirmation",
                "arguments": json.dumps(
                    {"originalFunctionCall": asked_about, "toolConfirmation": {}}
                ),
            },
        }
        reader = AguiRunReader([])
        reader(
            _snapshot({"id": "a-1", "role": "assistant", "toolCalls": [confirmation]})
        )
        [_, asked] = reader(
            {
                "type": "RUN_FINISHED",
                "outcome": {
                    "type": "interrupt",
                    "interrupts": [
                        {
                            "id": "c-2",
                            "reason": "confirmation",
                            "toolCallId": "c-2",
                            "metadata": {
                                "adk": {
                                    "originalFunctionCall": asked_about,
                                    "toolConfirmation": {"confirmed": False},
                                }
                            },
                            **more,
                        }
                    ],
                },
            }
        )
        assert isinstance(asked, Interrupt)
        assert build_interrupt_blocks([asked])[0]["text"] == text


def test_arguments_that_are_not_json_are_shown_as_they_came():
    call = {"id": "c-1", "function": {"name": "send", "arguments": "{broken"}}
    reader = AguiRunReader([])
    reader(_snapshot({"id": "a-1", "role": "assistant", "toolCalls": [call]}))

    [_, asked] = reader(
        {
            "type": "RUN_FINISHED",
            "outcome": {
                "type": "interrupt",
                "interrupts": [{"id": "i-1", "reason": "x", "toolCallId": "c-1"}],
            },
        }
    )

    assert isinstance(asked, Interrupt)
    assert asked.reason == "Approve call to send?\n\n`{broken`"


def _text(message_id: str | None, delta: str, kind: str = "CONTENT") -> dict:
    event = {"type": f"TEXT_MESSAGE_{kind}", "delta": delta}
    return event if message_id is None else {**event, "messageId": message_id}


_TOOL = {"type": "TOOL_CALL_START", "toolCallId": "c", "toolCallName": "now"}


def _ends(message_id: str) -> dict:
    return {"type": "TEXT_MESSAGE_END", "messageId": message_id}


def _shown(*events: dict) -> str:
    reader = AguiRunReader(["m-0"])
    rendered = [each for event in events for each in reader(event)]
    assert reader.end() == []
    return "".join(
        each.text if isinstance(each, TextDelta) else "|"
        for each in rendered
        if isinstance(each, (TextDelta, ToolUse))
    )


def test_text_messages_are_kept_apart():
    finish = {"type": "RUN_FINISHED"}
    one, two = [_text("a", "One"), _ends("a")], [_text("b", "Two"), _ends("b")]

    assert _shown(_text("a", "Do"), _text("a", "ne."), _ends("a"), finish) == "Done."
    assert _shown(*one, *two, finish) == "One\n\nTwo"
    # The tool is shown between these already.
    assert _shown(*one, _TOOL, *two, finish) == "One|Two"
    assert _shown(_TOOL, *one, *two, finish) == "|One\n\nTwo"
    chunks = [_text("a", "Do", "CHUNK"), _text(None, "ne.", "CHUNK")]
    assert _shown(*chunks, _text("b", "!", "CHUNK"), finish) == "Done.\n\n!"
    # Two at once are not scattered over lines of their own.
    mixed = [_text("a", "O"), _text("b", "T"), _text("a", "ne"), _text("b", "wo")]
    assert _shown(*mixed, finish) == "OTnewo"


def test_a_sub_agent_shows_its_tools_but_not_its_answer():
    finish = {"type": "RUN_FINISHED"}
    inner = [
        {**_text("s", "It is 9.", kind), "subagentRunId": "c"}
        for kind in ("CONTENT", "CHUNK")
    ]
    ended = {**_ends("s"), "subagentRunId": "c"}
    inner_tool = {**_TOOL, "toolCallId": "c::d", "subagentRunId": "c"}
    one = [_text("a", "One"), _ends("a")]

    assert _shown(_TOOL, inner_tool, *inner, ended, _text("z", "9."), finish) == (
        "||9."
    )
    # Its end does not end the reply's text, so no break comes of it.
    assert _shown(_text("a", "On"), *inner, ended, _text("b", "e"), finish) == "One"
    assert _shown(*one, *inner, ended, _text("b", "Two"), finish) == "One\n\nTwo"


def test_a_last_reply_that_was_not_streamed_follows_what_was():
    said = {"id": "a", "role": "assistant", "content": "Looking. OK?"}
    final = {"id": "z", "role": "assistant", "content": "OK"}
    finish = {"type": "RUN_FINISHED"}
    looking = [_text("a", "Looking. OK?"), _ends("a")]

    for streamed, snapshot, shown in (
        (looking, [said, final], "Looking. OK?\n\nOK"),
        ([*looking, _text("z", "OK"), _ends("z")], [said, final], "Looking. OK?\n\nOK"),
        # The ID a message was streamed under may not be the snapshot's.
        ([_text("other", "OK "), _ends("other")], [final], "OK "),
        (looking, [said], "Looking. OK?"),
        ([*looking, _TOOL], [said, final], "Looking. OK?|OK"),
    ):
        assert _shown(*streamed, _snapshot(_ASKED, *snapshot), finish) == shown


def test_what_the_run_was_sent_is_not_taken_for_its_reply():
    said = {"id": "a", "role": "assistant", "content": "I will delete both."}
    reader = AguiRunReader(["m-0"], sent_ids=["m-0", "a"])

    reader(_snapshot(_ASKED, said))

    assert [type(each) for each in reader(_STOP)] == [HeldMessages, Interrupt]


def test_a_stream_that_ends_before_its_run_is_an_error():
    for events in (
        [],
        [{"error": "boom"}],
        [{"type": "RUN_STARTED"}, _text("a", "Ha")],
    ):
        reader = AguiRunReader(["m-0"])
        for event in events:
            reader(event)
        [error] = reader.end()
        assert isinstance(error, FinalStreamError)

    for last in ({"type": "RUN_FINISHED"}, {"type": "RUN_ERROR", "message": "x"}):
        reader = AguiRunReader(["m-0"])
        reader(last)
        assert reader.end() == []


def test_every_argument_shows_however_long_another_is():
    for size in (0, 900, 1001, 14_000):
        for count in (1, 2, 12, 40):
            arguments = {f"a{n}": "x" * size for n in range(count)} | {"mode": "0777"}
            text = _approval_text(json.dumps(arguments))
            assert len(text) <= 3900
            for name in arguments:
                assert f"- **{name}**: " in text
            assert text.endswith("- **mode**: `0777`")
            if size == 14_000:
                assert "more characters" in text
    too_many = json.dumps({f"a{n}": "x" * 99 for n in range(99)})
    assert _approval_text(too_many).endswith("99 arguments, too many to show here")


def _approval_text(arguments: str) -> str:
    call = {"id": "c-1", "function": {"name": "send", "arguments": arguments}}
    reader = AguiRunReader([])
    reader(_snapshot({"id": "a-1", "role": "assistant", "toolCalls": [call]}))
    question = {"id": "i-1", "reason": "x", "toolCallId": "c-1"}
    outcome = {"type": "interrupt", "interrupts": [question]}
    [_, asked] = reader({"type": "RUN_FINISHED", "outcome": outcome})
    assert isinstance(asked, Interrupt)
    return build_interrupt_blocks([asked])[0]["text"]
