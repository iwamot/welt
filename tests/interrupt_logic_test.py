from __future__ import annotations

from dataclasses import replace
from datetime import tzinfo
from typing import cast
from zoneinfo import ZoneInfo

import pytest
from cobito import Form, FormField

from app.converse_logic import ThreadSpan
from app.form_logic import QuestionForm
from app.interrupt_logic import (
    DEFAULT_OPTIONS,
    Answer,
    AnswerSource,
    AnswerTooLong,
    CollectionState,
    IncompleteForm,
    InterruptInput,
    InterruptOption,
    InterruptPrompt,
    Press,
    PressedWidget,
    QuestionMessage,
    RunInBucket,
    _are_blocks,
    _are_labels_alike,
    _as_json,
    _asked_form,
    _build_agui_answer,
    _build_question_blocks,
    _clip,
    _collection_metadata,
    _escape_mrkdwn,
    _fenced_json,
    _form_blocks,
    _form_id,
    _list_options,
    _number_options,
    _parse_decision,
    _parse_input_field,
    _parse_options,
    _parse_structured_reason,
    _parsed_answers,
    _parsed_forms,
    _parsed_pending,
    _parsed_run,
    _parsed_source,
    _read_form_button,
    _read_option_button,
    _receipt_label,
    _widget_group,
    add_overflow_notice,
    append_context_notice,
    bucket_to_store_in,
    build_agui_answers,
    build_asking_message,
    build_collection_metadata,
    build_fallback_text,
    build_interrupt_blocks,
    build_question_message,
    derive_interrupt_prompt,
    find_held_messages,
    find_message,
    fits_button,
    fits_metadata,
    form_needs_time_zone,
    has_room_for_answers,
    has_room_for_open_calls,
    initial_collection_state,
    is_fully_answered,
    loses_form,
    loses_paused_run,
    must_store_messages,
    names_to_log,
    needs_time_zone,
    open_calls,
    parse_collection_state,
    read_form_answer,
    read_held_messages,
    read_press,
    read_pressed_widget,
    read_time_zone,
    record_answer,
    replace_answered_blocks,
    replace_answered_form,
    show_answer,
    show_form_answer_problems,
    take_answer,
    with_message_now,
    with_stored_messages,
)
from app.stream_logic import CANCELLED, AguiMessage, Interrupt, ToolCall

# --- reading a reason ------------------------------------------------------------

APPROVE = InterruptOption(value=True, label="Approve", style="primary")
REJECT = InterruptOption(value=False, label="Reject", style="danger")
Y = InterruptOption("y", "y")


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        # Text is shown as it is.
        ("Continue?", InterruptPrompt("Continue?", (APPROVE, REJECT))),
        ("<ok> & 日本", InterruptPrompt("<ok> & 日本", (APPROVE, REJECT))),
        ("```", InterruptPrompt("```", (APPROVE, REJECT))),
        (" ", InterruptPrompt(" ", (APPROVE, REJECT))),
        # So is a message, with the widgets that its reason asks for.
        ({"message": "Sure?"}, InterruptPrompt("Sure?", (APPROVE, REJECT))),
        ({"message": "Sure?", "reject": {}}, InterruptPrompt("Sure?", (REJECT,))),
        (
            {"message": "Which?", "options": [{"value": "y"}]},
            InterruptPrompt("Which?", (Y,)),
        ),
        (
            {"message": "Which?", "input": {"label": "City"}},
            InterruptPrompt("Which?", (), InterruptInput("City")),
        ),
        # Any other JSON is shown as JSON.
        ("", InterruptPrompt('```\n""\n```', (APPROVE, REJECT))),
        (None, InterruptPrompt("```\nnull\n```", (APPROVE, REJECT))),
        (True, InterruptPrompt("```\ntrue\n```", (APPROVE, REJECT))),
        (1.5, InterruptPrompt("```\n1.5\n```", (APPROVE, REJECT))),
        ([], InterruptPrompt("```\n[]\n```", (APPROVE, REJECT))),
        ({}, InterruptPrompt("```\n{}\n```", (APPROVE, REJECT))),
        (
            {"paths": ["/etc/passwd"]},
            InterruptPrompt(
                '```\n{\n  "paths": [\n    "/etc/passwd"\n  ]\n}\n```',
                (APPROVE, REJECT),
            ),
        ),
        # One part that is off leaves nothing of the shape.
        (
            {"message": "Sure?", "approve": "yes"},
            InterruptPrompt(
                '```\n{\n  "message": "Sure?",\n  "approve": "yes"\n}\n```',
                (APPROVE, REJECT),
            ),
        ),
        # A message holds 12,000 characters of Markdown.
        ("x" * 12_000, InterruptPrompt("x" * 12_000, (APPROVE, REJECT))),
        ("x" * 12_001, InterruptPrompt("x" * 11_999 + "…", (APPROVE, REJECT))),
    ],
)
def test_derive_interrupt_prompt(reason: object, expected: InterruptPrompt):
    assert derive_interrupt_prompt(reason) == expected


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("x" * 20, "x" * 20),
        ("x" * 21, "x" * 19 + "…"),
        ({"message": "x" * 20}, "x" * 20),
        ({"message": "x" * 21}, "x" * 19 + "…"),
        # JSON is cut inside its fence.
        (123456789012, "```\n123456789012\n```"),
        (1234567890123, "```\n12345678901…\n```"),
    ],
)
def test_derive_interrupt_prompt_within_a_limit(reason: object, expected: str):
    assert derive_interrupt_prompt(reason, text_limit=20).text == expected


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        # The default buttons are not the reason's to give.
        ({"message": "日本"}, InterruptPrompt("日本")),
        ({"message": "Sure?", "approve": {}}, InterruptPrompt("Sure?", (APPROVE,))),
        ({"message": "Sure?", "reject": {}}, InterruptPrompt("Sure?", (REJECT,))),
        (
            {"message": "Sure?", "input": {}},
            InterruptPrompt("Sure?", (), InterruptInput()),
        ),
        # Buttons go in this order, whatever the reason's.
        (
            {
                "options": [{"value": "later", "label": "Ask me later"}],
                "input": {"multiline": True},
                "reject": {"label": "Cancel"},
                "approve": {"label": "Deploy", "style": "danger"},
                "message": "Deploy?",
            },
            InterruptPrompt(
                "Deploy?",
                (
                    InterruptOption(True, "Deploy", "danger"),
                    InterruptOption(False, "Cancel", "danger"),
                    InterruptOption("later", "Ask me later"),
                ),
                InterruptInput("Answer", multiline=True),
            ),
        ),
        # An option may answer as a decision does that is not asked for.
        (
            {"message": "Sure?", "options": [{"value": True}]},
            InterruptPrompt("Sure?", (InterruptOption(True, "true"),)),
        ),
        (
            {"message": "Sure?", "approve": {}, "options": [{"value": False}]},
            InterruptPrompt("Sure?", (APPROVE, InterruptOption(False, "false"))),
        ),
        # A 1 is no true.
        (
            {"message": "Sure?", "approve": {}, "options": [{"value": 1}]},
            InterruptPrompt("Sure?", (APPROVE, InterruptOption(1, "1"))),
        ),
        # One actions block holds 25 buttons.
        (
            {"message": "Sure?", "options": [{"value": "y"}] * 25},
            InterruptPrompt("Sure?", (Y,) * 25),
        ),
        (
            {"message": "Sure?", "reject": {}, "options": [{"value": "y"}] * 24},
            InterruptPrompt("Sure?", (REJECT, *(Y,) * 24)),
        ),
        ({"message": "x" * 100}, InterruptPrompt("x" * 100)),
        ({"message": "x" * 101}, InterruptPrompt("x" * 99 + "…")),
        # What is of another shape is not read in part.
        (None, None),
        ("Sure?", None),
        (7, None),
        (["message"], None),
        ({}, None),
        ({"approve": {}}, None),
        ({"message": ""}, None),
        ({"message": 42}, None),
        ({"message": None}, None),
        ({"message": "Sure?", "extra": True}, None),
        ({"message": "Sure?", "approve": "yes"}, None),
        ({"message": "Sure?", "approve": None}, None),
        ({"message": "Sure?", "reject": {"label": ""}}, None),
        ({"message": "Sure?", "options": []}, None),
        ({"message": "Sure?", "options": None}, None),
        ({"message": "Sure?", "input": {"placeholder": "hm"}}, None),
        ({"message": "Sure?", "input": None}, None),
        (
            {
                "message": "Sure?",
                "approve": {},
                "reject": {},
                "options": [{"value": ""}],
                "input": {},
            },
            None,
        ),
        # Two buttons would answer alike.
        ({"message": "Sure?", "approve": {}, "options": [{"value": True}]}, None),
        (
            {
                "message": "Sure?",
                "reject": {},
                "options": [{"value": "y"}, {"value": False}],
            },
            None,
        ),
        # There are more than 25 buttons.
        ({"message": "Sure?", "options": [{"value": "y"}] * 26}, None),
        ({"message": "Sure?", "approve": {}, "options": [{"value": "y"}] * 25}, None),
        (
            {
                "message": "Sure?",
                "approve": {},
                "reject": {},
                "options": [{"value": "y"}] * 24,
            },
            None,
        ),
    ],
)
def test_parse_structured_reason(reason: object, expected: InterruptPrompt | None):
    assert _parse_structured_reason(reason, 100) == expected


@pytest.mark.parametrize(
    ("spec", "default", "expected"),
    [
        ({}, DEFAULT_OPTIONS[0], APPROVE),
        ({}, DEFAULT_OPTIONS[1], REJECT),
        # What it answers is Welt's, and how it looks the reason's.
        ({"label": "本番"}, APPROVE, InterruptOption(True, "本番", "primary")),
        ({"style": "primary"}, REJECT, InterruptOption(False, "Reject", "primary")),
        (
            {"label": "Deploy", "style": "danger"},
            APPROVE,
            InterruptOption(True, "Deploy", "danger"),
        ),
        ("yes", APPROVE, None),
        (None, APPROVE, None),
        ([], APPROVE, None),
        ({"value": True}, APPROVE, None),
        ({"label": ""}, APPROVE, None),
        ({"label": 42}, APPROVE, None),
        ({"label": None}, APPROVE, None),
        ({"style": "default"}, APPROVE, None),
        ({"style": 42}, APPROVE, None),
        ({"style": None}, APPROVE, None),
    ],
)
def test_parse_decision(
    spec: object, default: InterruptOption, expected: InterruptOption | None
):
    assert _parse_decision(spec, default) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, True),
        ("", True),
        ({}, True),
        # Its JSON has up to 1,800 characters, the quotes included.
        ("x" * 1798, True),
        ("x" * 1799, False),
        ("あ" * 1798, True),
        ("あ" * 1799, False),
        # A quote and a backslash take two characters each.
        ('"' * 899, True),
        ('"' * 900, False),
        ("\\" * 899, True),
        ("\\" * 900, False),
        ({"env": "x" * 1790}, True),
        ({"env": "x" * 1791}, False),
        (["x" * 1796], True),
        (["x" * 1797], False),
    ],
)
def test_fits_button(value: object, expected: bool):
    assert fits_button(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, "null"),
        (True, "true"),
        (1.5, "1.5"),
        ("日本", '"日本"'),
        ('a "b"\n', '"a \\"b\\"\\n"'),
        ([1, "あ"], '[1,"あ"]'),
        ({"k": {"v": []}, "n": 1}, '{"k":{"v":[]},"n":1}'),
    ],
)
def test_as_json(value: object, expected: str):
    assert _as_json(value) == expected


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ([{"value": "y"}], (Y,)),
        (
            [
                {"value": "later", "label": "Ask me later"},
                {"value": "n", "style": "danger"},
                {"value": {"decision": "hold"}, "label": "Hold", "style": "primary"},
            ],
            (
                InterruptOption("later", "Ask me later"),
                InterruptOption("n", "n", "danger"),
                InterruptOption({"decision": "hold"}, "Hold", "primary"),
            ),
        ),
        # A value that is no text is labelled by its JSON.
        (
            [{"value": True}, {"value": 42}, {"value": None}, {"value": ["あ", 1]}],
            (
                InterruptOption(True, "true"),
                InterruptOption(42, "42"),
                InterruptOption(None, "null"),
                InterruptOption(["あ", 1], '["あ",1]'),
            ),
        ),
        ([{"value": "", "label": "None"}], (InterruptOption("", "None"),)),
        ([{"value": "v" * 1798}], (InterruptOption("v" * 1798, "v" * 1798),)),
        ([{"value": "y"}] * 25, (Y,) * 25),
        ("not a list", None),
        (None, None),
        ({}, None),
        ([], None),
        ([{"value": "y"}] * 26, None),
        (["not a dict"], None),
        ([{"value": "y", "emoji": True}], None),
        ([{"label": "Yes"}], None),
        # The button would have no label.
        ([{"value": ""}], None),
        # The button cannot carry it.
        ([{"value": "v" * 1799}], None),
        ([{"value": "y", "label": 42}], None),
        ([{"value": "y", "label": ""}], None),
        ([{"value": "y", "label": None}], None),
        ([{"value": "y", "style": "default"}], None),
        ([{"value": "y", "style": 42}], None),
        ([{"value": "y", "style": None}], None),
        # One that is off leaves none.
        ([{"value": "y"}, "not a dict", {"value": "n"}], None),
    ],
)
def test_parse_options(options: object, expected: tuple[InterruptOption, ...] | None):
    assert _parse_options(options) == expected


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ({}, InterruptInput("Answer", multiline=False)),
        ({"label": "都市"}, InterruptInput("都市", multiline=False)),
        ({"multiline": True}, InterruptInput("Answer", multiline=True)),
        (
            {"label": "City", "multiline": False},
            InterruptInput("City", multiline=False),
        ),
        ("not a dict", None),
        (None, None),
        ([], None),
        ({"label": ""}, None),
        ({"label": 42}, None),
        ({"label": None}, None),
        ({"multiline": "yes"}, None),
        ({"multiline": 1}, None),
        ({"multiline": None}, None),
        ({"placeholder": "hm"}, None),
    ],
)
def test_parse_input_field(spec: object, expected: InterruptInput | None):
    assert _parse_input_field(spec) == expected


