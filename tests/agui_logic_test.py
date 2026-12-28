"""Tests for the AG-UI dialect: the run Welt asks for and the events it reads.

The event bodies are ones ag-ui-strands 1.1.0 sent.
"""

from __future__ import annotations

import json
from copy import deepcopy
from itertools import permutations, product

from cobito import (
    CONVERSE_FORMATS,
    FileOutput,
    TextDelta,
    Thinking,
    ToolResult,
    ToolUse,
)

from app.agui_logic import (
    RunState,
    build_run_input,
    build_thread_id,
    end_run,
    parse_agui_event,
    read_event,
)
from app.converse_logic import (
    DOCUMENT_NAME_MAX_LENGTH,
    FILE_BLOCK_OVERHEAD_BYTES,
    ContentBlock,
    build_document_block,
    build_image_block,
    build_video_block,
)
from app.interrupt_logic import build_interrupt_blocks
from app.stream_logic import (
    CANCELLED,
    FinalStreamError,
    HeldMessages,
    Interrupt,
    RunStopped,
    StreamError,
)


def test_every_turn_runs_on_a_thread_of_its_own():
    keys = list(product(("s-1", "s-2", "slack_T1_C1_1-2"), ("t-1", "t-2", "t-3")))
    threads = {build_thread_id(session, turn_id=turn) for session, turn in keys}
    assert len(threads) == len(keys)


HELD: tuple[dict, ...] = (
    {
        "id": "a-1",
        "role": "assistant",
        "toolCalls": [
            {"id": "c-1", "function": {"name": "delete_file", "arguments": "{}"}}
        ],
    },
    {"id": "r-1", "role": "tool", "toolCallId": "c-0", "content": "日本"},
)
ANSWERS: tuple[object, ...] = ({"approved": False}, "blue", "", None, True, CANCELLED)


def test_a_run_carries_the_conversation_then_what_was_held_and_the_answers():
    texts = ("**Report**", "@alice: hi")
    for size, held, prefix in product(range(4), ((), HELD[:1], HELD), ("m", "x-1")):
        for roles in product(("user", "assistant"), repeat=size):
            messages: list = [
                {"role": role, "content": [{"text": texts[n % 2]}]}
                for n, role in enumerate(roles)
            ]
            before = deepcopy((messages, held))
            body = build_run_input(
                messages,
                thread_id="thread",
                run_id="run",
                message_id_prefix=prefix,
                held=held,
            )
            sent = [
                {"id": f"{prefix}-{n}", "role": role, "content": texts[n % 2]}
                for n, role in enumerate(roles)
            ]
            assert body == {
                "threadId": "thread",
                "runId": "run",
                "protocolVersion": "1.0",
                "state": {},
                "messages": [*sent, *held],
                "tools": [],
                "context": [],
                "forwardedProps": {},
            }
            assert (messages, held) == before


def test_a_resuming_run_answers_every_question_in_order():
    for size in range(4):
        for given in product(ANSWERS, repeat=size):
            answers = {f"i-{n}": answer for n, answer in enumerate(given)}
            body = build_run_input(
                [], thread_id="t", run_id="r", message_id_prefix="m", answers=answers
            )
            assert [each["interruptId"] for each in body["resume"]] == list(answers)
            for each, answer in zip(body["resume"], given, strict=True):
                if answer is CANCELLED:
                    assert each["status"] == "cancelled"
                    assert "payload" not in each
                else:
                    assert (each["status"], each["payload"]) == ("resolved", answer)


def test_a_file_travels_as_the_part_of_its_kind():
    text: ContentBlock = {"text": "@alice: look"}
    for file_format, (kind, mime_types) in CONVERSE_FORMATS.items():
        block: ContentBlock = {
            "image": build_image_block(image_format=file_format, data_base64="aW1n"),
            "video": build_video_block(video_format=file_format, data_base64="aW1n"),
            "document": build_document_block(
                document_format=file_format, name="Q3 sales", data_base64="aW1n"
            ),
        }[kind]
        part: dict[str, object] = {
            "type": kind,
            "source": {"type": "data", "value": "aW1n", "mimeType": mime_types[0]},
        }
        if kind == "document":
            part["metadata"] = {"filename": "Q3 sales"}
        words = {"type": "text", "text": "@alice: look"}
        for content, parts in (
            ([text, block], [words, part]),
            ([block, text], [part, words]),
            ([block, text, block], [part, words, part]),
        ):
            body = build_run_input(
                [{"role": "user", "content": content}],
                thread_id="t",
                run_id="r",
                message_id_prefix="m",
            )
            assert body["messages"] == [{"id": "m-0", "role": "user", "content": parts}]


