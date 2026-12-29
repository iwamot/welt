"""Tests for the AG-UI dialect: the run Welt asks for and the events it reads.

The event bodies are ones ag-ui-strands 1.1.0 sent.
"""

from __future__ import annotations

import json
import re
from copy import deepcopy
from dataclasses import replace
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
    _as_code,
    _as_name,
    _as_text,
    _build_media_part,
    _build_message,
    _build_part,
    _choose_form_schema,
    _ends_text,
    _find_only_field,
    _fit_buttons,
    _inline_definitions,
    _is_image_block,
    _is_text_block,
    _is_video_block,
    _limits_text,
    _parse_interrupt,
    _shorten,
    _unstreamed_reply,
    _widgets_for_schema,
    _widgets_for_value,
    _with_arguments,
    _with_gap,
    _word_question,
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
    Message,
    build_document_block,
    build_image_block,
    build_video_block,
    is_document_block,
)
from app.interrupt_logic import (
    CollectionState,
    Press,
    build_agui_answers,
    build_interrupt_blocks,
    initial_collection_state,
    parse_button_value,
    take_answer,
)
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
                    assert each["status"] == "resolved"
                    # AG-UI's payload is any JSON value but null.
                    assert ("payload" in each) == (answer is not None)
                    assert each.get("payload") == answer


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
LIMITED: list[dict] = [
    {"type": "string", "format": "date"},
    {"type": "string", "format": "date-time"},
    {"type": "string", "minLength": 2},
    {"type": "string", "maxLength": 5, "title": "Code"},
]
A_FORM: list[dict] = [
    *LIMITED,
    *({"type": "object", "properties": {"f": value}} for value in LIMITED),
    {"type": "number"},
    {"type": "integer", "minimum": 1, "maximum": 5},
    {"type": "string", "enum": [f"{n}" for n in range(26)]},
    {"anyOf": [{"type": "integer"}, {"type": "null"}]},
    {"anyOf": [{"type": "string"}, {"type": "null"}]},
    {"type": ["boolean", "null"]},
    {
        "type": "object",
        "properties": {"n": {"anyOf": [{"type": "integer"}, {"type": "null"}]}},
        "required": ["n"],
    },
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
    {"type": "array"},
    {"type": "integer", "enum": list(range(26))},
    {"anyOf": [{"type": "integer", "enum": [1, 2]}, {"type": "null"}]},
    {"anyOf": [{"type": "integer"}, {"type": "string"}]},
    {"$ref": "#/$defs/missing"},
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


def test_a_choice_of_any_length_is_offered_as_itself():
    asked = {"id": "i-1", "reason": "ask", "message": "Which?"}
    # Slack takes 2,000 characters in a button's value, and Welt needs some.
    for text, count in product(("x", "あ", '"'), (1, 800, 1700, 1795, 1900, 2100)):
        long = text * count
        size = len(json.dumps(long, ensure_ascii=False))
        titled = [{"const": "b"}, {"const": long, "title": "L"}]
        for choices, named in (
            ([long, "b"], {"enum": [long, "b"]}),
            (["b", long], {"oneOf": titled}),
        ):
            value = {"type": "string", **named}
            field = {"type": "object", "properties": {"env": value}}
            for schema, answers in (
                (value, choices),
                (field, [{"env": choice} for choice in choices]),
            ):
                [question] = _stopped_on({**asked, "responseSchema": schema})
                assert isinstance(question, Interrupt)
                [_, widget, *_] = build_interrupt_blocks([question])
                if question.form_schema is None:
                    assert size <= 2000
                    values = [button["value"] for button in widget["elements"]]
                    assert all(len(carried) <= 2000 for carried in values)
                    pressed = [parse_button_value(carried) for carried in values]
                    assert pressed == [("i-1", answer) for answer in answers]
                    continue
                assert size > 1700
                sent = [
                    _send(question, {"selected_option": option})
                    for option in widget["element"]["options"]
                ]
                assert sent == [{"payload": answer} for answer in answers]


def _send(question: Interrupt, entered: dict) -> dict | None:
    """
    What a run is resumed with when the one field of a question's form holds
    what was entered, but for the question and its status; None when Send says
    what to fix instead.
    """
    state = initial_collection_state([question], agui_thread_id="t")
    [_, field, _] = build_interrupt_blocks([question])
    taken = take_answer(
        Press("welt_interrupt_form_send_0", question.id, None, "form", []),
        state,
        user_id="U1",
        press_state={
            "values": {field["block_id"]: {field["element"]["action_id"]: entered}}
        },
        time_zone="Asia/Tokyo",
    )
    if isinstance(taken, list):
        return None
    assert isinstance(taken, CollectionState)
    body = build_run_input(
        [],
        thread_id="t",
        run_id="r",
        message_id_prefix="m",
        answers=build_agui_answers(taken),
    )
    [sent] = body["resume"]
    assert (sent.pop("interruptId"), sent.pop("status")) == (question.id, "resolved")
    return sent


# Schemas of one value with what may be entered in the field each is asked
# with, and the value JSON Schema takes for it, or WRONG when it takes none.
WRONG = object()
ENTERED: list[tuple[dict, list[tuple[dict, object]]]] = [
    (
        {"type": "integer"},
        [({"value": "3"}, 3), ({"value": "-3"}, -3), ({"value": "x"}, WRONG)],
    ),
    ({"type": "number"}, [({"value": "1.5"}, 1.5), ({"value": "x"}, WRONG)]),
    (
        {"type": "integer", "minimum": 1, "maximum": 5},
        [({"value": f"{n}"}, n if 1 <= n <= 5 else WRONG) for n in (-1, 0, 1, 3, 5, 6)],
    ),
    (
        {"type": "string", "minLength": 2, "maxLength": 4},
        [
            ({"value": char * n}, char * n if 2 <= n <= 4 else WRONG)
            for char, n in product("xあ", (1, 2, 3, 4, 5))
        ],
    ),
    (
        {"type": "string", "format": "date"},
        [({"selected_date": "2026-02-28"}, "2026-02-28")],
    ),
    (
        {"type": "string", "format": "date-time"},
        [({"selected_date_time": 1700000000}, "2023-11-15T07:13:20+09:00")],
    ),
]


def test_a_value_is_asked_with_a_check_and_sent_in_the_shape_of_its_schema():
    for value, entries in ENTERED:
        null = {"type": "null"}
        for spec, may_be_null in (
            (value, False),
            ({"anyOf": [value, null]}, True),
            ({"anyOf": [null, value], "default": None, "title": "V"}, True),
            ({**value, "type": [value["type"], "null"]}, True),
        ):
            field = {"type": "object", "properties": {"f": spec}}
            wrapped = {**field, "required": ["f"]}
            # One that cannot be asked, and may be left out.
            extra = {"properties": {"args": {"type": "object"}, "f": spec}}
            for schema in (spec, field, wrapped, {**wrapped, **extra}):
                asked = {"id": "i-1", "reason": "ask", "message": "?"}
                [question] = _stopped_on({**asked, "responseSchema": schema})
                assert isinstance(question, Interrupt)
                for entered, answer in entries:
                    sent = _send(question, entered)
                    if answer is WRONG:
                        assert sent is None
                    else:
                        shaped = answer if schema is spec else {"f": answer}
                        assert sent == {"payload": shaped}
                empty = _send(question, {})
                if may_be_null:
                    # A null that is the whole answer has no payload.
                    assert empty == ({} if schema is spec else {"payload": {"f": None}})
                elif schema is field:
                    assert empty == {"payload": {}}
                else:
                    assert empty is None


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


def test_a_resumed_run_is_given_each_message_once_in_order_under_its_own_id():
    # The thread gives again what the run was given of it. A queued request
    # whose opening says something else is not in it.
    for size, posted, stops in product((1, 2, 3), (True, False), (1, 2)):
        given: list[Message] = [
            {"role": ("user", "assistant")[n % 2], "content": [{"text": f"{n}"}]}
            for n in range(size)
        ]
        in_thread = given if posted else given[:-1]
        sent = build_run_input(given, thread_id="t", run_id="r", message_id_prefix="t")[
            "messages"
        ]
        known = frozenset(each["id"] for each in sent[: len(in_thread)])
        for stop in range(stops):
            # The run adds a call it said something before, and stops on it.
            said = {**CALLED, "id": f"a-{stop}", "content": "Let me check."}
            whole = [*sent, said]
            state = RunState(
                known_ids=known, sent_ids=frozenset(each["id"] for each in sent)
            )
            _, [*_, held, _] = _read(state, _snapshot(*whole), STOP)
            assert isinstance(held, HeldMessages)
            sent = build_run_input(
                in_thread,
                thread_id="t",
                run_id="r",
                message_id_prefix="t",
                held=held.messages,
                answers={"i-1": True},
            )["messages"]
            assert sent == whole
            assert len({each["id"] for each in sent}) == len(sent)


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


# --- the parts of a message ------------------------------------------------------

BLOCKS: dict[str, ContentBlock] = {
    "text": {"text": "報告"},
    "document": build_document_block(
        document_format="pdf", name="plan", data_base64="AAAA"
    ),
    "image": build_image_block(image_format="png", data_base64="BBBB"),
    "video": build_video_block(video_format="mp4", data_base64="CCCC"),
}


def test_a_block_is_of_one_kind():
    for kind, block in BLOCKS.items():
        told = {
            "text": _is_text_block(block),
            "document": is_document_block(block),
            "image": _is_image_block(block),
            "video": _is_video_block(block),
        }
        assert [name for name, told_so in told.items() if told_so] == [kind]


def test_a_media_part_carries_the_file_under_a_type_of_its_format():
    for (file_format, (kind, mime_types)), data in product(
        CONVERSE_FORMATS.items(), ("AAAA", "")
    ):
        part = _build_media_part(kind, file_format, {"bytes": data})
        assert part.keys() == {"type", "source"}
        assert part["type"] == kind
        mime_type = part["source"]["mimeType"]
        assert part["source"] == {"type": "data", "value": data, "mimeType": mime_type}
        assert mime_type in mime_types


def test_a_part_is_of_its_blocks_kind_and_only_a_document_has_a_name():
    for kind, block in BLOCKS.items():
        before = deepcopy(block)
        part = _build_part(block)
        assert part["type"] == kind
        assert part.get("metadata") == (
            {"filename": "plan"} if kind == "document" else None
        )
        carried = part["text"] if kind == "text" else part["source"]["value"]
        assert (
            carried
            == {
                "text": "報告",
                "document": "AAAA",
                "image": "BBBB",
                "video": "CCCC",
            }[kind]
        )
        assert block == before


def test_a_message_is_a_string_unless_it_carries_a_file():
    texts: list[ContentBlock] = [{"text": "one"}, {"text": "two\nlines"}]
    files = [block for kind, block in BLOCKS.items() if kind != "text"]
    for size in (1, 2, 3):
        for content in product((*texts, *files), repeat=size):
            message: Message = {"role": "user", "content": list(content)}
            before = deepcopy(message)
            built = _build_message(message, "m-1")
            assert message == before
            assert (built["id"], built["role"]) == ("m-1", "user")
            said = [block["text"] for block in content if _is_text_block(block)]
            if len(said) == size:
                assert built["content"].split("\n\n") == said
            else:
                # Every block has its part, in the order of the message.
                kinds = [next(iter(block)) for block in content]
                assert [part["type"] for part in built["content"]] == kinds
    said_by_welt: Message = {"role": "assistant", "content": [{"text": "Done"}]}
    assert _build_message(said_by_welt, "m-2") == {
        "id": "m-2",
        "role": "assistant",
        "content": "Done",
    }


# --- what a run has streamed -----------------------------------------------------


def test_text_ends_at_its_end_or_at_the_chunk_that_opens_the_next():
    # The message streaming, the one a chunk names, and whether that ends it.
    chunks: list[tuple[str | None, dict, bool]] = [
        (None, {}, False),
        (None, {"messageId": "a"}, False),
        ("a", {}, False),
        ("a", {"messageId": "a"}, False),
        ("a", {"messageId": "b"}, True),
    ]
    for text_id, named, opens_the_next in chunks:
        state = RunState(text_id=text_id)
        for kind, ends in (
            ("TEXT_MESSAGE_CHUNK", opens_the_next),
            ("TEXT_MESSAGE_END", True),
            ("TEXT_MESSAGE_CONTENT", False),
            ("TOOL_CALL_START", False),
            ("RUN_FINISHED", False),
        ):
            event = {"type": kind, **named}
            assert _ends_text(state, event) == ends
            # A sub-agent's text ends none of the reply's.
            assert not _ends_text(state, {**event, "subagentRunId": "s"})


def test_a_gap_goes_only_before_text_that_follows_an_ended_message():
    for text_id, closed, message_id, streamed in product(
        (None, "a"), (True, False), (None, "a", "b"), ("", "One")
    ):
        state = RunState(
            known_ids=frozenset({"m-0"}),
            streamed=streamed,
            text_id=text_id,
            text_closed=closed,
        )
        read, shown = _with_gap(state, TextDelta(text="Two"), message_id)
        opens_the_next = (text_id, closed, message_id) == ("a", True, "b")
        assert shown == TextDelta(text="\n\nTwo" if opens_the_next else "Two")
        # What is kept is what the agent sent, without the gap.
        assert read == RunState(
            known_ids=frozenset({"m-0"}),
            streamed=streamed + "Two",
            text_id=message_id or text_id,
        )
        for task in (ToolUse(name="now", tool_use_id="c"), Thinking(thinking_id="r")):
            after, passed = _with_gap(state, task, message_id)
            assert passed == task
            assert (after.streamed, after.text_id) == (streamed, None)
            # The task parts the texts, so the next one needs no gap.
            _, text = _with_gap(after, TextDelta(text="Two"), "b")
            assert text == TextDelta(text="Two")
        result = ToolResult(tool_use_id="c", error=False)
        assert _with_gap(state, result, message_id) == (state, result)


def test_only_the_last_message_can_be_a_reply_that_was_not_streamed():
    asked = {"id": "m-0", "role": "user", "content": "@alice: hi"}
    reply = {"id": "a-1", "role": "assistant", "content": "Done.\n"}
    for earlier, streamed in product(
        ((), (asked,), (reply, asked)), ("", "Done", "Done. And more")
    ):
        state = RunState(conversation=(*earlier, reply), streamed=streamed)
        assert _unstreamed_reply(state) == "Done.\n"
        assert _unstreamed_reply(replace(state, conversation=earlier)) is None
        assert _unstreamed_reply(replace(state, sent_ids=frozenset({"a-1"}))) is None
        for text in ("", None):
            silent = {**reply, "content": text}
            assert (
                _unstreamed_reply(replace(state, conversation=(*earlier, silent)))
                is None
            )
        # The whitespace around a text is not told apart.
        for before, after in product(("", "One\n\n"), ("", "\n", " \n")):
            sent = replace(state, streamed=f"{before}Done.{after}")
            assert _unstreamed_reply(sent) is None


# --- wording a question ----------------------------------------------------------


def test_an_interrupt_is_a_question_that_can_be_answered_or_an_error():
    asked = {"id": "i-1", "reason": "tool_call", "message": "Delete it?"}
    for schema in (*(each for each, _ in WIDGETS), *A_FORM, *UNANSWERABLE):
        interrupt = {**asked, "responseSchema": schema}
        before = deepcopy(interrupt)
        question = _parse_interrupt(interrupt, {})
        assert interrupt == before
        if schema in UNANSWERABLE:
            assert isinstance(question, FinalStreamError)
            assert str(schema) in question.message
            continue
        assert isinstance(question, Interrupt)
        assert (question.id, question.name) == ("i-1", "tool_call")
        assert _asks(question) == "Delete it?"
        assert question.form_schema == (schema if schema in A_FORM else None)
    # Without a schema, the agent's own reason goes on as it came.
    for reason in ({"message": "Go?", "approve": {}}, "Go?", None, ["日本"]):
        question = _parse_interrupt({**asked, "metadata": {"reason": reason}}, {})
        assert question == Interrupt(id="i-1", name="tool_call", reason=reason)


def test_a_question_says_which_call_it_is_about():
    calls = {
        "c-1": _call("c-1", "send", '{"to": "alice"}'),
        "c-2": _call("c-2", "drop", '{"table": "users"}'),
    }
    before = deepcopy(calls)
    about = {
        "c-1": ("send", "**to**: `alice`"),
        "c-2": ("drop", "**table**: `users`"),
        "c-9": None,
        None: None,
    }
    for (call_id, call), message in product(about.items(), ("Sure?", "", None)):
        interrupt = {"reason": "tool_call", "message": message, "toolCallId": call_id}
        question = _word_question(interrupt, calls)
        first, _, rest = question.partition("\n\n")
        if call is None:
            assert question == (message or "tool_call")
        else:
            tool, arguments = call
            assert first == (message or f"Approve call to {tool}?")
            assert rest == f"- {arguments}"
    assert calls == before


def test_arguments_are_listed_under_the_question_or_counted():
    for question, (arguments, shown) in product(("Go?", "a\n\nb"), ARGUMENTS):
        text = json.dumps(arguments, ensure_ascii=False)
        assert _with_arguments(question, text) == question + shown
    # Nothing is said of a call without arguments.
    for text in ("", "{}", "[]", "null", '""'):
        assert _with_arguments("Go?", text) == "Go?"
    # Text that is no JSON object shows from its start.
    for text in ("{broken", '"x"', "日" * 5000):
        listed = _with_arguments("Go?", text)
        assert listed.startswith(f"Go?\n\n`{text[:100]}")
        assert len(listed) <= 3900
    for count, size in product((1, 5, 30, 200), (1, 200, 5000)):
        arguments = {f"a{n}": "x" * size for n in range(count)}
        listed = _with_arguments("Go?", json.dumps(arguments))
        assert len(listed) <= 3900
        named = [name for name in arguments if f"**{name}**: " in listed]
        assert named == list(arguments) or listed.endswith(
            f"{count} arguments, too many to show here"
        )


def _code_says(code: str) -> str:
    """Read Markdown code as CommonMark does: the text it shows."""
    if code.startswith("\n"):
        opening, *lines = code[1:].split("\n")
        assert re.fullmatch("`{3,}", opening)
        # The first line of nothing but as many backticks closes the block.
        closing = next(
            n
            for n, line in enumerate(lines)
            if re.fullmatch("`{3,}", line) and len(line) >= len(opening)
        )
        assert closing == len(lines) - 1
        return "\n".join(lines[:-1])
    span = re.match(r"(`+)(?!`)(.*?)(?<!`)\1(?!`)", code)
    assert span is not None
    assert span.end() == len(code)
    inside = span[2]
    padded = inside.startswith(" ") and inside.endswith(" ") and inside.strip()
    return inside[1:-1] if padded else inside


def test_code_shows_the_text_it_quotes_whatever_backticks_it_holds():
    for size in (1, 2, 3, 4):
        for pieces in product(("a", "`", "```", " ", "\n", "日"), repeat=size):
            text = "".join(pieces)
            # Markdown does not show the spaces around a span.
            if text == text.strip():
                assert _code_says(_as_code(text)) == text


def test_a_name_is_bold_only_when_nothing_in_it_is_markup():
    for name in ("path", "file_path", "max-size", "x1", "報告", "x" * 100):
        for limit in (1, 1000):
            assert _as_name(name, limit) == f"**{name}**"
    for name in ("a b", "**x**", "# x", "a.b", "path\n", "[x](y)", "`x`", "x" * 101):
        assert _code_says(_as_name(name, 1000)) == name
        assert _code_says(_as_name(name, 1)).startswith(name[0])
    # A name that would not show is shown as the JSON it is.
    for name in ("", " "):
        assert _code_says(_as_name(name, 1000)) == json.dumps(name)


def test_shortened_text_accounts_for_every_character():
    for text, limit in product(("", "a", "abc", "日本語です", "x" * 50), (1, 3, 5, 49)):
        cut = _shorten(text, limit)
        if len(text) <= limit:
            assert cut == text
            continue
        said = re.fullmatch(r"(.*)… \((\d+) more characters\)", cut)
        assert said is not None
        kept, left_out = said.groups()
        assert len(kept) == limit
        assert text.startswith(kept)
        assert len(kept) + int(left_out) == len(text)


def test_a_value_reads_as_text_that_shows():
    for text in ("x", " x ", "日本", "null", '{"a": 1}', "a\nb"):
        assert _as_text(text) == text
    for value in ("", " ", "\n", None, True, 0, 1.5, [], {"k": ["あ"]}):
        shown = _as_text(value)
        assert shown.strip()
        assert "\\u" not in shown
        assert json.dumps(json.loads(shown)) == json.dumps(value)


# --- choosing the widgets --------------------------------------------------------


def test_a_value_is_asked_with_a_button_for_each_choice():
    choices = ("S", "本番", 1, None, True, ["a"])
    for size in (1, 2, 3):
        for picked in permutations(choices, size):
            schema = {"enum": list(picked)}
            widgets = _widgets_for_value(schema)
            assert widgets is not None
            assert widgets.keys() == {"options"}
            offered = [option["value"] for option in widgets["options"]]
            assert json.dumps(offered) == json.dumps(picked)
            # Naming the choices one by one asks the same.
            one_of = {"oneOf": [{"const": choice} for choice in picked]}
            assert _widgets_for_value(one_of) == widgets
            titled = [{"const": choice, "title": "名前"} for choice in picked]
            named = _widgets_for_value({"oneOf": titled})
            assert named == {
                "options": [{"label": "名前", "value": choice} for choice in picked]
            }
    assert _widgets_for_value({"type": "string"}) == {"input": {}}
    for count in (0, 1, 25, 26):
        asked = _widgets_for_value({"enum": list(range(count))})
        assert (asked is None) == (count in (0, 26))
    for schema in ({}, {"type": "number"}, {"type": "array"}, {"oneOf": [{}]}):
        assert _widgets_for_value(schema) is None


def test_only_the_limits_a_form_checks_keep_a_string_from_a_text_field():
    limits: list[dict] = [
        {"format": "date"},
        {"format": "date-time"},
        {"minLength": 0},
        {"maxLength": 5},
    ]
    free: list[dict] = [{}, {"format": "email"}, {"pattern": "^a"}, {"title": "Name"}]
    for one, other in product((*limits, *free), repeat=2):
        schema = {"type": "string", **one, **other}
        # The later of two formats is the schema's.
        limited = schema.get("format") in ("date", "date-time") or any(
            key in schema for key in ("minLength", "maxLength")
        )
        assert _limits_text(schema) == limited
        assert _widgets_for_value(schema) == (None if limited else {"input": {}})


def test_a_reference_reads_as_what_it_refers_to():
    # As Pydantic writes an enum, and a model that holds one.
    size = {"type": "string", "enum": ["S", "L"], "title": "Size"}
    box = {"type": "object", "properties": {"size": {"$ref": "#/$defs/Size"}}}
    whole_box = {"type": "object", "properties": {"size": size}}
    definitions = {"Size": size, "Box": box}
    for name, whole in (("Size", size), ("Box", whole_box)):
        reference = {"$ref": f"#/$defs/{name}"}
        for wrap in (
            lambda each: each,
            lambda each: {**each, "default": None},
            lambda each: {"type": "object", "properties": {"a": each, "b": each}},
            lambda each: {"anyOf": [each, {"type": "null"}], "default": "S"},
            lambda each: {"type": "array", "items": each},
        ):
            schema = {**wrap(reference), "$defs": definitions}
            before = deepcopy(schema)
            assert _inline_definitions(schema) == wrap(whole)
            assert schema == before
    # Without definitions, a schema is as it came.
    for schema in (*(each for each, _ in WIDGETS), *A_FORM, *UNANSWERABLE):
        assert _inline_definitions(schema) == schema
    # One that never ends is left where it starts again.
    node = {"type": "object", "properties": {"next": {"$ref": "#/$defs/Node"}}}
    endless = {"$ref": "#/$defs/Node", "$defs": {"Node": node}}
    assert _inline_definitions(endless) == node


def test_a_reference_is_asked_as_what_it_refers_to():
    size = {"type": "string", "enum": ["S", "L"]}
    reference = {"$ref": "#/$defs/Size"}
    for spec, plain in (
        (reference, size),
        ({"anyOf": [reference, {"type": "null"}]}, {"anyOf": [size, {"type": "null"}]}),
    ):
        for wrap in (
            lambda each: each,
            lambda each: {"type": "object", "properties": {"f": each}},
        ):
            asked = {"id": "i-1", "reason": "ask", "message": "?"}
            schema = {**wrap(spec), "$defs": {"Size": size}}
            given = _stopped_on({**asked, "responseSchema": schema})
            assert given == _stopped_on({**asked, "responseSchema": wrap(plain)})
            assert isinstance(given[0], Interrupt)


def test_a_form_asks_all_it_can_or_the_one_field_that_is_needed():
    number, text, args = {"type": "number"}, {"type": "string"}, {"type": "object"}
    for needed, other in product((number, text, args), repeat=2):
        for required in (["n"], ["n", "o"], []):
            properties = {"n": needed, "o": other}
            schema = {"type": "object", "properties": properties, "required": required}
            chosen = _choose_form_schema(schema)
            if args not in (needed, other):
                assert chosen == schema
            elif required == ["n"] and needed is not args:
                assert chosen == {**schema, "properties": {"n": needed}}
            else:
                assert isinstance(chosen, str)


def test_the_only_field_is_the_one_required_or_the_one_there_is():
    names = ("a", "b", "c")
    for size in range(4):
        properties = {name: {"type": "string"} for name in names[:size]}
        for count in range(3):
            for required in permutations((*names, "z"), count):
                schema = {"type": "object", "properties": properties}
                if required:
                    schema["required"] = list(required)
                taken = required or tuple(properties)
                only = taken[0] if len(taken) == 1 else None
                expected = only if only in properties else None
                assert _find_only_field(schema) == expected


def test_options_fit_when_every_one_of_them_does():
    short, long = {"value": "x", "label": "X"}, {"value": "x" * 2000, "label": "X"}
    for size in range(4):
        for options in product((short, long), repeat=size):
            assert _fit_buttons(options) == (long not in options)


def test_a_field_is_asked_as_its_value_is_and_answers_as_the_object():
    values = [
        schema
        for schema in (*(each for each, _ in WIDGETS), *UNANSWERABLE)
        if schema.get("type") != "object"
    ]
    more = {"note": {"type": "string"}}
    for value in values:
        widgets = _widgets_for_value(value)
        asked = _widgets_for_schema(value)
        assert asked == (None if widgets is None else (widgets, None))
        alone = {"type": "object", "properties": {"f": value}}
        among = {"type": "object", "properties": {**more, "f": value}}
        for schema in (alone, {**among, "required": ["f"]}):
            before = deepcopy(schema)
            chosen = _widgets_for_schema(schema)
            assert schema == before
            if widgets is None:
                assert chosen is None
            elif "input" in widgets:
                assert chosen == (widgets, "f")
            else:
                assert chosen is not None
                [shown, field] = chosen
                assert field is None
                for option, plain in zip(
                    shown["options"], widgets["options"], strict=True
                ):
                    assert option == {**plain, "value": {"f": plain["value"]}}
        # Two fields are more than one press answers, and so is one unknown.
        assert _widgets_for_schema(among) is None
        assert _widgets_for_schema({**among, "required": ["f", "note"]}) is None
        assert _widgets_for_schema({**alone, "required": ["other"]}) is None