@pytest.mark.parametrize(
    ("text", "limit", "expected"),
    [
        ("", 1, ""),
        ("abc", 3, "abc"),
        ("abcd", 3, "ab…"),
        ("日本語です", 4, "日本語…"),
        ("abc", 1, "…"),
        ("abc", 0, ""),
        ("abc", -1, ""),
    ],
)
def test_clip(text: str, limit: int, expected: str):
    assert _clip(text, limit) == expected


@pytest.mark.parametrize(
    ("reason", "limit", "expected"),
    [
        (None, 12, "```\nnull\n```"),
        # Its content is cut, and its fence whole.
        (None, 11, "```\nnu…\n```"),
        (None, 9, "```\n…\n```"),
        (
            ["a", {"k": "日本"}],
            100,
            '```\n[\n  "a",\n  {\n    "k": "日本"\n  }\n]\n```',
        ),
        ({"cmd": "```rm```"}, 100, '```\n{\n  "cmd": "```rm```"\n}\n```'),
    ],
)
def test_fenced_json(reason: object, limit: int, expected: str):
    assert _fenced_json(reason, limit) == expected


# --- the blocks of a question ----------------------------------------------------


def _plain(text: str) -> dict:
    return {"type": "plain_text", "text": text}


def _button(label: str, action_id: str, value: str, **style: str) -> dict:
    return {
        "type": "button",
        "text": _plain(label),
        "action_id": action_id,
        "value": value,
        **style,
    }


def _text_field(label: str, action_id: str, *, multiline: bool) -> dict:
    """The part of an input block that does not say which question it is of."""
    return {
        "type": "input",
        "dispatch_action": True,
        "label": _plain(label),
        "element": {
            "type": "plain_text_input",
            "action_id": action_id,
            "multiline": multiline,
            "dispatch_action_config": {"trigger_actions_on": ["on_enter_pressed"]},
        },
    }


FORM = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "title": "Name"},
        "size": {"type": "number", "title": "Size"},
        "ok": {"type": "boolean", "title": "OK"},
    },
    "required": ["name", "size"],
}
ASKED_FORM = QuestionForm(
    FORM,
    Form(
        (
            FormField(name="name", title="Name", kind="text", required=True),
            FormField(name="size", title="Size", kind="number", required=True),
            FormField(name="ok", title="OK", kind="boolean", required=False),
        )
    ),
)
TIMED_FORM = {
    "type": "object",
    "properties": {"at": {"type": "string", "format": "date-time"}},
}
ASKED_TIMED_FORM = QuestionForm(
    TIMED_FORM,
    Form((FormField(name="at", title="at", kind="date_time", required=False),)),
)

GO = Interrupt(id="i-1", name="q", reason="Go?")
GO_BLOCKS = [
    {"type": "markdown", "text": "Go?"},
    {
        "type": "actions",
        "block_id": "welt_interrupt_q_0_options",
        "elements": [
            _button(
                "Approve",
                "welt_interrupt_0_0",
                '{"iid":"i-1","v":true}',
                style="primary",
            ),
            _button(
                "Reject",
                "welt_interrupt_0_1",
                '{"iid":"i-1","v":false}',
                style="danger",
            ),
        ],
    },
]
# A question with every widget there is but a form.
DEPLOY = Interrupt(
    id="日本-2",
    name="q",
    reason={
        "message": "Deploy?",
        "approve": {},
        "options": [
            {"value": {"in": ["a"]}, "label": "L" * 76},
            {"value": None, "label": "None"},
        ],
        "input": {"multiline": True},
    },
)
DEPLOY_BLOCKS = [
    {"type": "markdown", "text": "Deploy?"},
    {
        "type": "actions",
        "block_id": "welt_interrupt_q_1_options",
        "elements": [
            _button(
                "Approve",
                "welt_interrupt_1_0",
                '{"iid":"日本-2","v":true}',
                style="primary",
            ),
            _button(
                "L" * 74 + "…",
                "welt_interrupt_1_1",
                '{"iid":"日本-2","v":{"in":["a"]}}',
            ),
            _button("None", "welt_interrupt_1_2", '{"iid":"日本-2","v":null}'),
        ],
    },
    {
        **_text_field("Answer", "welt_interrupt_input_日本-2", multiline=True),
        "block_id": "welt_interrupt_q_1_input",
    },
]
WHEN = Interrupt(id="i-3", name="q", reason={"message": "When?"}, form=ASKED_TIMED_FORM)
WHEN_BLOCKS = [
    {"type": "markdown", "text": "When?"},
    {
        "type": "input",
        "block_id": "welt_interrupt_f_2.0",
        "label": _plain("at"),
        "element": {"type": "datetimepicker", "action_id": "welt_form_field"},
    },
    {
        "type": "actions",
        "block_id": "welt_interrupt_f_2.actions",
        "elements": [
            _button(
                "Send",
                "welt_interrupt_form_send_2",
                '{"iid": "i-3"}',
                style="primary",
            ),
            _button("Cancel", "welt_interrupt_form_cancel_2", '{"iid": "i-3"}'),
        ],
    },
]


@pytest.mark.parametrize(
    ("interrupts", "expected"),
    [
        ([GO], GO_BLOCKS),
        ([GO, DEPLOY, WHEN], [*GO_BLOCKS, *DEPLOY_BLOCKS, *WHEN_BLOCKS]),
    ],
)
def test_build_interrupt_blocks(interrupts: list[Interrupt], expected: list[dict]):
    assert build_interrupt_blocks(interrupts) == expected


@pytest.mark.parametrize(
    ("interrupts", "bodies"),
    [
        # The questions share the 12,000 characters of Markdown in a message.
        (
            [replace(GO, reason="x" * 12_000)],
            [{"type": "markdown", "text": "x" * 12_000}],
        ),
        (
            [replace(GO, reason="x" * 12_001)],
            [{"type": "markdown", "text": "x" * 11_999 + "…"}],
        ),
        (
            [replace(GO, reason="x" * 4000)] * 3,
            [{"type": "markdown", "text": "x" * 4000}] * 3,
        ),
        (
            [replace(GO, reason="x" * 4001)] * 3,
            [{"type": "markdown", "text": "x" * 3999 + "…"}] * 3,
        ),
        (
            [replace(GO, reason="x" * 481)] * 25,
            [{"type": "markdown", "text": "x" * 479 + "…"}] * 25,
        ),
    ],
)
def test_build_interrupt_blocks_share_the_markdown(
    interrupts: list[Interrupt], bodies: list[dict]
):
    blocks = build_interrupt_blocks(interrupts)

    assert isinstance(blocks, list)
    # Each question is a body and a row of buttons.
    assert blocks[::2] == bodies


BOTH = Interrupt(
    id="i-1", name="q", reason={"message": "Which?", "approve": {}, "input": {}}
)


@pytest.mark.parametrize("interrupts", [[GO] * 25, [GO, *[BOTH] * 16]])
def test_build_interrupt_blocks_that_fill_a_message(interrupts: list[Interrupt]):
    blocks = build_interrupt_blocks(interrupts)

    assert isinstance(blocks, list)
    assert len(blocks) == 50


@pytest.mark.parametrize(
    ("interrupts", "says"),
    [
        (
            [BOTH] * 17,
            "17 interrupts need 51 blocks, more than the 50 one Slack message holds",
        ),
        (
            [GO] * 26,
            "26 interrupts need 52 blocks, more than the 50 one Slack message holds",
        ),
    ],
)
def test_build_interrupt_blocks_of_more_than_a_message(
    interrupts: list[Interrupt], says: str
):
    refused = build_interrupt_blocks(interrupts)

    assert isinstance(refused, ValueError)
    assert str(refused) == says


BRANCHES = Interrupt(
    id="i-1",
    name="q",
    reason={
        "message": "Which?",
        "options": [
            {"value": "a", "label": "x" * 80 + "a"},
            {"value": "n", "label": "None"},
            {"value": "b", "label": "x" * 80 + "b"},
        ],
    },
)


def _which(options: list[dict]) -> Interrupt:
    return Interrupt(
        id="i-1", name="q", reason={"message": "Which?", "options": options}
    )


@pytest.mark.parametrize(
    ("interrupts", "second"),
    [
        # Choices whose buttons read alike are listed ahead of the buttons.
        (
            [
                _which(
                    [{"value": 1, "label": "x" * 76}, {"value": 2, "label": "x" * 77}]
                )
            ],
            "section",
        ),
        (
            [
                _which(
                    [{"value": 1, "label": "x" * 75}, {"value": 2, "label": "x" * 76}]
                )
            ],
            "actions",
        ),
        # The list has to fit in 50 blocks.
        ([BRANCHES, *[GO] * 23], "section"),
        ([BRANCHES, *[GO] * 24], "actions"),
        # It has to fit in what Slack takes: about 13,000 bytes, a kana being 6.
        (
            [
                _which(
                    [
                        {"value": 1, "label": "x" * 1700},
                        {"value": 2, "label": "x" * 1701},
                    ]
                    * 3
                )
            ],
            "section",
        ),
        (
            [
                _which(
                    [
                        {"value": 1, "label": "x" * 1700},
                        {"value": 2, "label": "x" * 1701},
                    ]
                    * 4
                )
            ],
            "actions",
        ),
        (
            [
                _which(
                    [
                        {"value": 1, "label": "あ" * 600},
                        {"value": 2, "label": "あ" * 601},
                    ]
                )
            ],
            "section",
        ),
        (
            [
                _which(
                    [
                        {"value": 1, "label": "あ" * 1100},
                        {"value": 2, "label": "あ" * 1101},
                    ]
                )
            ],
            "actions",
        ),
    ],
)
def test_build_interrupt_blocks_list_alike_choices_where_there_is_room(
    interrupts: list[Interrupt], second: str
):
    blocks = build_interrupt_blocks(interrupts)

    assert isinstance(blocks, list)
    assert blocks[1]["type"] == second


@pytest.mark.parametrize(
    "interrupts",
    [
        # The longest ID there is, with the longest value a button is given.
        [
            Interrupt(
                id="i" * 128,
                name="q",
                reason={"message": "Which?", "options": [{"value": "x" * 1798}]},
            )
        ],
    ],
)
def test_build_interrupt_blocks_put_no_more_in_a_button_than_slack_takes(
    interrupts: list[Interrupt],
):
    blocks = build_interrupt_blocks(interrupts)

    assert isinstance(blocks, list)
    assert len(blocks[1]["elements"][0]["value"]) <= 2000