def test_a_file_adds_no_more_to_the_payload_than_is_reckoned_for_it():
    # Under the longest name Converse accepts, and with what joins it to the
    # next part of the message.
    for file_format, (kind, _) in CONVERSE_FORMATS.items():
        for data in ("", "aW1n", "aW1n" * 1000):
            block: ContentBlock = {
                "image": build_image_block(image_format=file_format, data_base64=data),
                "video": build_video_block(video_format=file_format, data_base64=data),
                "document": build_document_block(
                    document_format=file_format,
                    name="a" * DOCUMENT_NAME_MAX_LENGTH,
                    data_base64=data,
                ),
            }[kind]
            body = build_run_input(
                [{"role": "user", "content": [block]}],
                thread_id="t",
                run_id="r",
                message_id_prefix="m",
            )
            [part] = body["messages"][0]["content"]
            added = len(json.dumps(part)) + len(", ") - len(data)
            assert added <= FILE_BLOCK_OVERHEAD_BYTES


# One event of each kind, and what it renders as.
EVENTS: list[tuple[dict, list]] = [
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
]


def test_an_event_renders_the_same_whatever_else_it_carries():
    extras = ({}, {"timestamp": 1, "rawEvent": {"type": "RUN_ERROR"}}, {"x": None})
    for (event, expected), extra in product(EVENTS, extras):
        given = {**extra, **event}
        before = deepcopy(given)
        assert parse_agui_event(given) == expected, given
        assert given == before


def _stopped_on(*interrupts: dict, calls: dict[str, dict] | None = None) -> list:
    event = {
        "type": "RUN_FINISHED",
        "outcome": {"type": "interrupt", "interrupts": list(interrupts)},
    }
    before = deepcopy((event, calls))
    questions = parse_agui_event(event, calls or {})
    assert (event, calls) == before
    return questions


def _asks(question: object) -> str:
    """The words of a question."""
    assert isinstance(question, Interrupt)
    reason = question.reason
    text = reason["message"] if isinstance(reason, dict) else reason
    assert isinstance(text, str)
    return text