@pytest.mark.parametrize(
    ("interrupts", "lists_alike", "expected"),
    [
        ([], True, []),
        ([GO, DEPLOY, WHEN], True, [*GO_BLOCKS, *DEPLOY_BLOCKS, *WHEN_BLOCKS]),
        # A list says each choice whole, and each button which one it is.
        (
            [BRANCHES],
            True,
            [
                {"type": "markdown", "text": "Which?"},
                {
                    "type": "section",
                    "text": _plain(
                        "1. " + "x" * 80 + "a\n2. None\n3. " + "x" * 80 + "b"
                    ),
                },
                {
                    "type": "actions",
                    "block_id": "welt_interrupt_q_0_options",
                    "elements": [
                        _button(
                            "1. " + "x" * 71 + "…",
                            "welt_interrupt_0_0",
                            '{"iid":"i-1","v":"a"}',
                        ),
                        _button(
                            "2. None", "welt_interrupt_0_1", '{"iid":"i-1","v":"n"}'
                        ),
                        _button(
                            "3. " + "x" * 71 + "…",
                            "welt_interrupt_0_2",
                            '{"iid":"i-1","v":"b"}',
                        ),
                    ],
                },
            ],
        ),
        (
            [BRANCHES],
            False,
            [
                {"type": "markdown", "text": "Which?"},
                {
                    "type": "actions",
                    "block_id": "welt_interrupt_q_0_options",
                    "elements": [
                        _button(
                            "x" * 74 + "…",
                            "welt_interrupt_0_0",
                            '{"iid":"i-1","v":"a"}',
                        ),
                        _button("None", "welt_interrupt_0_1", '{"iid":"i-1","v":"n"}'),
                        _button(
                            "x" * 74 + "…",
                            "welt_interrupt_0_2",
                            '{"iid":"i-1","v":"b"}',
                        ),
                    ],
                },
            ],
        ),
        # Slack caps the label of a text field at 2,000 characters.
        (
            [
                Interrupt(
                    id="i-1",
                    name="q",
                    reason={"message": "Where?", "input": {"label": "x" * 2001}},
                )
            ],
            True,
            [
                {"type": "markdown", "text": "Where?"},
                {
                    **_text_field(
                        "x" * 1999 + "…", "welt_interrupt_input_i-1", multiline=False
                    ),
                    "block_id": "welt_interrupt_q_0_input",
                },
            ],
        ),
    ],
)
def test_build_question_blocks(
    interrupts: list[Interrupt], lists_alike: bool, expected: list[dict]
):
    assert _build_question_blocks(interrupts, lists_alike=lists_alike) == expected


A76 = InterruptOption("a", "x" * 76)
B77 = InterruptOption("b", "x" * 77)
LATER = InterruptOption("later", "Later")


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ([], False),
        ([A76, B77], True),
        ([A76, LATER, B77], True),
        # A label may read as another does once cut.
        ([A76, InterruptOption("c", "x" * 74 + "…")], True),
        # A label of 75 characters is not cut.
        ([InterruptOption("a", "x" * 75), InterruptOption("b", "x" * 74 + "y")], False),
        ([A76, LATER], False),
        # A list would not tell these apart either.
        ([A76, InterruptOption("b", "x" * 76)], False),
        ([LATER, LATER], False),
    ],
)
def test_are_labels_alike(options: list[InterruptOption], expected: bool):
    assert _are_labels_alike(options) is expected


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ([], ()),
        (
            [APPROVE, B77],
            (
                InterruptOption(True, "1. Approve", "primary"),
                InterruptOption("b", "2. " + "x" * 77),
            ),
        ),
    ],
)
def test_number_options(
    options: list[InterruptOption], expected: tuple[InterruptOption, ...]
):
    assert _number_options(options) == expected


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ([], []),
        (
            [
                InterruptOption(1, "1. Tokyo & <b>*x*"),
                InterruptOption(2, "2. 東京", "danger"),
            ],
            [{"type": "section", "text": _plain("1. Tokyo & <b>*x*\n2. 東京")}],
        ),
        # A block holds 3,000 characters, the line breaks included.
        (
            [InterruptOption(1, "a" * 1499), InterruptOption(2, "b" * 1500)],
            [{"type": "section", "text": _plain("a" * 1499 + "\n" + "b" * 1500)}],
        ),
        (
            [InterruptOption(1, "a" * 1500), InterruptOption(2, "b" * 1500)],
            [
                {"type": "section", "text": _plain("a" * 1500)},
                {"type": "section", "text": _plain("b" * 1500)},
            ],
        ),
        (
            [InterruptOption(1, "a" * 3000), LATER, LATER],
            [
                {"type": "section", "text": _plain("a" * 3000)},
                {"type": "section", "text": _plain("Later\nLater")},
            ],
        ),
        (
            [InterruptOption(1, "a" * 3001)],
            [{"type": "section", "text": _plain("a" * 2999 + "…")}],
        ),
    ],
)
def test_list_options(options: list[InterruptOption], expected: list[dict]):
    assert _list_options(options) == expected


@pytest.mark.parametrize(
    ("interrupt_id", "form", "index", "expected"),
    [
        ("i-3", ASKED_TIMED_FORM, 2, WHEN_BLOCKS[1:]),
        (
            "日本-1",
            ASKED_FORM,
            10,
            [
                {
                    "type": "input",
                    "block_id": "welt_interrupt_f_10.0",
                    "label": _plain("Name (required)"),
                    "element": {
                        "type": "plain_text_input",
                        "action_id": "welt_form_field",
                    },
                },
                {
                    "type": "input",
                    "block_id": "welt_interrupt_f_10.1",
                    "label": _plain("Size (required)"),
                    "hint": _plain("A number."),
                    "element": {
                        "type": "plain_text_input",
                        "action_id": "welt_form_field",
                    },
                },
                {
                    "type": "input",
                    "block_id": "welt_interrupt_f_10.2",
                    "label": _plain("OK"),
                    "element": {
                        "type": "radio_buttons",
                        "action_id": "welt_form_field",
                        "options": [
                            {"text": _plain("Yes"), "value": "true"},
                            {"text": _plain("No"), "value": "false"},
                        ],
                    },
                },
                {
                    "type": "actions",
                    "block_id": "welt_interrupt_f_10.actions",
                    "elements": [
                        _button(
                            "Send",
                            "welt_interrupt_form_send_10",
                            '{"iid": "日本-1"}',
                            style="primary",
                        ),
                        _button(
                            "Cancel",
                            "welt_interrupt_form_cancel_10",
                            '{"iid": "日本-1"}',
                        ),
                    ],
                },
            ],
        ),
    ],
)
def test_form_blocks(
    interrupt_id: str, form: QuestionForm, index: int, expected: list[dict]
):
    assert _form_blocks(interrupt_id, form, index) == expected


@pytest.mark.parametrize(
    ("index", "expected"),
    [(0, "welt_interrupt_f_0"), (1, "welt_interrupt_f_1"), (10, "welt_interrupt_f_10")],
)
def test_form_id(index: int, expected: str):
    assert _form_id(index) == expected


# --- reading a press -------------------------------------------------------------


def _pressed(action_id: object, value: object) -> dict:
    return {"type": "button", "action_id": action_id, "value": value}


def _typed(action_id: object, value: object) -> dict:
    return {"type": "plain_text_input", "action_id": action_id, "value": value}


@pytest.mark.parametrize(
    ("action", "expected"),
    [
        (
            _pressed("welt_interrupt_0_1", '{"iid":"i-1","v":"y"}'),
            PressedWidget("i-1", "y", "option"),
        ),
        (
            _pressed("welt_interrupt_form_send_0", '{"iid": "i-1"}'),
            PressedWidget("i-1", None, "form"),
        ),
        (
            _pressed("welt_interrupt_form_cancel_10", '{"iid": "i-1"}'),
            PressedWidget("i-1", None, "cancel"),
        ),
        # Typed text is that, whatever it reads like.
        (
            _typed("welt_interrupt_input_日本-3", '{"iid":"i-9","v":1}'),
            PressedWidget("日本-3", '{"iid":"i-9","v":1}', "input"),
        ),
        (
            _typed("welt_interrupt_input_i-1", " "),
            PressedWidget("i-1", " ", "input"),
        ),
        # What carries no answer.
        (_pressed("welt_interrupt_0_0", "not json"), None),
        (_pressed("welt_interrupt_0_0", ""), None),
        (_pressed("welt_interrupt_0_0", 42), None),
        (_pressed("welt_interrupt_0_0", None), None),
        (_pressed("welt_interrupt_form_send_0", '{"v": "y"}'), None),
        (_pressed("welt_interrupt_form_cancel_0", "[]"), None),
        (_pressed(42, '{"iid":"i-1","v":1}'), None),
        (_pressed(None, '{"iid":"i-1","v":1}'), None),
        (_typed("welt_interrupt_input_i-1", ""), None),
        (_typed("welt_interrupt_input_i-1", None), None),
        # A field that names no question of Welt's.
        (_typed("welt_interrupt_input_", "x"), None),
        (_typed("other_input", "x"), None),
        (_typed("x_welt_interrupt_input_i-1", "x"), None),
        (_typed(42, "x"), None),
        ({}, None),
        (None, None),
        ("not a dict", None),
        ([], None),
        (7, None),
    ],
)
def test_read_pressed_widget(action: object, expected: PressedWidget | None):
    assert read_pressed_widget(action) == expected


@pytest.mark.parametrize(
    ("value", "source", "expected"),
    [
        ('{"iid": "i-1"}', "form", PressedWidget("i-1", None, "form")),
        ('{"iid": "日本"}', "cancel", PressedWidget("日本", None, "cancel")),
        ('{"iid": "i-1", "v": "y"}', "form", PressedWidget("i-1", None, "form")),
        ("", "form", None),
        ("{", "form", None),
        ("[]", "form", None),
        ("{}", "form", None),
        ('"i-1"', "form", None),
        ('{"iid": ""}', "form", None),
        ('{"iid": 1}', "form", None),
    ],
)
def test_read_form_button(
    value: str, source: AnswerSource, expected: PressedWidget | None
):
    assert _read_form_button(value, source) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('{"iid":"i-1","v":"y"}', PressedWidget("i-1", "y", "option")),
        ('{"iid": "日本", "v": "日本"}', PressedWidget("日本", "日本", "option")),
        ('{"iid":"i-1","v":true}', PressedWidget("i-1", True, "option")),
        ('{"iid":"i-1","v":1}', PressedWidget("i-1", 1, "option")),
        ('{"iid":"i-1","v":""}', PressedWidget("i-1", "", "option")),
        ('{"iid":"i-1","v":null}', PressedWidget("i-1", None, "option")),
        (
            '{"iid":"i-1","v":{"in":["a",null]}}',
            PressedWidget("i-1", {"in": ["a", None]}, "option"),
        ),
        ('{"iid":"i-1"}', None),
        ('{"v":"y"}', None),
        ('{"iid":"","v":"y"}', None),
        ('{"iid":null,"v":"y"}', None),
        ('{"iid":1,"v":"y"}', None),
        ("", None),
        ("{", None),
        ("[]", None),
        ('"i-1"', None),
        # It is nested deeper than Python reads.
        ("[" * 200_000, None),
    ],
)
def test_read_option_button(value: str, expected: PressedWidget | None):
    # Written out, a true is told from a 1.
    assert repr(_read_option_button(value)) == repr(expected)


MESSAGE = {
    "ts": "2.0",
    "thread_ts": "1.0",
    "text": "Go?",
    "blocks": [{"type": "divider"}],
}
PRESSED = _pressed("welt_interrupt_0_0", '{"iid":"i-1","v":"y"}')


@pytest.mark.parametrize(
    ("body", "action", "channel_id", "user_id", "expected"),
    [
        (
            {"message": MESSAGE, "state": {"values": {}}},
            PRESSED,
            "C1",
            "U1",
            Press(
                channel_id="C1",
                user_id="U1",
                message_ts="2.0",
                thread_ts="1.0",
                message=MESSAGE,
                blocks=[{"type": "divider"}],
                action_id="welt_interrupt_0_0",
                widget=PressedWidget("i-1", "y", "option"),
                fields={"values": {}},
            ),
        ),
        (
            {"message": MESSAGE},
            _pressed("welt_interrupt_form_cancel_0", '{"iid": "i-1"}'),
            "C1",
            "U1",
            Press(
                channel_id="C1",
                user_id="U1",
                message_ts="2.0",
                thread_ts="1.0",
                message=MESSAGE,
                blocks=[{"type": "divider"}],
                action_id="welt_interrupt_form_cancel_0",
                widget=PressedWidget("i-1", None, "cancel"),
                fields=None,
            ),
        ),
        ({"message": MESSAGE}, PRESSED, None, "U1", "without a channel or a user"),
        ({"message": MESSAGE}, PRESSED, "C1", None, "without a channel or a user"),
        ({}, PRESSED, "C1", "U1", "that carried no message"),
        ({"message": "x"}, PRESSED, "C1", "U1", "that carried no message"),
        ({"message": []}, PRESSED, "C1", "U1", "that carried no message"),
        (
            {"message": {**MESSAGE, "ts": None}},
            PRESSED,
            "C1",
            "U1",
            "without message timestamps",
        ),
        (
            {"message": {**MESSAGE, "thread_ts": 1.0}},
            PRESSED,
            "C1",
            "U1",
            "without message timestamps",
        ),
        ({"message": MESSAGE}, _pressed(7, "x"), "C1", "U1", "without an action id"),
        ({"message": MESSAGE}, None, "C1", "U1", "without an action id"),
        (
            {"message": MESSAGE},
            _pressed("welt_interrupt_0_0", ""),
            "C1",
            "U1",
            "with an unreadable answer",
        ),
        (
            {"message": MESSAGE},
            _pressed("welt_interrupt_0_0", 7),
            "C1",
            "U1",
            "with an unreadable answer",
        ),
        (
            {"message": {**MESSAGE, "blocks": None}},
            PRESSED,
            "C1",
            "U1",
            "whose message has no blocks",
        ),
        (
            {"message": {**MESSAGE, "blocks": [None]}},
            PRESSED,
            "C1",
            "U1",
            "whose message has no blocks",
        ),
    ],
)
def test_read_press(
    body: dict,
    action: object,
    channel_id: str | None,
    user_id: str | None,
    expected: Press | str,
):
    read = read_press(body, action, channel_id=channel_id, user_id=user_id)

    assert read == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ([], True),
        ([{"type": "divider"}, {}], True),
        ([{"type": "divider"}, "x"], False),
        ([None], False),
        (({"type": "divider"},), False),
        ({"type": "divider"}, False),
        (None, False),
        ("x", False),
        (7, False),
    ],
)
def test_are_blocks(value: object, expected: bool):
    assert _are_blocks(value) is expected


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        ([{"ts": "1.0"}, {"ts": "2.0", "text": "Go?"}], {"ts": "2.0", "text": "Go?"}),
        ([None, "x", {"ts": 2.0}, {}, {"ts": "2.0"}], {"ts": "2.0"}),
        ([{"ts": "1.0"}, {"ts": 2.0}], None),
        ([], None),
        (None, None),
        ({"ts": "2.0"}, None),
        ("2.0", None),
        (7, None),
    ],
)
def test_find_message(messages: object, expected: dict | None):
    assert find_message(messages, "2.0") == expected


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        ({"id": "U1", "tz": "Asia/Tokyo"}, "Asia/Tokyo"),
        ({"tz": ""}, ""),
        ({"tz": None}, None),
        ({"tz": 9}, None),
        ({}, None),
        (None, None),
        ("Asia/Tokyo", None),
        ([], None),
    ],
)
def test_read_time_zone(user: object, expected: str | None):
    assert read_time_zone(user) == expected


# --- what a message has asked and collected --------------------------------------


def _metadata(payload: object) -> dict:
    return {"event_type": "welt_interrupt", "event_payload": payload}


SPAN = ThreadSpan(newest_ts="1700000000.000200", oldest_ts="1700000000.000100")
HELD = cast("AguiMessage", {"id": "a", "role": "user", "content": "日本"})
LARGE = cast("AguiMessage", {"id": "a", "role": "user", "content": "x" * 5000})
# Two questions, with nothing answered and nothing held.
EMPTY = CollectionState(pending=("i-1", "i-2"), answers={}, agui_thread_id="t")
EMPTY_PAYLOAD = {"pending": ["i-1", "i-2"], "answers": {}, "agui_thread_id": "t"}
FULL = CollectionState(
    pending=("i-1", "日本-2"),
    answers={
        "日本-2": Answer({"a": ["b", None]}, "form", "U1"),
        "i-1": Answer(None, "cancel", "U2"),
    },
    agui_thread_id="日本",
    agui_messages=(HELD,),
    agui_messages_key="paused-runs/1.json",
    agui_answer_fields={"i-1": "name"},
    agui_forms={"日本-2": ASKED_FORM},
    agui_span=SPAN,
)
FULL_PAYLOAD = {
    "pending": ["i-1", "日本-2"],
    "answers": {
        "日本-2": {"value": {"a": ["b", None]}, "source": "form", "user": "U1"},
        "i-1": {"value": None, "source": "cancel", "user": "U2"},
    },
    "agui_thread_id": "日本",
    "agui_messages": [{"id": "a", "role": "user", "content": "日本"}],
    "agui_messages_key": "paused-runs/1.json",
    "agui_answer_fields": {"i-1": "name"},
    "agui_forms": {"日本-2": FORM},
    "agui_span": {
        "newest_ts": "1700000000.000200",
        "oldest_ts": "1700000000.000100",
    },
}


@pytest.mark.parametrize(
    ("interrupts", "messages", "span", "expected"),
    [
        ([GO], (), None, CollectionState(("i-1",), {}, "t")),
        (
            [GO, Interrupt(id="i-2", name="q", reason=None, answer_field="name"), WHEN],
            (HELD,),
            SPAN,
            CollectionState(
                pending=("i-1", "i-2", "i-3"),
                answers={},
                agui_thread_id="t",
                agui_messages=(HELD,),
                agui_answer_fields={"i-2": "name"},
                agui_forms={"i-3": ASKED_TIMED_FORM},
                agui_span=SPAN,
            ),
        ),
    ],
)
def test_initial_collection_state(
    interrupts: list[Interrupt],
    messages: tuple[AguiMessage, ...],
    span: ThreadSpan | None,
    expected: CollectionState,
):
    state = initial_collection_state(
        interrupts, agui_thread_id="t", agui_messages=messages, agui_span=span
    )

    assert state == expected


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        # What is empty is left out.
        (EMPTY, _metadata(EMPTY_PAYLOAD)),
        (FULL, _metadata(FULL_PAYLOAD)),
        (
            replace(EMPTY, agui_span=ThreadSpan(newest_ts="1.2")),
            _metadata(
                {**EMPTY_PAYLOAD, "agui_span": {"newest_ts": "1.2", "oldest_ts": None}}
            ),
        ),
    ],
)
def test_collection_metadata(state: CollectionState, expected: dict):
    assert _collection_metadata(state) == expected


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ({"text": "?", "metadata": _metadata(EMPTY_PAYLOAD)}, EMPTY),
        ({"metadata": _metadata(FULL_PAYLOAD)}, FULL),
        # An answer that is off leaves its question open, and the others kept.
        (
            {
                "metadata": _metadata(
                    {
                        **EMPTY_PAYLOAD,
                        "answers": {
                            "i-1": {"value": "y", "source": "button", "user": "U1"},
                            "i-2": {"value": "y", "source": "option", "user": "U1"},
                        },
                    }
                )
            },
            replace(EMPTY, answers={"i-2": Answer("y", "option", "U1")}),
        ),
        # What a message without a state holds, or one that is off.
        ({"metadata": _metadata({"answers": {}, "agui_thread_id": "t"})}, None),
        ({"metadata": _metadata({**EMPTY_PAYLOAD, "pending": []})}, None),
        ({"metadata": _metadata({"pending": ["i-1"], "agui_thread_id": "t"})}, None),
        ({"metadata": _metadata({**EMPTY_PAYLOAD, "answers": None})}, None),
        ({"metadata": _metadata({**EMPTY_PAYLOAD, "answers": []})}, None),
        ({"metadata": _metadata({**EMPTY_PAYLOAD, "agui_messages": [None]})}, None),
        # Questions asked before Welt spoke AG-UI have no thread to answer on.
        ({"metadata": _metadata({"pending": ["i-1"], "answers": {}})}, None),
        ({"metadata": _metadata({**EMPTY_PAYLOAD, "agui_thread_id": None})}, None),
        ({"metadata": _metadata({**EMPTY_PAYLOAD, "agui_thread_id": ""})}, None),
        ({"metadata": _metadata({**EMPTY_PAYLOAD, "agui_thread_id": 1})}, None),
        ({"metadata": {"event_type": "other", "event_payload": EMPTY_PAYLOAD}}, None),
        ({"metadata": {"event_payload": EMPTY_PAYLOAD}}, None),
        ({"metadata": {"event_type": "welt_interrupt"}}, None),
        ({"metadata": _metadata("x")}, None),
        ({"metadata": "not a dict"}, None),
        ({"metadata": None}, None),
        ({}, None),
        (None, None),
        ("not a dict", None),
    ],
)
def test_parse_collection_state(message: object, expected: CollectionState | None):
    assert parse_collection_state(message) == expected


@pytest.mark.parametrize(
    ("pending", "expected"),
    [
        (["i-2", "i-1"], ("i-2", "i-1")),
        ([], None),
        (["i-1", None], None),
        (["", "i-1"], None),
        ([7], None),
        ([["i-1"]], None),
        (None, None),
        ("i-1", None),
        ({"i-1": 1}, None),
        (("i-1",), None),
    ],
)
def test_parsed_pending(pending: object, expected: tuple[str, ...] | None):
    assert _parsed_pending(pending) == expected


# A state of nothing but what is kept of a run.
KEPT = CollectionState(pending=(), answers={}, agui_thread_id="")


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({}, KEPT),
        (
            FULL_PAYLOAD,
            CollectionState(
                pending=(),
                answers={},
                agui_thread_id="",
                agui_messages=(HELD,),
                agui_messages_key="paused-runs/1.json",
                agui_answer_fields={"i-1": "name"},
                agui_forms={"日本-2": ASKED_FORM},
                agui_span=SPAN,
            ),
        ),
        ({"agui_messages_key": None, "agui_span": None}, KEPT),
        (
            {"agui_span": {"newest_ts": "1.2", "oldest_ts": None}},
            replace(KEPT, agui_span=ThreadSpan("1.2")),
        ),
        # A run is resumed with all it stopped on, or not at all.
        ({"agui_messages": None}, None),
        ({"agui_messages": {}}, None),
        ({"agui_messages": [HELD, None]}, None),
        ({"agui_messages": [{"role": "user"}]}, None),
        ({"agui_messages": [{"id": "a"}]}, None),
        ({"agui_messages_key": 7}, None),
        ({"agui_messages_key": ["k"]}, None),
        ({"agui_answer_fields": None}, None),
        ({"agui_answer_fields": []}, None),
        ({"agui_answer_fields": {"i-1": "name", "i-2": 7}}, None),
        ({"agui_answer_fields": {"i-1": None}}, None),
        ({"agui_forms": None}, None),
        ({"agui_forms": {"i-1": {"type": "array"}}}, None),
        ({"agui_span": 7}, None),
        ({"agui_span": {}}, None),
        ({"agui_span": "1.2"}, None),
        ({"agui_span": {"newest_ts": "x"}}, None),
        ({"agui_span": {"oldest_ts": "1.2"}}, None),
    ],
)
def test_parsed_run(state: dict, expected: CollectionState | None):
    assert _parsed_run(state) == expected