APPROVED = {"approved": {"type": "boolean"}}
# Schemas one press or one text answers, and exactly the answers they offer.
# A typed answer into a field is named by the field.
WIDGETS: list[tuple[dict, list | str | None]] = [
    (
        {"type": "object", "properties": APPROVED},
        [{"approved": True}, {"approved": False}],
    ),
    (
        {
            "type": "object",
            "properties": {**APPROVED, "editedArgs": {"type": "object"}},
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
    ({"type": "object", "properties": {"name": {"type": "string"}}}, "name"),
    ({"type": "boolean"}, [True, False]),
    ({"type": "string"}, None),
    ({"type": "string", "enum": ["red", "blue"]}, ["red", "blue"]),
    ({"enum": [1, None]}, [1, None]),
    ({"enum": list(range(25))}, list(range(25))),
    (
        {"type": "string", "oneOf": [{"const": "a", "title": "A"}, {"const": "b"}]},
        ["a", "b"],
    ),
]
A_FORM: list[dict] = [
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
]
UNANSWERABLE: list[dict] = [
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
    {"type": "object", "properties": {"a": {"type": "string"}, "b": {"type": "array"}}},
]


def test_a_schema_is_asked_by_what_can_answer_it_and_nothing_else():
    asked = {"id": "i-1", "reason": "tool_call", "message": "Delete it?"}
    for schema, answers in WIDGETS:
        [question] = _stopped_on({**asked, "responseSchema": schema})
        assert isinstance(question, Interrupt)
        assert (question.id, question.name) == ("i-1", "tool_call")
        assert _asks(question) == "Delete it?"
        assert question.form_schema is None
        assert isinstance(question.reason, dict)
        if isinstance(answers, list):
            offered = [option["value"] for option in question.reason["options"]]
            assert offered == answers
            assert "input" not in question.reason
        else:
            assert "input" in question.reason
            assert "options" not in question.reason
            assert question.answer_field == answers
    for schema in A_FORM:
        assert _stopped_on({**asked, "responseSchema": schema}) == [
            Interrupt(
                id="i-1",
                name="tool_call",
                reason={"message": "Delete it?"},
                form_schema=schema,
            )
        ]
    for schema in UNANSWERABLE:
        [error] = _stopped_on({**asked, "responseSchema": schema})
        assert isinstance(error, FinalStreamError)


def test_a_choice_is_labelled_by_its_title_or_else_its_value():
    titled = {"const": "prod", "title": "本番に出す"}
    choices = ((titled, "本番に出す"), ({"const": "no"}, "no"), ({"const": 1}, "1"))
    for size in (1, 2, 3):
        for chosen in product(choices, repeat=size):
            one_of = {"oneOf": [choice for choice, _ in chosen]}
            for schema in (one_of, {"type": "object", "properties": {"to": one_of}}):
                [question] = _stopped_on(
                    {"id": "i-1", "reason": "deploy", "responseSchema": schema}
                )
                assert isinstance(question, Interrupt)
                assert isinstance(question.reason, dict)
                labels = [option["label"] for option in question.reason["options"]]
                assert labels == [label for _, label in chosen]


def test_every_choice_is_offered_with_a_label_that_shows():
    choices = ["", " ", "prod", "日本", 0, None, ["あ"]]
    for one, other in permutations(choices, 2):
        for value in (
            {"enum": [one, other]},
            {"oneOf": [{"const": one}, {"const": other, "title": ""}]},
        ):
            wrapped = {"type": "object", "properties": {"env": value}}
            for schema, field in ((value, None), (wrapped, "env")):
                asked = {"id": "i-1", "reason": "ask", "message": "Where?"}
                [question] = _stopped_on({**asked, "responseSchema": schema})
                assert isinstance(question, Interrupt)
                body, buttons = build_interrupt_blocks([question])
                assert body["text"] == "Where?"
                shown = [
                    (button["text"]["text"], json.loads(button["value"])["v"])
                    for button in buttons["elements"]
                ]
                assert [value for _, value in shown] == [
                    choice if field is None else {field: choice}
                    for choice in (one, other)
                ]
                assert all(label.strip() for label, _ in shown)
                assert "\\u" not in "".join(label for label, _ in shown)


def test_a_question_without_a_schema_is_its_reason():
    worded = {
        "message": "Which color?",
        "options": [{"value": "red"}, {"value": "blue"}],
        "input": {"label": "Other"},
    }
    for message, (metadata, reason) in product(
        ({}, {"message": "Deploy?"}),
        (
            # ag-ui-strands carries what the tool gave as its reason here.
            ({"metadata": {"reason": worded}}, worded),
            ({"metadata": {"reason": "Really?"}}, "Really?"),
            ({"metadata": {}}, None),
            ({}, None),
        ),
    ):
        [question] = _stopped_on(
            {"id": "i-1", "reason": "color", **message, **metadata}
        )
        assert question == Interrupt(
            id="i-1",
            name="color",
            reason=reason or message.get("message", "color"),
        )


def test_a_run_that_stopped_on_several_questions_asks_them_all_in_order():
    for size in range(1, 5):
        asked = [{"id": f"i-{n}", "reason": f"r{n}"} for n in range(size)]
        questions = _stopped_on(*asked)
        assert [(each.id, each.name) for each in questions] == [
            (each["id"], each["reason"]) for each in asked
        ]


# A call's arguments, and how they show under its question.
ARGUMENTS: list[tuple[object, str]] = [
    ({"path": "/srv/a"}, "\n\n- **path**: `/srv/a`"),
    ({"path": "報告.csv"}, "\n\n- **path**: `報告.csv`"),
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
]


def _call(call_id: str, name: str, arguments: str) -> dict:
    return {"id": call_id, "function": {"name": name, "arguments": arguments}}


def test_an_approval_shows_the_call_it_is_about_however_an_agent_names_it():
    other = _call("c-0", "other", '{"not": "this"}')
    for (arguments, shown), message, schema in product(
        ARGUMENTS, (None, "Sure?"), ({}, {"responseSchema": {"type": "boolean"}})
    ):
        text = json.dumps(arguments, ensure_ascii=False)
        asked_about = {"id": "c-1", "name": "send", "args": arguments}
        # ag-ui-adk asks through a call of its own, whose arguments are its
        # bookkeeping; the call it is about comes in the metadata.
        confirmation = _call(
            "c-1",
            "adk_request_confirmation",
            json.dumps({"originalFunctionCall": asked_about}),
        )
        adk = {"originalFunctionCall": asked_about, "toolConfirmation": {}}
        mastra = {"type": "mastra_tool_approval", "toolName": "send", "args": arguments}
        ways = (
            ({"toolCallId": "c-1"}, _call("c-1", "send", text)),
            ({"toolCallId": "c-1", "metadata": {"adk": adk}}, confirmation),
            ({"metadata": {"mastra": mastra}}, None),
        )
        for way, call in ways:
            calls = {each["id"]: each for each in (other, call) if each is not None}
            worded = {} if message is None else {"message": message}
            [question] = _stopped_on(
                {"id": "i-1", "reason": "x", **way, **worded, **schema}, calls=calls
            )
            assert _asks(question) == (message or "Approve call to send?") + shown


def test_a_question_about_no_call_says_all_there_is_to_go_by():
    suspended = {"mastra": {"type": "mastra_suspend"}}
    for metadata, schema, call_id in product(
        ({"tool": "報告"}, suspended, {}),
        ({}, {"responseSchema": {"type": "boolean"}}),
        ({}, {"toolCallId": "c-unknown"}),
    ):
        asked = {
            "id": "i-1",
            "reason": "ask",
            "metadata": metadata,
            **schema,
            **call_id,
        }
        [worded] = _stopped_on({**asked, "message": "Sure?"})
        assert _asks(worded) == "Sure?"
        [question] = _stopped_on(asked)
        said, _, details = _asks(question).partition("\n\n```\n")
        assert said == "ask"
        # The metadata shows as it came, readable as it is.
        shown = json.loads(details.removesuffix("\n```")) if details else {}
        assert shown == metadata
        assert "\\u" not in details


def _approval_text(arguments: str) -> str:
    [question] = _stopped_on(
        {"id": "i-1", "reason": "x", "toolCallId": "c-1"},
        calls={"c-1": _call("c-1", "send", arguments)},
    )
    return _asks(question)


def test_arguments_that_are_not_json_are_shown_as_they_came():
    for text in ("{broken", "x=1", "{'a': 1}", "日本"):
        assert _approval_text(text) == f"Approve call to send?\n\n`{text}`"


def test_every_argument_shows_however_long_another_is():
    for size, count in product((0, 900, 1001, 14_000), (1, 2, 12, 40)):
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


# --- reading a run event by event ----------------------------------------------

ASKED = {"id": "m-0", "role": "user", "content": "@alice: delete it"}
CALLED = {
    "id": "a-1",
    "role": "assistant",
    "toolCalls": [_call("c-1", "delete_file", '{"path": "/srv/a"}')],
}
THOUGHT = {"id": "r-1", "role": "reasoning", "content": "hmm"}
TOOL = {"type": "TOOL_CALL_START", "toolCallId": "c", "toolCallName": "now"}
FINISH = {"type": "RUN_FINISHED"}
STOP = {
    "type": "RUN_FINISHED",
    "outcome": {
        "type": "interrupt",
        "interrupts": [{"id": "i-1", "reason": "x", "toolCallId": "c-1"}],
    },
}


def _snapshot(*messages: dict) -> dict:
    return {"type": "MESSAGES_SNAPSHOT", "messages": list(messages)}


def _read(state: RunState, *events: dict) -> tuple[RunState, list]:
    """Read events in turn, each leaving what it was given as it was."""
    rendered: list = []
    for event in events:
        before = deepcopy((state, event))
        after, shown = read_event(state, event)
        assert (state, event) == before
        state = after
        rendered += shown
    return state, rendered


def _shown(*events: dict) -> str:
    """What a finished run shows: its text, and a bar for each task."""
    state, rendered = _read(RunState(), *events, FINISH)
    assert end_run(state) == []
    return "".join(
        each.text if isinstance(each, TextDelta) else "|" for each in rendered
    )


def test_an_event_reads_alike_alone_and_in_a_run():
    # Nothing is held, and no text came before.
    for event, expected in EVENTS:
        state, rendered = _read(RunState(), event)
        assert rendered == expected
        ended = event.get("type") in ("RUN_FINISHED", "RUN_ERROR")
        assert (end_run(state) == []) == ended


def test_a_text_message_that_follows_an_ended_one_starts_on_a_line_of_its_own():
    def written(name: str, *texts: str) -> tuple[list[dict], ...]:
        """The ways to stream a message."""
        content = [
            {"type": "TEXT_MESSAGE_CONTENT", "messageId": name, "delta": text}
            for text in texts
        ]
        opening, *rest = texts
        return (
            [*content, {"type": "TEXT_MESSAGE_END", "messageId": name}],
            # Only the chunk that opens a message has to name it.
            [
                {"type": "TEXT_MESSAGE_CHUNK", "messageId": name, "delta": opening},
                *({"type": "TEXT_MESSAGE_CHUNK", "delta": text} for text in rest),
            ],
        )

    # A sub-agent at work, whose text ends none of the reply's.
    inner = [
        {**event, "subagentRunId": "s"}
        for way in written("s", "It is 9.")
        for event in way
    ] + [{"type": "TEXT_MESSAGE_END", "messageId": "s", "subagentRunId": "s"}]
    for one, two, between in product(
        written("a", "O", "ne"), written("b", "T", "wo"), ([], inner)
    ):
        # A message streamed in chunks is ended only by the next chunk.
        if one[-1]["type"] != "TEXT_MESSAGE_END" and two[0]["type"] != one[0]["type"]:
            continue
        assert _shown(*one, *between, *two) == "One\n\nTwo"
        assert _shown(*one, *between, TOOL, *two) == "One|Two"
        assert _shown(TOOL, *one, *between, *two) == "|One\n\nTwo"
        assert _shown(*one[:1], *between, *one[1:]) == "One"


def test_messages_streamed_side_by_side_are_not_scattered_over_lines():
    a, b = (
        [
            {"type": "TEXT_MESSAGE_CONTENT", "messageId": name, "delta": text}
            for text in texts
        ]
        for name, texts in (("a", ("O", "ne")), ("b", ("T", "wo")))
    )
    for mixed in ([a[0], b[0], a[1], b[1]], [a[0], b[0], b[1], a[1]]):
        assert _shown(*mixed) == "".join(event["delta"] for event in mixed)


def test_the_last_reply_shows_once_whether_or_not_it_was_streamed():
    reply = {"id": "z", "role": "assistant", "content": "OK"}
    for before, streamed_as, extra in product(
        ("", "Looking. OK?"), (None, "z", "another"), ([], [THOUGHT])
    ):
        events: list[dict] = []
        for name, text in (("a", before), (streamed_as, "OK")):
            if name is not None and text:
                events += [
                    {"type": "TEXT_MESSAGE_CONTENT", "messageId": name, "delta": text},
                    {"type": "TEXT_MESSAGE_END", "messageId": name},
                ]
        expected = f"{before}\n\nOK" if before else "OK"
        # Only the last snapshot counts.
        snapshots = [_snapshot(ASKED), _snapshot(ASKED, reply, *extra)]
        assert _shown(*events, *snapshots) == expected


def test_what_is_no_reply_of_the_run_is_not_shown_as_one():
    earlier = {"id": "a-0", "role": "assistant", "content": "Hello."}
    sent = RunState(sent_ids=frozenset({"m-0", "a-0"}))
    for state, messages in (
        (RunState(), []),
        (RunState(), [earlier, ASKED]),
        (RunState(), [ASKED, CALLED]),
        # What the run was sent is not its reply, even at the end.
        (sent, [ASKED, earlier]),
    ):
        _, rendered = _read(state, _snapshot(*messages), FINISH)
        assert rendered == []


def test_a_run_that_stops_on_a_question_holds_what_the_thread_does_not_show():
    messages = [ASKED, THOUGHT, CALLED]
    for shown, known in product(
        ([], messages[:1], messages),
        (frozenset[str](), frozenset({"m-0"}), frozenset({"m-0", "a-1"})),
    ):
        state = RunState(known_ids=known)
        events = [_snapshot(*shown)] if shown else []
        new = tuple(
            each for each in shown if each is not THOUGHT and each["id"] not in known
        )
        _, rendered = _read(state, *events, STOP)
        *held, question = rendered
        assert held == ([HeldMessages(new)] if new else [])
        # The question says which call it is about, once a snapshot showed it.
        about = "Approve call to delete_file?\n\n- **path**: `/srv/a`"
        assert _asks(question) == (about if CALLED in shown else "x")
        # Without a question, nothing is held.
        assert _read(state, *events, FINISH)[1] == []


def test_a_stream_that_ends_before_its_run_ends_with_an_error():
    text = {"type": "TEXT_MESSAGE_CONTENT", "messageId": "a", "delta": "Ha"}
    started = ([], [{"error": "boom"}], [{"type": "RUN_STARTED"}, text])
    ends = ([], [FINISH], [STOP], [{"type": "RUN_ERROR", "message": "x"}])
    for events, end in product(started, ends):
        state, _ = _read(RunState(), *events, *end)
        given = end_run(state)
        if end:
            assert given == []
        else:
            [error] = given
            assert isinstance(error, FinalStreamError)