@pytest.mark.parametrize(
    ("schemas", "expected"),
    [
        ({}, {}),
        (
            {"i-1": FORM, "i-3": TIMED_FORM},
            {"i-1": ASKED_FORM, "i-3": ASKED_TIMED_FORM},
        ),
        ({"i-1": FORM, "i-2": None}, None),
        ({"i-1": FORM, "i-2": "x"}, None),
        ({"i-1": {}}, None),
        ({"i-1": {"type": "array"}}, None),
        ({"i-1": {"type": "object"}}, None),
        (None, None),
        ([], None),
        ("x", None),
        (7, None),
    ],
)
def test_parsed_forms(schemas: object, expected: dict[str, QuestionForm] | None):
    assert _parsed_forms(schemas) == expected


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        ({}, {}),
        (
            {
                "i-1": {"value": None, "source": "option", "user": "U1"},
                "i-2": {"value": "日本", "source": "input", "user": "U2"},
                "i-3": {"value": {"a": 1}, "source": "form", "user": "U1"},
                "i-4": {"value": None, "source": "cancel", "user": "U1"},
            },
            {
                "i-1": Answer(None, "option", "U1"),
                "i-2": Answer("日本", "input", "U2"),
                "i-3": Answer({"a": 1}, "form", "U1"),
                "i-4": Answer(None, "cancel", "U1"),
            },
        ),
        # One that is off is left out.
        (
            {
                "i-1": "y",
                "i-2": {"value": "y", "source": "option", "user": "U1"},
                "i-3": None,
            },
            {"i-2": Answer("y", "option", "U1")},
        ),
        ({"i-1": {}}, {}),
        ({"i-1": {"source": "option", "user": "U1"}}, {}),
        ({"i-1": {"value": "y", "user": "U1"}}, {}),
        ({"i-1": {"value": "y", "source": "option"}}, {}),
        ({"i-1": {"value": "y", "source": "button", "user": "U1"}}, {}),
        ({"i-1": {"value": "y", "source": "option", "user": None}}, {}),
        ({"i-1": {"value": "y", "source": "option", "user": 1}}, {}),
        ({7: {"value": "y", "source": "option", "user": "U1"}}, {}),
    ],
)
def test_parsed_answers(answers: dict, expected: dict[str, Answer]):
    assert _parsed_answers(answers) == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("option", "option"),
        ("input", "input"),
        ("form", "form"),
        ("cancel", "cancel"),
        ("button", None),
        ("OPTION", None),
        ("", None),
        (None, None),
        (7, None),
        (["option"], None),
        ({}, None),
    ],
)
def test_parsed_source(source: object, expected: AnswerSource | None):
    assert _parsed_source(source) == expected


ONE = Answer("y", "option", "U1")


@pytest.mark.parametrize(
    ("state", "interrupt_id", "value", "source", "expected"),
    [
        (
            EMPTY,
            "i-1",
            True,
            "option",
            replace(EMPTY, answers={"i-1": Answer(True, "option", "U2")}),
        ),
        # The answers to other questions stay.
        (
            replace(EMPTY, answers={"i-1": ONE}),
            "i-2",
            "日本",
            "input",
            replace(EMPTY, answers={"i-1": ONE, "i-2": Answer("日本", "input", "U2")}),
        ),
        # A later answer replaces the earlier.
        (
            replace(EMPTY, answers={"i-1": ONE}),
            "i-1",
            {"a": 1},
            "form",
            replace(EMPTY, answers={"i-1": Answer({"a": 1}, "form", "U2")}),
        ),
        (
            replace(EMPTY, answers={"i-1": ONE}),
            "i-1",
            None,
            "cancel",
            replace(EMPTY, answers={"i-1": Answer(None, "cancel", "U2")}),
        ),
        # It is not asked here.
        (EMPTY, "i-9", "y", "option", None),
        (EMPTY, "", "y", "option", None),
    ],
)
def test_record_answer(
    state: CollectionState,
    interrupt_id: str,
    value: object,
    source: AnswerSource,
    expected: CollectionState | None,
):
    updated = record_answer(
        state, interrupt_id=interrupt_id, value=value, source=source, user_id="U2"
    )

    assert updated == expected


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (EMPTY, False),
        (replace(EMPTY, answers={"i-1": ONE}), False),
        (replace(EMPTY, answers={"i-2": ONE}), False),
        (replace(EMPTY, answers={"i-1": ONE, "i-9": ONE}), False),
        (
            replace(EMPTY, answers={"i-2": Answer(None, "cancel", "U1"), "i-1": ONE}),
            True,
        ),
        (replace(EMPTY, answers={"i-1": ONE, "i-2": ONE, "i-9": ONE}), True),
    ],
)
def test_is_fully_answered(state: CollectionState, expected: bool):
    assert is_fully_answered(state) is expected


# These forms are not asked here, so their fields do not matter.
ASKED_MAYBE_NUMBER = QuestionForm(
    {"type": "object", "properties": {"n": {"type": ["integer", "null"]}}}, Form()
)
ASKED_NUMBER = QuestionForm({"type": "integer"}, Form())


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (EMPTY, {}),
        # They go in the order they were asked in, each as its question takes it.
        (
            CollectionState(
                pending=("i-1", "i-2", "i-3", "i-4"),
                answers={
                    "i-4": Answer({}, "form", "U1"),
                    "i-3": Answer(None, "cancel", "U1"),
                    "i-2": Answer("山田", "input", "U1"),
                    "i-1": Answer({"approved": True}, "option", "U1"),
                },
                agui_thread_id="t",
                agui_answer_fields={"i-1": "x", "i-2": "name"},
                agui_forms={"i-4": ASKED_MAYBE_NUMBER},
            ),
            {
                "i-1": {"approved": True},
                "i-2": {"name": "山田"},
                "i-3": CANCELLED,
                "i-4": {"n": None},
            },
        ),
        # A question that is still open has none, and one not asked here either.
        (replace(EMPTY, answers={"i-2": ONE, "i-9": ONE}), {"i-2": "y"}),
    ],
)
def test_build_agui_answers(state: CollectionState, expected: dict[str, object]):
    # As a list, the order counts too.
    assert list(build_agui_answers(state).items()) == list(expected.items())


@pytest.mark.parametrize(
    ("answer", "answer_field", "form", "expected"),
    [
        (Answer(None, "option", "U1"), None, None, None),
        (
            Answer({"approved": False}, "option", "U1"),
            "name",
            None,
            {"approved": False},
        ),
        # A typed answer goes into the field its question takes, if any.
        (Answer("x", "input", "U1"), "name", None, {"name": "x"}),
        (Answer("x", "input", "U1"), None, None, "x"),
        (Answer(None, "cancel", "U1"), "name", ASKED_FORM, CANCELLED),
        # A form's fields make up what its schema asks for.
        (
            Answer({"name": "a", "size": 1}, "form", "U1"),
            None,
            ASKED_FORM,
            {"name": "a", "size": 1},
        ),
        (Answer({}, "form", "U1"), None, ASKED_MAYBE_NUMBER, {"n": None}),
        (Answer({"n": 3}, "form", "U1"), None, ASKED_MAYBE_NUMBER, {"n": 3}),
        (Answer({"Answer": 3}, "form", "U1"), None, ASKED_NUMBER, 3),
        (Answer({"n": 3}, "form", "U1"), None, None, {"n": 3}),
        (Answer("x", "form", "U1"), None, ASKED_FORM, "x"),
    ],
)
def test_build_agui_answer(
    answer: Answer,
    answer_field: str | None,
    form: QuestionForm | None,
    expected: object,
):
    built = _build_agui_answer(answer, answer_field=answer_field, form=form)

    assert built == expected


# --- what the metadata has room for ----------------------------------------------


def _call(call_id: str, arguments: str = "{}") -> ToolCall:
    return {"id": call_id, "function": {"name": "send", "arguments": arguments}}


def _calling(*calls: ToolCall) -> AguiMessage:
    return {"id": "a-1", "role": "assistant", "toolCalls": [*calls]}


RESULT: AguiMessage = {"id": "r-1", "role": "tool", "toolCallId": "c-1"}
WAITING = _calling(_call("c-2"))
LARGE_WAITING = _calling(_call("c-2", "x" * 5000))
# What ag-ui-openai-agents needs back with a call is in its metadata.
SIGNED_CALL = cast(
    "ToolCall", {**_call("c-2"), "metadata": {"ag-ui": {"heldCall": "s"}}}
)


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        ([], ()),
        ([HELD], ()),
        ([_calling(_call("c-1"))], (_calling(_call("c-1")),)),
        ([_calling(_call("c-1")), RESULT], ()),
        # Of several calls, those that wait are kept, as they came.
        (
            [HELD, _calling(_call("c-1"), SIGNED_CALL), RESULT],
            (_calling(SIGNED_CALL),),
        ),
        (
            [
                _calling(_call("c-1")),
                {"id": "a-2", "role": "assistant", "toolCalls": [_call("c-2")]},
                {"id": "a-3", "role": "assistant", "toolCalls": [_call("c-3")]},
                RESULT,
            ],
            (
                {"id": "a-2", "role": "assistant", "toolCalls": [_call("c-2")]},
                {"id": "a-3", "role": "assistant", "toolCalls": [_call("c-3")]},
            ),
        ),
        # The rest of the message is not.
        (
            [
                {
                    "id": "a-1",
                    "role": "assistant",
                    "content": "Let me see.",
                    "toolCalls": [_call("c-1")],
                }
            ],
            (_calling(_call("c-1")),),
        ),
        ([{"id": "a-1", "role": "assistant", "toolCalls": None}], ()),
    ],
)
def test_open_calls(messages: list[AguiMessage], expected: tuple[AguiMessage, ...]):
    assert open_calls(messages) == expected


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (EMPTY, _metadata(EMPTY_PAYLOAD)),
        (FULL, _metadata(FULL_PAYLOAD)),
        # What does not fit gives way: first to the calls that wait for a
        # result, and then to nothing.
        (
            replace(
                EMPTY,
                agui_messages=(LARGE, _calling(_call("c-1"), _call("c-2")), RESULT),
            ),
            _metadata({**EMPTY_PAYLOAD, "agui_messages": [WAITING]}),
        ),
        (replace(EMPTY, agui_messages=(LARGE,)), _metadata(EMPTY_PAYLOAD)),
        (
            replace(EMPTY, agui_messages=(HELD, LARGE_WAITING)),
            _metadata(EMPTY_PAYLOAD),
        ),
    ],
)
def test_build_collection_metadata(state: CollectionState, expected: dict):
    assert build_collection_metadata(state) == expected


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (EMPTY, True),
        # Slack takes 4,000 bytes of it, 106 of which are there without a thread.
        (replace(EMPTY, agui_thread_id="x" * 3894), True),
        (replace(EMPTY, agui_thread_id="x" * 3895), False),
        # It counts a slash as two, and a kana as six.
        (replace(EMPTY, agui_thread_id="/" * 1947), True),
        (replace(EMPTY, agui_thread_id="/" * 1948), False),
        (replace(EMPTY, agui_thread_id="あ" * 649), True),
        (replace(EMPTY, agui_thread_id="あ" * 650), False),
        # Whatever it holds counts.
        (replace(EMPTY, answers={"i-1": Answer("x" * 4000, "input", "U1")}), False),
        (replace(EMPTY, agui_messages=(LARGE,)), False),
    ],
)
def test_fits_metadata(state: CollectionState, expected: bool):
    assert fits_metadata(state) is expected


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (EMPTY, True),
        (replace(EMPTY, agui_messages=(HELD, WAITING)), True),
        # What else is held gives way.
        (replace(EMPTY, agui_messages=(LARGE,)), True),
        (replace(EMPTY, agui_messages=(LARGE, WAITING)), True),
        (replace(EMPTY, agui_messages=(LARGE_WAITING,)), False),
        (replace(EMPTY, agui_messages=(HELD, LARGE_WAITING)), False),
        # It has its result, so it does not wait.
        (
            replace(EMPTY, agui_messages=(_calling(_call("c-1", "x" * 5000)), RESULT)),
            True,
        ),
    ],
)
def test_has_room_for_open_calls(state: CollectionState, expected: bool):
    assert has_room_for_open_calls(state) is expected


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        # With an empty answer, a state of two questions has 154 bytes.
        (replace(EMPTY, answers={"i-1": Answer("x" * 3846, "input", "U1")}), True),
        (replace(EMPTY, answers={"i-1": Answer("x" * 3847, "input", "U1")}), False),
        (replace(EMPTY, answers={"i-1": Answer("あ" * 641, "input", "U1")}), True),
        (replace(EMPTY, answers={"i-1": Answer("あ" * 642, "input", "U1")}), False),
        # What is held gives way.
        (replace(EMPTY, answers={"i-1": ONE}, agui_messages=(LARGE,)), True),
        (
            replace(
                EMPTY,
                answers={"i-1": Answer("x" * 3847, "input", "U1")},
                agui_messages=(LARGE,),
            ),
            False,
        ),
    ],
)
def test_has_room_for_answers(state: CollectionState, expected: bool):
    assert has_room_for_answers(state) is expected


# A form's description takes room in the metadata, and shows nowhere.
LARGE_FORM = QuestionForm({**FORM, "description": "x" * 4000}, ASKED_FORM.form)


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (replace(EMPTY, agui_forms={"i-2": ASKED_FORM}), False),
        (replace(EMPTY, agui_forms={"i-2": LARGE_FORM}), True),
        (replace(EMPTY, agui_forms={"i-1": ASKED_FORM, "i-2": LARGE_FORM}), True),
        (replace(EMPTY, agui_forms={"i-2": ASKED_FORM}, agui_messages=(LARGE,)), False),
        # Without a form there is none to lose.
        (replace(EMPTY, answers={"i-1": Answer("x" * 4000, "input", "U1")}), False),
    ],
)
def test_loses_form(state: CollectionState, expected: bool):
    assert loses_form(state) is expected


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (EMPTY, False),
        (replace(EMPTY, agui_messages=(HELD, WAITING)), False),
        (replace(EMPTY, agui_messages=(LARGE,)), True),
        # That the call that waits would be kept is not enough.
        (replace(EMPTY, agui_messages=(LARGE, WAITING)), True),
        (replace(EMPTY, agui_messages=(HELD, LARGE_WAITING)), True),
        # They are stored already.
        (replace(EMPTY, agui_messages_key="k"), False),
    ],
)
def test_must_store_messages(state: CollectionState, expected: bool):
    assert must_store_messages(state) is expected


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (EMPTY, False),
        (replace(EMPTY, agui_messages=(HELD,)), False),
        # The call that waits is kept without the rest.
        (replace(EMPTY, agui_messages=(LARGE, WAITING)), False),
        (replace(EMPTY, agui_messages=(LARGE,)), True),
        (replace(EMPTY, agui_messages=(HELD, LARGE_WAITING)), True),
        (replace(EMPTY, agui_messages_key="k"), False),
    ],
)
def test_loses_paused_run(state: CollectionState, expected: bool):
    assert loses_paused_run(state) is expected


@pytest.mark.parametrize(
    ("state", "bucket", "expected"),
    [
        (EMPTY, "runs", None),
        (replace(EMPTY, agui_messages=(HELD,)), "runs", None),
        (replace(EMPTY, agui_messages=(LARGE,)), "runs", "runs"),
        (replace(EMPTY, agui_messages=(LARGE,)), None, None),
        (replace(EMPTY, agui_messages_key="k"), "runs", None),
    ],
)
def test_bucket_to_store_in(
    state: CollectionState, bucket: str | None, expected: str | None
):
    assert bucket_to_store_in(state, bucket) == expected


@pytest.mark.parametrize(
    ("state", "stored", "expected"),
    [
        (
            replace(EMPTY, agui_messages=(LARGE,)),
            "k",
            replace(EMPTY, agui_messages_key="k"),
        ),
        # The metadata still keeps what fits.
        (
            replace(EMPTY, agui_messages=(LARGE,)),
            RuntimeError("broke"),
            replace(EMPTY, agui_messages=(LARGE,)),
        ),
    ],
)
def test_with_stored_messages(
    state: CollectionState, stored: str | Exception, expected: CollectionState
):
    assert with_stored_messages(state, stored) == expected


@pytest.mark.parametrize(
    ("state", "bucket", "expected"),
    [
        (EMPTY, "runs", ()),
        (replace(EMPTY, agui_messages=(HELD,)), "runs", (HELD,)),
        (replace(EMPTY, agui_messages=(HELD,)), None, (HELD,)),
        (replace(EMPTY, agui_messages_key="k"), "runs", RunInBucket("runs", "k")),
    ],
)
def test_find_held_messages(
    state: CollectionState,
    bucket: str | None,
    expected: tuple[AguiMessage, ...] | RunInBucket,
):
    assert find_held_messages(state, bucket) == expected


@pytest.mark.parametrize(
    ("state", "says"),
    [
        (
            replace(EMPTY, agui_messages_key="k"),
            "The paused run is in a bucket that is no longer set",
        )
    ],
)
def test_find_held_messages_without_their_bucket(state: CollectionState, says: str):
    refused = find_held_messages(state, None)

    assert isinstance(refused, ValueError)
    assert str(refused) == says


@pytest.mark.parametrize(
    ("run", "expected"), [([], ()), ([HELD, RESULT], (HELD, RESULT))]
)
def test_read_held_messages(run: object, expected: tuple[AguiMessage, ...]):
    assert read_held_messages(run) == expected


@pytest.mark.parametrize(
    ("run", "says"),
    [
        (None, "The paused run holds no messages"),
        ({}, "The paused run holds no messages"),
        ("x", "The paused run holds no messages"),
        (7, "The paused run holds no messages"),
        # What reading it as JSON gave.
        (ValueError("it is not JSON"), "The paused run holds no messages"),
        ([None], "The paused run holds a message Welt cannot read"),
        ([HELD, {"id": "c"}], "The paused run holds a message Welt cannot read"),
        ([{}, HELD], "The paused run holds a message Welt cannot read"),
        ([HELD, "a", HELD], "The paused run holds a message Welt cannot read"),
    ],
)
def test_read_held_messages_that_are_not_intact(run: object, says: str):
    refused = read_held_messages(run)

    assert isinstance(refused, ValueError)
    assert str(refused) == says


@pytest.mark.parametrize(
    ("interrupts", "expected"),
    [
        ([], []),
        # What they ask stays out.
        (
            [
                Interrupt(id="i-2", name="approve", reason={"message": "secret"}),
                Interrupt(id="日本-1", name="", reason="secret"),
            ],
            [("i-2", "approve"), ("日本-1", "")],
        ),
    ],
)
def test_names_to_log(interrupts: list[Interrupt], expected: list[tuple[str, str]]):
    assert names_to_log(interrupts) == expected


# --- the answer of a form --------------------------------------------------------

# One question asked as a form, one with buttons, and one as a form with a time.
FORMS = CollectionState(
    pending=("i-1", "i-2", "i-3"),
    answers={},
    agui_thread_id="t",
    agui_forms={"i-1": ASKED_FORM, "i-3": ASKED_TIMED_FORM},
)
UTC = ZoneInfo("UTC")
TOKYO = ZoneInfo("Asia/Tokyo")
NEW_YORK = ZoneInfo("America/New_York")


@pytest.mark.parametrize(
    ("state", "interrupt_id", "expected"),
    [
        (FORMS, "i-1", ("welt_interrupt_f_0", ASKED_FORM)),
        (FORMS, "i-3", ("welt_interrupt_f_2", ASKED_TIMED_FORM)),
        (
            replace(FORMS, pending=("i-3", "i-1")),
            "i-1",
            ("welt_interrupt_f_1", ASKED_FORM),
        ),
        (FORMS, "i-2", None),
        (FORMS, "i-9", None),
        # Its form is kept, and it is not asked here.
        (replace(FORMS, pending=("i-2", "i-3")), "i-1", None),
    ],
)
def test_asked_form(
    state: CollectionState,
    interrupt_id: str,
    expected: tuple[str, QuestionForm] | None,
):
    assert _asked_form(state, interrupt_id) == expected


@pytest.mark.parametrize(
    ("interrupt_id", "expected"),
    [("i-1", False), ("i-2", False), ("i-3", True), ("i-9", False)],
)
def test_form_needs_time_zone(interrupt_id: str, expected: bool):
    assert form_needs_time_zone(FORMS, interrupt_id) is expected


def _entered(name: dict, size: dict, ok: dict) -> dict:
    """The `state` of a press, holding what is in the first question's form."""
    return {
        "values": {
            "welt_interrupt_f_0.0": {"welt_form_field": name},
            "welt_interrupt_f_0.1": {"welt_form_field": size},
            "welt_interrupt_f_0.2": {"welt_form_field": ok},
        }
    }


YES = {"selected_option": {"value": "true"}}
NO = {"selected_option": {"value": "false"}}
NEITHER = {"selected_option": None}
ANN = _entered({"value": "Ann"}, {"value": "3"}, NEITHER)
AT = {
    "values": {
        "welt_interrupt_f_2.0": {"welt_form_field": {"selected_date_time": 1700000000}}
    }
}
# What a form checks, in fields that may each be left empty.
LIMITED = replace(
    FORMS,
    agui_forms={
        "i-1": QuestionForm(
            {},
            Form(
                (
                    FormField(
                        name="text",
                        title="Text",
                        kind="text",
                        required=False,
                        min_length=2,
                        max_length=4,
                    ),
                    FormField(
                        name="count",
                        title="Count",
                        kind="integer",
                        required=False,
                        minimum=1,
                        maximum=5,
                    ),
                    FormField(name="day", title="Day", kind="date", required=False),
                )
            ),
        )
    },
)


@pytest.mark.parametrize(
    ("state", "interrupt_id", "press_state", "time_zone", "expected"),
    [
        (FORMS, "i-1", ANN, UTC, {"name": "Ann", "size": 3}),
        (
            FORMS,
            "i-1",
            _entered({"value": "日本"}, {"value": "1.5"}, YES),
            UTC,
            {"name": "日本", "size": 1.5, "ok": True},
        ),
        (
            FORMS,
            "i-1",
            _entered({"value": "a/b"}, {"value": "-3"}, NO),
            UTC,
            {"name": "a/b", "size": -3, "ok": False},
        ),
        # What keeps it from being sent.
        (
            FORMS,
            "i-1",
            _entered({"value": "Ann"}, {"value": "x"}, {}),
            UTC,
            ["Size: A number."],
        ),
        (
            FORMS,
            "i-1",
            _entered({"value": None}, {"value": "3"}, YES),
            UTC,
            ["Name: required."],
        ),
        (
            FORMS,
            "i-1",
            _entered({"value": ""}, {"value": "x"}, {}),
            UTC,
            ["Name: required.", "Size: A number."],
        ),
        (FORMS, "i-1", None, UTC, ["Name: required.", "Size: required."]),
        # Slack shows a date-time in the presser's own time zone.
        (FORMS, "i-3", AT, TOKYO, {"at": "2023-11-15T07:13:20+09:00"}),
        (FORMS, "i-3", AT, NEW_YORK, {"at": "2023-11-14T17:13:20-05:00"}),
        (FORMS, "i-3", {}, TOKYO, {}),
        # It was not asked as a form.
        (FORMS, "i-2", ANN, UTC, None),
        (FORMS, "i-9", ANN, UTC, None),
        # Limits are checked on both sides.
        (
            LIMITED,
            "i-1",
            _entered({"value": "x"}, {"value": "0"}, {}),
            UTC,
            ["Text: Use 2 to 4 characters.", "Count: A whole number from 1 to 5."],
        ),
        (
            LIMITED,
            "i-1",
            _entered({"value": "xx"}, {"value": "1"}, {}),
            UTC,
            {"text": "xx", "count": 1},
        ),
        (
            LIMITED,
            "i-1",
            _entered({"value": "ああああ"}, {"value": "5"}, {}),
            UTC,
            {"text": "ああああ", "count": 5},
        ),
        (
            LIMITED,
            "i-1",
            _entered({"value": "あああああ"}, {"value": "6"}, {}),
            UTC,
            ["Text: Use 2 to 4 characters.", "Count: A whole number from 1 to 5."],
        ),
        (
            LIMITED,
            "i-1",
            _entered({}, {"value": "1.5"}, {}),
            UTC,
            ["Count: A whole number from 1 to 5."],
        ),
        (
            LIMITED,
            "i-1",
            _entered({}, {}, {"selected_date": "2026-02-28"}),
            UTC,
            {"day": "2026-02-28"},
        ),
    ],
)
def test_read_form_answer(
    state: CollectionState,
    interrupt_id: str,
    press_state: object,
    time_zone: tzinfo,
    expected: dict | list[str] | None,
):
    read = read_form_answer(
        state, interrupt_id=interrupt_id, press_state=press_state, time_zone=time_zone
    )

    assert read == expected


def _press(
    widget: PressedWidget,
    fields: object = None,
    *,
    action_id: str = "welt_interrupt_0",
    blocks: list[dict] | None = None,
) -> Press:
    return Press(
        channel_id="C1",
        user_id="U2",
        message_ts="2.0",
        thread_ts="1.0",
        message={},
        blocks=blocks or [],
        action_id=action_id,
        widget=widget,
        fields=fields,
    )


DIVIDER = {"type": "divider"}
TYPED = _press(PressedWidget("i-1", "x", "input"), blocks=[{"type": "input"}])


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        (
            [{"ts": "1.0", "blocks": []}, {"ts": "2.0", "blocks": [DIVIDER]}],
            replace(
                TYPED, message={"ts": "2.0", "blocks": [DIVIDER]}, blocks=[DIVIDER]
            ),
        ),
        (
            [{"ts": "2.0", "blocks": []}],
            replace(TYPED, message={"ts": "2.0", "blocks": []}, blocks=[]),
        ),
        ([{"ts": "2.0"}], None),
        ([{"ts": "2.0", "blocks": [None]}], None),
        # The message is gone.
        ([{"ts": "1.0", "blocks": [DIVIDER]}], None),
        ([], None),
        (None, None),
    ],
)
def test_with_message_now(messages: object, expected: Press | None):
    assert with_message_now(TYPED, messages) == expected


@pytest.mark.parametrize(
    ("press", "expected"),
    [
        (_press(PressedWidget("i-3", None, "form")), True),
        # Cancel reads no field.
        (_press(PressedWidget("i-3", None, "cancel")), False),
        (_press(PressedWidget("i-3", "x", "input")), False),
        (_press(PressedWidget("i-3", "x", "option")), False),
        (_press(PressedWidget("i-1", None, "form")), False),
        (_press(PressedWidget("i-2", None, "form")), False),
        (_press(PressedWidget("i-9", None, "form")), False),
    ],
)
def test_needs_time_zone(press: Press, expected: bool):
    assert needs_time_zone(press, FORMS) is expected


NO_ROOM = "x" * 4000


@pytest.mark.parametrize(
    ("press", "state", "expected"),
    [
        (
            _press(PressedWidget("i-2", True, "option")),
            FORMS,
            replace(FORMS, answers={"i-2": Answer(True, "option", "U2")}),
        ),
        # What a form holds is no part of another widget's answer.
        (
            _press(PressedWidget("i-2", "日本", "input"), ANN),
            replace(FORMS, answers={"i-1": ONE}),
            replace(FORMS, answers={"i-1": ONE, "i-2": Answer("日本", "input", "U2")}),
        ),
        (
            _press(PressedWidget("i-1", None, "cancel"), ANN),
            FORMS,
            replace(FORMS, answers={"i-1": Answer(None, "cancel", "U2")}),
        ),
        (
            _press(PressedWidget("i-1", None, "form"), ANN),
            FORMS,
            replace(
                FORMS, answers={"i-1": Answer({"name": "Ann", "size": 3}, "form", "U2")}
            ),
        ),
        (
            _press(PressedWidget("i-3", None, "form"), AT),
            FORMS,
            replace(
                FORMS,
                answers={
                    "i-3": Answer({"at": "2023-11-15T07:13:20+09:00"}, "form", "U2")
                },
            ),
        ),
        (
            _press(
                PressedWidget("i-1", None, "form"), _entered({}, {"value": "x"}, {})
            ),
            FORMS,
            IncompleteForm(["Name: required.", "Size: A number."]),
        ),
        # The metadata has no room for it, which the last answer does not need.
        (_press(PressedWidget("i-2", NO_ROOM, "input")), FORMS, AnswerTooLong()),
        (
            _press(PressedWidget("i-2", NO_ROOM, "input")),
            replace(FORMS, answers={"i-1": ONE}),
            AnswerTooLong(),
        ),
        (
            _press(
                PressedWidget("i-1", None, "form"),
                _entered({"value": NO_ROOM}, {"value": "3"}, {}),
            ),
            replace(FORMS, answers={"i-2": ONE}),
            AnswerTooLong(),
        ),
        (
            _press(PressedWidget("i-2", NO_ROOM, "input")),
            replace(FORMS, answers={"i-1": ONE, "i-3": ONE}),
            replace(
                FORMS,
                answers={
                    "i-1": ONE,
                    "i-3": ONE,
                    "i-2": Answer(NO_ROOM, "input", "U2"),
                },
            ),
        ),
        # The first answer stays, whatever the next one is given with.
        (
            _press(PressedWidget("i-2", "x", "input")),
            replace(FORMS, answers={"i-2": ONE}),
            "a button press for a question that has its answer",
        ),
        (
            _press(PressedWidget("i-1", None, "form"), ANN),
            replace(FORMS, answers={"i-1": ONE}),
            "a button press for a question that has its answer",
        ),
        (
            _press(PressedWidget("i-1", None, "cancel")),
            replace(FORMS, answers={"i-1": ONE, "i-2": ONE, "i-3": ONE}),
            "a button press for a question that has its answer",
        ),
        # It answers nothing asked here.
        (
            _press(PressedWidget("i-9", "y", "option")),
            FORMS,
            "a button press for an unknown interrupt",
        ),
        (
            _press(PressedWidget("i-9", None, "cancel")),
            FORMS,
            "a button press for an unknown interrupt",
        ),
        (
            _press(PressedWidget("i-9", None, "form"), ANN),
            FORMS,
            "a Send for a question not asked as a form",
        ),
        (
            _press(PressedWidget("i-2", None, "form"), ANN),
            FORMS,
            "a Send for a question not asked as a form",
        ),
    ],
)
def test_take_answer(
    press: Press,
    state: CollectionState,
    expected: CollectionState | IncompleteForm | AnswerTooLong | str,
):
    assert take_answer(press, state, time_zone=TOKYO) == expected


# --- the blocks of an answered question ------------------------------------------

# The blocks of FORMS, as far as they tell which question each is of.
FORM_BLOCKS = [
    {"type": "markdown", "text": "Fill in"},
    {"type": "input", "block_id": "welt_interrupt_f_0.0"},
    {"type": "input", "block_id": "welt_interrupt_f_0.1"},
    {"type": "actions", "block_id": "welt_interrupt_f_0.actions"},
    {"type": "markdown", "text": "Go?"},
    {
        "type": "actions",
        "block_id": "welt_interrupt_q_1_options",
        "elements": [_button("Approve", "welt_interrupt_1_0", "{}")],
    },
    {"type": "markdown", "text": "When?"},
    {"type": "input", "block_id": "welt_interrupt_f_2.0"},
    {"type": "actions", "block_id": "welt_interrupt_f_2.actions"},
]


def _line(block_id: str, text: str) -> dict:
    """A line of mrkdwn, which goes under a form or in its place."""
    element = {"type": "mrkdwn", "text": text, "verbatim": True}
    return {"type": "context", "block_id": block_id, "elements": [element]}


def _receipt(text: str) -> dict:
    return {"type": "context", "elements": [_plain(text)]}


@pytest.mark.parametrize(
    ("interrupt_id", "problems", "expected"),
    [
        (
            "i-1",
            ["Name: required."],
            [
                *FORM_BLOCKS[:4],
                _line("welt_interrupt_f_0.problems", ":warning: Name: required."),
                *FORM_BLOCKS[4:],
            ],
        ),
        (
            "i-3",
            ["Name: required.", "Size: A number."],
            [
                *FORM_BLOCKS,
                _line(
                    "welt_interrupt_f_2.problems",
                    ":warning: Name: required.\n:warning: Size: A number.",
                ),
            ],
        ),
        # They were not asked as a form.
        ("i-2", ["x"], FORM_BLOCKS),
        ("i-9", ["x"], FORM_BLOCKS),
    ],
)
def test_show_form_answer_problems(
    interrupt_id: str, problems: list[str], expected: list[dict]
):
    shown = show_form_answer_problems(
        FORM_BLOCKS, FORMS, interrupt_id=interrupt_id, problems=problems
    )

    assert shown == expected


@pytest.mark.parametrize(
    ("interrupt_id", "presser_name", "answer", "expected"),
    [
        (
            "i-1",
            "Bob",
            {"name": "Ann", "size": 2},
            [
                FORM_BLOCKS[0],
                _line(
                    "welt_interrupt_f_0.receipt",
                    "*Name*: Ann\n*Size*: 2\n— answered by Bob",
                ),
                *FORM_BLOCKS[4:],
            ],
        ),
        (
            "i-1",
            "A <b> &",
            {"size": 2},
            [
                FORM_BLOCKS[0],
                _line(
                    "welt_interrupt_f_0.receipt",
                    "*Size*: 2\n— answered by A &lt;b&gt; &amp;",
                ),
                *FORM_BLOCKS[4:],
            ],
        ),
        (
            "i-3",
            "Bob",
            {},
            [
                *FORM_BLOCKS[:7],
                _line(
                    "welt_interrupt_f_2.receipt",
                    "Sent with no fields filled — answered by Bob",
                ),
            ],
        ),
        (
            "i-3",
            "<b>",
            None,
            [
                *FORM_BLOCKS[:7],
                _line("welt_interrupt_f_2.receipt", "Cancelled by &lt;b&gt;"),
            ],
        ),
        # They were not asked as a form.
        ("i-2", "Bob", {}, FORM_BLOCKS),
        ("i-9", "Bob", {}, FORM_BLOCKS),
    ],
)
def test_replace_answered_form(
    interrupt_id: str, presser_name: str, answer: object, expected: list[dict]
):
    replaced = replace_answered_form(
        FORM_BLOCKS,
        FORMS,
        interrupt_id=interrupt_id,
        presser_name=presser_name,
        answer=answer,
    )

    assert replaced == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("山田 @U1", "山田 @U1"),
        ("<!channel>", "&lt;!channel&gt;"),
        ("A & B", "A &amp; B"),
        # What is written as an escape shows as written.
        ("&lt;", "&amp;lt;"),
        ("", ""),
    ],
)
def test_escape_mrkdwn(text: str, expected: str):
    assert _escape_mrkdwn(text) == expected


@pytest.mark.parametrize(
    ("block_id", "expected"),
    [
        ("welt_interrupt_q_1_options", "welt_interrupt_q_1"),
        ("welt_interrupt_q_1_input", "welt_interrupt_q_1"),
        ("welt_interrupt_q_10_options", "welt_interrupt_q_10"),
        ("welt_interrupt_q_1", None),
        ("q_options_0", None),
        ("options", None),
        # A form's blocks are in no such group.
        ("welt_interrupt_f_0", None),
        ("welt_interrupt_f_0.actions", None),
        ("", None),
        (None, None),
        (1, None),
    ],
)
def test_widget_group(block_id: object, expected: str | None):
    assert _widget_group(block_id) == expected


TENTH_BLOCKS = [
    {
        "type": "actions",
        "block_id": "welt_interrupt_q_10_options",
        "elements": [_button("Later", "welt_interrupt_10_0", "{}")],
    },
    {
        **_text_field("Answer", "welt_interrupt_input_i-10", multiline=False),
        "block_id": "welt_interrupt_q_10_input",
    },
]
CITY_FIELD = _text_field("City", "welt_interrupt_input_i-1", multiline=False)
LISTED = {"type": "section", "text": _plain("1. xxx\n2. xxy")}
# Blocks that no press of Welt's widgets is in.
FOREIGN = [
    "not a dict",
    {"type": "actions", "elements": "not a list"},
    {"type": "actions", "elements": ["not a dict"]},
    {"type": "input", "element": "not a dict"},
    {"type": "input", "element": {"action_id": "other"}},
]


@pytest.mark.parametrize(
    ("blocks", "action_id", "answer", "expected"),
    [
        # The buttons and the field of a question go together, whichever
        # answered, and other questions keep theirs.
        (
            [*GO_BLOCKS, *DEPLOY_BLOCKS, *TENTH_BLOCKS],
            "welt_interrupt_1_2",
            None,
            [
                *GO_BLOCKS,
                DEPLOY_BLOCKS[0],
                _receipt("“None” — answered by A <b>"),
                *TENTH_BLOCKS,
            ],
        ),
        (
            [*GO_BLOCKS, *DEPLOY_BLOCKS, *TENTH_BLOCKS],
            "welt_interrupt_input_日本-2",
            "Tokyo & <Yokohama>",
            [
                *GO_BLOCKS,
                DEPLOY_BLOCKS[0],
                _receipt("“Tokyo & <Yokohama>” — answered by A <b>"),
                *TENTH_BLOCKS,
            ],
        ),
        # A list of the choices stays, to say what the number means.
        (
            [LISTED, {"type": "actions", "elements": [_button("1. xx…", "a", "")]}],
            "a",
            "x",
            [LISTED, _receipt("“1. xx…” — answered by A <b>")],
        ),
        # Without an ID that says which question it is of, a block goes alone.
        (
            [{**GO_BLOCKS[1], "block_id": "q_0"}, CITY_FIELD],
            "welt_interrupt_0_1",
            False,
            [_receipt("“Reject” — answered by A <b>"), CITY_FIELD],
        ),
        (
            [*FOREIGN, CITY_FIELD, *FOREIGN],
            "welt_interrupt_input_i-1",
            {"picked": "日本語"},
            [
                *FOREIGN,
                _receipt('“{"picked": "日本語"}” — answered by A <b>'),
                *FOREIGN,
            ],
        ),
        # A line holds 3,000 characters.
        (
            [CITY_FIELD],
            "welt_interrupt_input_i-1",
            "x" * 2978,
            [_receipt("“" + "x" * 2978 + "” — answered by A <b>")],
        ),
        (
            [CITY_FIELD],
            "welt_interrupt_input_i-1",
            "x" * 2979,
            [_receipt("“" + "x" * 2979 + "” — answered by A <…")],
        ),
        # The widget is not there, as when it was answered already.
        ([_receipt("“Go” — answered by B")], "welt_interrupt_0_0", True, None),
        (GO_BLOCKS, "welt_interrupt_9_0", True, None),
        (FOREIGN, "welt_interrupt_0_0", True, None),
        ([], "welt_interrupt_0_0", True, None),
        (None, "welt_interrupt_0_0", True, None),
        ("not a list", "welt_interrupt_0_0", True, None),
    ],
)
def test_replace_answered_blocks(
    blocks: object, action_id: str, answer: object, expected: list | None
):
    replaced = replace_answered_blocks(
        blocks, action_id=action_id, presser_name="A <b>", answer=answer
    )

    assert replaced == expected


@pytest.mark.parametrize(
    ("block", "action_id", "answer", "expected"),
    [
        # A button is told by its label, and a field by what was typed.
        (GO_BLOCKS[1], "welt_interrupt_0_1", False, "Reject"),
        (CITY_FIELD, "welt_interrupt_input_i-1", "日本", "日本"),
        (CITY_FIELD, "welt_interrupt_input_i-1", {"a": "日本"}, '{"a": "日本"}'),
        # A button without a label that reads.
        (
            {"type": "actions", "elements": [{"action_id": "a", "text": None}]},
            "a",
            1,
            "Selected",
        ),
        (
            {"type": "actions", "elements": [{"action_id": "a", "text": _plain("")}]},
            "a",
            1,
            "Selected",
        ),
        # The widget is in another block.
        (GO_BLOCKS[1], "welt_interrupt_9_0", True, None),
        (GO_BLOCKS[0], "welt_interrupt_0_0", True, None),
        (CITY_FIELD, "welt_interrupt_input_i-2", "x", None),
        ({"type": "actions"}, "a", 1, None),
        ({"type": "actions", "elements": ["x"]}, "a", 1, None),
        ({"type": "input"}, "a", 1, None),
        ({}, "a", 1, None),
        (None, "a", 1, None),
        ("x", "a", 1, None),
    ],
)
def test_receipt_label(
    block: object, action_id: str, answer: object, expected: str | None
):
    assert _receipt_label(block, action_id, answer) == expected


BY_BUTTON = _press(
    PressedWidget("i-2", True, "option"),
    action_id="welt_interrupt_1_0",
    blocks=FORM_BLOCKS,
)


@pytest.mark.parametrize(
    ("press", "state", "names", "expected"),
    [
        (
            BY_BUTTON,
            replace(FORMS, answers={"i-2": Answer(True, "option", "U2")}),
            {"U2": "Bob"},
            [
                *FORM_BLOCKS[:5],
                _receipt("“Approve” — answered by Bob"),
                *FORM_BLOCKS[6:],
            ],
        ),
        # Without a name, who answered shows by ID.
        (
            BY_BUTTON,
            replace(FORMS, answers={"i-2": Answer(True, "option", "U2")}),
            {"U1": "Bob"},
            [
                *FORM_BLOCKS[:5],
                _receipt("“Approve” — answered by U2"),
                *FORM_BLOCKS[6:],
            ],
        ),
        (
            _press(
                PressedWidget("i-1", None, "form"),
                action_id="welt_interrupt_form_send_0",
                blocks=FORM_BLOCKS,
            ),
            replace(
                FORMS, answers={"i-1": Answer({"name": "Ann", "size": 2}, "form", "U2")}
            ),
            {"U2": "Bob"},
            [
                FORM_BLOCKS[0],
                _line(
                    "welt_interrupt_f_0.receipt",
                    "*Name*: Ann\n*Size*: 2\n— answered by Bob",
                ),
                *FORM_BLOCKS[4:],
            ],
        ),
        (
            _press(
                PressedWidget("i-1", None, "cancel"),
                action_id="welt_interrupt_form_cancel_0",
                blocks=FORM_BLOCKS,
            ),
            replace(FORMS, answers={"i-1": Answer(None, "cancel", "U2")}),
            {},
            [
                FORM_BLOCKS[0],
                _line("welt_interrupt_f_0.receipt", "Cancelled by U2"),
                *FORM_BLOCKS[4:],
            ],
        ),
        # The question has no answer, or the message no such widget.
        (BY_BUTTON, FORMS, {}, FORM_BLOCKS),
        (
            replace(BY_BUTTON, blocks=FORM_BLOCKS[:5]),
            replace(FORMS, answers={"i-2": Answer(True, "option", "U2")}),
            {},
            FORM_BLOCKS[:5],
        ),
    ],
)
def test_show_answer(
    press: Press,
    state: CollectionState,
    names: dict[str, str],
    expected: list[dict],
):
    assert show_answer(press, state, names=names) == expected


# --- the message of a stop -------------------------------------------------------

DIVIDER = {"type": "divider"}


@pytest.mark.parametrize(
    ("blocks", "expected"),
    [
        ([], [_receipt("日本 <b>")]),
        ([DIVIDER] * 49, [*[DIVIDER] * 49, _receipt("日本 <b>")]),
        # The questions fill the message.
        ([DIVIDER] * 50, [DIVIDER] * 50),
    ],
)
def test_add_overflow_notice(blocks: list[dict], expected: list[dict]):
    assert add_overflow_notice(blocks, "日本 <b>") == expected


@pytest.mark.parametrize(
    ("blocks", "expected"),
    [
        # It joins the last receipt, so that a full message has room for it.
        (
            [DIVIDER, _receipt("“Go” — answered by T")] * 25,
            [
                *[DIVIDER, _receipt("“Go” — answered by T")] * 24,
                DIVIDER,
                {
                    "type": "context",
                    "elements": [_plain("“Go” — answered by T"), _plain("<@U1> 日本")],
                },
            ],
        ),
        ([{"type": "context"}], [_receipt("<@U1> 日本")]),
        ([{"type": "context", "elements": None}], [_receipt("<@U1> 日本")]),
        # Under anything else, it takes a block of its own.
        ([], [_receipt("<@U1> 日本")]),
        ([{}], [{}, _receipt("<@U1> 日本")]),
        ([DIVIDER] * 49, [*[DIVIDER] * 49, _receipt("<@U1> 日本")]),
        ([DIVIDER] * 50, [DIVIDER] * 50),
    ],
)
def test_append_context_notice(blocks: list[dict], expected: list[dict]):
    assert append_context_notice(blocks, "<@U1> 日本") == expected


@pytest.mark.parametrize(
    ("blocks", "expected"),
    [
        (GO_BLOCKS, "Go?\n\n[buttons: Approve | Reject]"),
        (
            [GO_BLOCKS[0], _receipt("“Yes” — answered by T")],
            "Go?\n\n[context: “Yes” — answered by T]",
        ),
        ([DIVIDER], "---"),
        # It is never empty.
        ([], "Hm?"),
        ([{"type": "context", "elements": []}], "Hm?"),
        # Slack takes 40,000 characters.
        ([{"type": "markdown", "text": "x" * 40_000}], "x" * 40_000),
        ([{"type": "markdown", "text": "x" * 40_001}], "x" * 39_999 + "…"),
    ],
)
def test_build_fallback_text(blocks: list[dict], expected: str):
    assert build_fallback_text(blocks, default="Hm?") == expected


GO_TEXT = "Go?\n\n[buttons: Approve | Reject]"
CALLS_LOST = (
    "The paused calls do not fit the message's metadata, so an agent that keeps "
    "no paused run cannot resume"
)
TOO_LARGE = (
    ":warning: This is too large for Welt to keep with the question, so some "
    "agents may not be able to carry on after the answer."
)


@pytest.mark.parametrize(
    ("blocks", "state", "expected"),
    [
        (
            GO_BLOCKS,
            FULL,
            QuestionMessage(GO_TEXT, GO_BLOCKS, _metadata(FULL_PAYLOAD)),
        ),
        (
            [],
            EMPTY,
            QuestionMessage(
                "The agent needs your decision to continue.",
                [],
                _metadata(EMPTY_PAYLOAD),
            ),
        ),
        # The log is told of calls that are lost, and not of what else is.
        (
            GO_BLOCKS,
            replace(EMPTY, agui_messages=(LARGE,)),
            QuestionMessage(GO_TEXT, GO_BLOCKS, _metadata(EMPTY_PAYLOAD)),
        ),
        (
            GO_BLOCKS,
            replace(EMPTY, agui_messages=(LARGE_WAITING,)),
            QuestionMessage(GO_TEXT, GO_BLOCKS, _metadata(EMPTY_PAYLOAD), CALLS_LOST),
        ),
    ],
)
def test_build_question_message(
    blocks: list[dict], state: CollectionState, expected: QuestionMessage
):
    assert build_question_message(blocks, state) == expected


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (EMPTY, QuestionMessage(GO_TEXT, GO_BLOCKS, _metadata(EMPTY_PAYLOAD))),
        (
            replace(EMPTY, agui_forms={"i-2": ASKED_FORM}),
            QuestionMessage(
                GO_TEXT,
                GO_BLOCKS,
                _metadata({**EMPTY_PAYLOAD, "agui_forms": {"i-2": FORM}}),
            ),
        ),
        # A paused run that is not kept is said under the questions.
        (
            replace(EMPTY, agui_messages=(LARGE,)),
            QuestionMessage(
                f"{GO_TEXT}\n\n[context: {TOO_LARGE}]",
                [*GO_BLOCKS, _receipt(TOO_LARGE)],
                _metadata(EMPTY_PAYLOAD),
            ),
        ),
        (
            replace(EMPTY, agui_messages=(LARGE_WAITING,)),
            QuestionMessage(
                f"{GO_TEXT}\n\n[context: {TOO_LARGE}]",
                [*GO_BLOCKS, _receipt(TOO_LARGE)],
                _metadata(EMPTY_PAYLOAD),
                CALLS_LOST,
            ),
        ),
        # A form that could not be read once sent is not asked.
        (
            replace(EMPTY, agui_forms={"i-2": LARGE_FORM}, agui_messages=(LARGE,)),
            QuestionMessage(
                ":warning: The agent asked with a form too large for Slack to keep "
                "with the question, so it cannot be answered here.",
                warning="A form does not fit the question's metadata",
            ),
        ),
    ],
)
def test_build_asking_message(state: CollectionState, expected: QuestionMessage):
    assert build_asking_message(GO_BLOCKS, state) == expected
