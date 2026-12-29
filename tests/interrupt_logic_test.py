from __future__ import annotations

import html
import json
from collections.abc import Iterator
from copy import deepcopy
from dataclasses import replace
from itertools import pairwise, permutations, product

import pytest

from app.bolt_logic import INTERRUPT_ACTION_PATTERN
from app.converse_logic import ThreadSpan
from app.interrupt_logic import (
    ANSWER_SOURCES,
    ANSWER_TOO_LONG,
    DEFAULT_OPTIONS,
    Answer,
    AskedMessage,
    CollectionState,
    InterruptInput,
    InterruptOption,
    InterruptPrompt,
    Press,
    _are_labels_alike,
    _as_json,
    _asked_form,
    _build_question_blocks,
    _checks_choices,
    _clip,
    _collection_metadata,
    _escape_mrkdwn,
    _fenced_json,
    _form,
    _form_blocks,
    _form_button_interrupt,
    _form_id,
    _list_options,
    _number_options,
    _parse_decision,
    _parse_input_field,
    _parse_options,
    _parse_structured_reason,
    _parsed_answers,
    _receipt_label,
    _widget_group,
    _without_null,
    add_overflow_notice,
    append_context_notice,
    build_agui_answers,
    build_collection_metadata,
    build_fallback_text,
    build_form_payload,
    build_interrupt_blocks,
    derive_interrupt_prompt,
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
    needs_time_zone,
    open_calls,
    parse_action_answer,
    parse_button_value,
    parse_collection_state,
    parse_form_schema,
    read_asked_message,
    read_form_answer,
    read_press,
    record_answer,
    replace_answered_blocks,
    replace_answered_form,
    show_answer,
    show_form_answer_problems,
    take_answer,
)
from app.stream_logic import CANCELLED, Interrupt

# --- derive_interrupt_prompt ---------------------------------------------------

# Each key of a structured reason, written each way a reason might write it,
# beside what it declares. A key a reason leaves out declares nothing.
Opt = InterruptOption
APPROVES = [
    ({}, Opt(value=True, label="Approve", style="primary")),
    (
        {"label": "Deploy", "style": "danger"},
        Opt(value=True, label="Deploy", style="danger"),
    ),
]
REJECTS = [
    ({}, Opt(value=False, label="Reject", style="danger")),
    ({"label": "Cancel"}, Opt(value=False, label="Cancel", style="danger")),
    ({"style": "primary"}, Opt(value=False, label="Reject", style="primary")),
]
OPTIONS = [
    ([{"value": "y"}], (Opt(value="y", label="y"),)),
    (
        [{"value": "later", "label": "Ask me later"}],
        (Opt(value="later", label="Ask me later"),),
    ),
    ([{"value": "n", "style": "danger"}], (Opt(value="n", label="n", style="danger"),)),
    # A value is any JSON value, labelled by its JSON when it is not text.
    (
        [
            {"value": False, "label": "No"},
            {"value": 42},
            {"value": None},
            {"value": {"decision": "hold"}, "label": "Hold", "style": "primary"},
        ],
        (
            Opt(value=False, label="No"),
            Opt(value=42, label="42"),
            Opt(value=None, label="null"),
            Opt(value={"decision": "hold"}, label="Hold", style="primary"),
        ),
    ),
    # Beside a named decision, these answer as it does only when they are the
    # same boolean: 1 is not True.
    ([{"value": True}], (Opt(value=True, label="true"),)),
    ([{"value": False}], (Opt(value=False, label="false"),)),
    ([{"value": 1}], (Opt(value=1, label="1"),)),
    # A value is capped by its JSON: `"…"` spends two characters, `["…"]` four.
    ([{"value": "v" * 1798}], (Opt(value="v" * 1798, label="v" * 1798),)),
    (
        [{"value": ["v" * 1796]}],
        (Opt(value=["v" * 1796], label=json.dumps(["v" * 1796])),),
    ),
    # One actions block holds 25 buttons, named decisions among them.
    ([{"value": "y"}] * 24, (Opt(value="y", label="y"),) * 24),
    ([{"value": "y"}] * 25, (Opt(value="y", label="y"),) * 25),
]
INPUTS = [
    ({}, InterruptInput(label="Answer", multiline=False)),
    ({"label": "City"}, InterruptInput(label="City", multiline=False)),
    ({"multiline": True}, InterruptInput(label="Answer", multiline=True)),
]
# What makes each key's shape off.
BROKEN = {
    "message": [42, "", None],
    "approve": [
        "yes",
        {"value": True},
        {"label": ""},
        {"label": 42},
        {"label": None},
        {"style": "default"},
        {"style": 42},
        {"style": None},
    ],
    "options": [
        "not a list",
        [],
        [{"value": "y"}] * 26,
        ["not a dict"],
        [{"value": "y", "emoji": True}],
        [{"label": "Yes"}],
        # An unlabelled empty string leaves the button with no label.
        [{"value": ""}],
        [{"value": "v" * 1799}],
        [{"value": ["v" * 1797]}],
        [{"value": "y", "label": 42}],
        [{"value": "y", "label": ""}],
        [{"value": "y", "label": None}],
        [{"value": "y", "style": "default"}],
        [{"value": "y", "style": 42}],
        [{"value": "y", "style": None}],
        [{"value": "y"}, "not a dict"],
    ],
    "input": [
        "not a dict",
        {"label": ""},
        {"label": 42},
        {"label": None},
        {"multiline": "yes"},
        {"multiline": None},
        {"placeholder": "hm"},
    ],
}
BROKEN["reject"] = BROKEN["approve"]
MESSAGES = ["Sure?", "a <b> & c", "日本"]
NOTHING = object()


# A key left out of a reason, beside the ways it may be written.
WELL_FORMED: dict[str, list[tuple[object, object] | None]] = {
    "options": [None, *OPTIONS],
    "input": [None, *INPUTS],
    "reject": [None, *REJECTS],
    "approve": [None, *APPROVES],
}


def _written(keys: list[str]) -> Iterator[tuple[dict[str, object], dict[str, object]]]:
    """
    Every way to write the keys well-formed or leave them out, as the keys a
    reason carries and what each declares. Keys are written in the reverse of
    the order their buttons render in, so the order is not the reason's.
    """
    for picked in product(*(WELL_FORMED[key] for key in keys)):
        written = {k: c for k, c in zip(keys, picked, strict=True) if c is not None}
        yield (
            {k: c[0] for k, c in written.items()},
            {k: c[1] for k, c in written.items()},
        )


def _reasons() -> Iterator[tuple[dict[str, object], object, bool, dict[str, object]]]:
    """
    Every reason built from the keys above: the reason, its message, whether
    it carries a key of no shape, and what each key declares, or NOTHING for
    a key whose shape is off.
    """
    for message, extra in product([None, *MESSAGES], [False, True]):
        for reason, declared in _written(list(WELL_FORMED)):
            if message is not None:
                reason["message"] = message
            if extra:
                reason["extra"] = True
            yield reason, message, extra, declared
    # One key's shape off, the rest well-formed.
    for broken_key, broken in BROKEN.items():
        rest = [key for key in WELL_FORMED if key != broken_key]
        for value in broken:
            for reason, declared in _written(rest):
                reason[broken_key] = value
                if broken_key == "message":
                    yield reason, value, False, declared
                else:
                    reason["message"] = "Sure?"
                    declared[broken_key] = NOTHING
                    yield reason, "Sure?", False, declared


def _expected(reason, message, extra, declared) -> InterruptPrompt:
    """
    The rendering the docstring of derive_interrupt_prompt gives a dict:
    the structured shape when every key is well-formed, the buttons fit one
    actions block and no button answers with a named decision's boolean, and
    pretty-printed JSON with the default buttons otherwise.
    """
    well_formed = (
        isinstance(message, str)
        and message != ""
        and not extra
        and NOTHING not in declared.values()
    )
    if not well_formed:
        return InterruptPrompt(text=_fence(reason), options=DEFAULT_OPTIONS, input=None)
    decisions = tuple(declared[k] for k in ("approve", "reject") if k in declared)
    options = declared.get("options", ())
    taken = [d.value for d in decisions]
    collides = any(o.value is v for o in options for v in taken)
    if len(decisions) + len(options) > 25 or collides:
        return InterruptPrompt(text=_fence(reason), options=DEFAULT_OPTIONS, input=None)
    buttons = decisions + options
    text_field = declared.get("input")
    if not buttons and text_field is None:
        buttons = DEFAULT_OPTIONS
    return InterruptPrompt(text=message, options=buttons, input=text_field)


def _fence(reason: object) -> str:
    return "```\n" + json.dumps(reason, ensure_ascii=False, indent=2) + "\n```"


def test_a_dict_renders_structured_exactly_when_every_key_is_well_formed():
    count = 0
    for reason, *meaning in _reasons():
        given = deepcopy(reason)
        prompt = derive_interrupt_prompt(reason)
        assert prompt == _expected(reason, *meaning), reason
        assert reason == given
        count += 1
    # The cases above are not empty by accident.
    assert count > 1000


def test_default_buttons_answer_with_booleans():
    assert DEFAULT_OPTIONS == (
        Opt(value=True, label="Approve", style="primary"),
        Opt(value=False, label="Reject", style="danger"),
    )


# Reasons that are not a dict, and dicts of other shapes.
OTHER_REASONS = [
    None,
    True,
    0,
    1.5,
    "",
    [],
    ["a", 1],
    {},
    {"reason": "Authorize get_patient_vitals"},
    {"paths": ["/etc/passwd", "/etc/shadow"]},
    {"cmd": "```rm```"},
]


def test_any_other_json_renders_as_pretty_printed_json_with_the_default_buttons():
    for reason in OTHER_REASONS:
        assert derive_interrupt_prompt(reason) == InterruptPrompt(
            text=_fence(reason), options=DEFAULT_OPTIONS
        ), reason
    # Pretty-printed is two-space indents, one item a line.
    assert derive_interrupt_prompt({"reason": "Authorize"}).text == (
        '```\n{\n  "reason": "Authorize"\n}\n```'
    )
    assert derive_interrupt_prompt(None).text == "```\nnull\n```"
    assert derive_interrupt_prompt("").text == '```\n""\n```'


def test_a_string_renders_as_itself_with_the_default_buttons():
    for reason in [
        'Tool "use_aws" requires human approval. Input: {"region": "us-east-1"}',
        "<ok> & ",
        "日本",
        "```",
        " ",
    ]:
        assert derive_interrupt_prompt(reason) == InterruptPrompt(
            text=reason, options=DEFAULT_OPTIONS
        ), reason


def _clipped(text: str, limit: int) -> bool:
    return len(text) == limit and text.endswith("…")


def test_a_body_past_its_budget_is_cut_to_it_with_an_ellipsis():
    for limit in [20, 12000]:
        for length in [limit - 1, limit, limit + 1, limit + 2]:
            long = "<b>&" + "x" * (length - 4)
            kw = {} if limit == 12000 else {"text_limit": limit}
            for reason in [long, {"message": long, "options": [{"value": "y"}]}]:
                text = derive_interrupt_prompt(reason, **kw).text
                if length <= limit:
                    assert text == long, (limit, length)
                else:
                    assert _clipped(text, limit), (limit, length)
                    assert text[:-1] == long[: limit - 1]
            # A fenced body is cut inside the fence, the fence kept whole.
            reason = ["x" * (length - len(_fence([""])))]
            text = derive_interrupt_prompt(reason, **kw).text
            if length <= limit:
                assert text == _fence(reason), (limit, length)
            else:
                assert len(text) == limit and text.endswith("…\n```")
                assert text[: limit - 5] == _fence(reason)[: limit - 5]


# --- build_interrupt_blocks ---------------------------------------------------

FORM = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "title": "Name"},
        "size": {"type": "number", "title": "Size"},
        "ok": {"type": "boolean", "title": "OK"},
    },
    "required": ["name", "size"],
}
TIMED_FORM = {
    "type": "object",
    "properties": {"at": {"type": "string", "format": "date-time"}},
}
YES_NO = [(True, "Approve", "primary"), (False, "Reject", "danger")]
VALUES: tuple[object, ...] = (None, 42, "approve", {"decision": "hold"}, True, "日本")
# A value that is not text is labelled by its JSON.
LABELS = ("null", "42", "approve", '{"decision":"hold"}', "true", "日本")
# A question's reason, the buttons it is asked with (value, label, style), and
# its text field (label, multiline).
QUESTIONS: list[tuple[object, list, tuple[str, bool] | None]] = [
    ("Continue?", YES_NO, None),
    (
        {"message": "Pick", "options": [{"value": value} for value in VALUES]},
        [(value, label, None) for value, label in zip(VALUES, LABELS, strict=True)],
        None,
    ),
    ({"message": "Which city?", "input": {"label": "City"}}, [], ("City", False)),
    (
        {
            "message": "Deploy?",
            "approve": {},
            "reject": {"label": "No"},
            "options": [{"value": "later", "label": "L" * 80, "style": "primary"}],
            "input": {"multiline": True},
        },
        [
            (True, "Approve", "primary"),
            (False, "No", "danger"),
            ("later", "L" * 74 + "…", "primary"),
        ],
        ("Answer", True),
    ),
]


def _plain(text: str) -> dict:
    return {"type": "plain_text", "text": text}


def _question_blocks(kind: int, index: int, interrupt_id: str) -> list[dict]:
    """The blocks the question at this index of a stop is asked with."""
    reason, buttons, text_field = QUESTIONS[kind]
    message = reason["message"] if isinstance(reason, dict) else reason
    blocks: list[dict] = [{"type": "markdown", "text": message}]
    if buttons:
        elements = [
            {
                "type": "button",
                "text": _plain(label),
                "action_id": f"welt_interrupt_{index}_{n}",
                "value": {"iid": interrupt_id, "v": value},
                **({} if style is None else {"style": style}),
            }
            for n, (value, label, style) in enumerate(buttons)
        ]
        group = f"welt_interrupt_q_{index}_options"
        blocks.append({"type": "actions", "block_id": group, "elements": elements})
    if text_field is not None:
        label, multiline = text_field
        blocks.append(
            {
                "type": "input",
                "block_id": f"welt_interrupt_q_{index}_input",
                "dispatch_action": True,
                "label": _plain(label),
                "element": {
                    "type": "plain_text_input",
                    "action_id": f"welt_interrupt_input_{interrupt_id}",
                    "multiline": multiline,
                    "dispatch_action_config": {
                        "trigger_actions_on": ["on_enter_pressed"]
                    },
                },
            }
        )
    return blocks


def _with_values_read(blocks: list[dict]) -> list[dict]:
    """The blocks, with the JSON a button carries as its value decoded."""
    return [
        {
            **block,
            "elements": [
                {**element, "value": json.loads(element["value"])}
                for element in block["elements"]
            ],
        }
        if block["type"] == "actions"
        else block
        for block in blocks
    ]


IDS = ("i-1", "i-2", "日本-3")


def test_each_question_is_asked_in_order_with_widgets_that_name_it():
    for count in range(1, 4):
        for kinds in product(range(len(QUESTIONS)), repeat=count):
            interrupts = [
                Interrupt(id=IDS[n], name="q", reason=QUESTIONS[kind][0])
                for n, kind in enumerate(kinds)
            ]
            before = deepcopy(interrupts)
            blocks = build_interrupt_blocks(interrupts)
            expected = [
                block
                for n, kind in enumerate(kinds)
                for block in _question_blocks(kind, n, IDS[n])
            ]
            # As JSON, so that True and 1 are told apart.
            assert json.dumps(_with_values_read(blocks)) == json.dumps(expected)
            assert interrupts == before


def test_a_form_asks_each_field_under_send_and_cancel():
    for index in range(3):
        interrupts = [Interrupt(id=IDS[n], name="q", reason="Go?") for n in range(3)]
        interrupts[index] = replace(
            interrupts[index], reason={"message": "Fill in"}, form_schema=FORM
        )
        blocks = build_interrupt_blocks(interrupts)
        # Each question before it is a body and a row of buttons.
        body, *fields, actions = blocks[2 * index : 2 * index + 5]
        assert len(blocks) == 9
        assert body == {"type": "markdown", "text": "Fill in"}
        for n, block in enumerate(fields):
            assert block["type"] == "input"
            assert block["block_id"] == f"welt_interrupt_f_{index}.{n}"
            # The change of a field answers nothing.
            assert block["element"]["action_id"] == "welt_form_field"
        shown = [
            (
                button["text"]["text"],
                button["action_id"],
                button.get("style"),
                json.loads(button["value"]),
            )
            for button in actions["elements"]
        ]
        which = {"iid": IDS[index]}
        assert shown == [
            ("Send", f"welt_interrupt_form_send_{index}", "primary", which),
            ("Cancel", f"welt_interrupt_form_cancel_{index}", None, which),
        ]


def test_the_questions_of_a_stop_share_the_markdown_one_message_holds():
    for count, length in product((1, 2, 3, 25), (100, 480, 481, 6000, 12_000, 13_000)):
        blocks = build_interrupt_blocks(
            [
                Interrupt(id=f"i-{n}", name="q", reason="x" * length)
                for n in range(count)
            ]
        )
        bodies = [block["text"] for block in blocks if block["type"] == "markdown"]
        share = 12_000 // count
        assert len(bodies) == count
        assert sum(map(len, bodies)) <= 12_000
        for body in bodies:
            assert len(body) == min(length, share)
            assert body.endswith("…") == (length > share)


def test_a_stop_renders_whole_or_not_at_all():
    # A question takes a body and a block a widget; a message holds 50.
    one = "Continue?"
    two = {"message": "Which?", "approve": {}, "input": {}}
    for ones, twos in product(range(27), range(18)):
        reasons = [*[one] * ones, *[two] * twos]
        if not reasons:
            continue
        interrupts = [
            Interrupt(id=f"i-{n}", name="q", reason=reason)
            for n, reason in enumerate(reasons)
        ]
        needed = 2 * ones + 3 * twos
        if needed <= 50:
            assert len(build_interrupt_blocks(interrupts)) == needed
        else:
            says = f"{ones + twos} interrupts need {needed} blocks"
            with pytest.raises(ValueError, match=says):
                build_interrupt_blocks(interrupts)


# Slack shows 75 characters of a button's label and takes 3,000 in a section.
# These differ only in how they end, which is past what a button shows.
SAME_START = (
    "Deploy the release to the production cluster in the region of the team in "
)
ALIKE = [f"{SAME_START}{end}" for end in ("Tokyo", "Osaka", "東京", "Tokyo & <b>*x*")]


def test_choices_whose_buttons_would_read_alike_are_listed_and_numbered():
    short = ["Cancel", "Later"]
    for size in (1, 2, 3, 4):
        for labels in permutations((*ALIKE[:3], *short), size):
            options = [{"value": n, "label": text} for n, text in enumerate(labels)]
            asked = Interrupt(
                id="i-1", name="q", reason={"message": "Which?", "options": options}
            )
            other = Interrupt(id="i-2", name="q", reason="Go?")
            blocks = build_interrupt_blocks([asked, other])
            [body, *listed, buttons] = blocks[:-2]
            assert body == {"type": "markdown", "text": "Which?"}
            assert blocks[-2] == {"type": "markdown", "text": "Go?"}
            shown = [button["text"]["text"] for button in buttons["elements"]]
            assert all(len(label) <= 75 for label in shown)
            # Whatever they read, they answer as they did.
            assert [
                parse_button_value(button["value"]) for button in buttons["elements"]
            ] == [("i-1", n) for n in range(size)]
            alike = len({*labels} & {*ALIKE}) > 1
            if not alike:
                assert listed == []
                for label, text in zip(shown, labels, strict=True):
                    assert label == text or label == text[:74] + "…"
                continue
            # The list says each choice whole, and each button which it is.
            lines = "\n".join(block["text"]["text"] for block in listed).split("\n")
            assert lines == [f"{n}. {text}" for n, text in enumerate(labels, start=1)]
            for n, label in enumerate(shown, start=1):
                assert label.startswith(f"{n}. ")
            # Once one is pressed, the list still says what its number means.
            replaced = replace_answered_blocks(
                blocks,
                action_id=buttons["elements"][-1]["action_id"],
                presser_name="A",
                answer=size - 1,
            )
            assert replaced is not None
            assert replaced[: 1 + len(listed)] == [body, *listed]
            receipt = replaced[1 + len(listed)]["elements"][0]["text"]
            assert receipt.startswith(f"“{size}. ")


def test_a_form_slack_cannot_show_is_refused():
    for schema in ({"type": "object"}, {}, {"type": "array"}):
        question = Interrupt(id="i-1", name="q", reason="?", form_schema=schema)
        with pytest.raises(ValueError, match="i-1 has no form"):
            build_interrupt_blocks([question])


# --- collection state ----------------------------------------------------------


def _states() -> Iterator[tuple[CollectionState, dict]]:
    """States with every field left out or set, and the JSON of each."""
    recorded = [
        {},
        {"i-1": ("y", "option", "U1")},
        {"i-1": (None, "option", "U1"), "日本-3": ({"a": ["b"]}, "form", "U2")},
        {"i-1": ("true", "input", "U1"), "i-2": (None, "cancel", "U1")},
    ]
    messages = ({"id": "a", "role": "user", "content": "日本"},)
    for answers, held, key, fields, forms, thread, span in product(
        recorded,
        ((), messages),
        (None, "paused-runs/1.json"),
        ({}, {"i-1": "name"}),
        ({}, {"i-2": FORM}),
        ("thread-1", "日本"),
        (
            None,
            ThreadSpan(newest_ts="1700000000.000200"),
            ThreadSpan(newest_ts="1700000000.000200", oldest_ts="1700000000.000100"),
        ),
    ):
        state = CollectionState(
            pending=IDS,
            answers={
                each: Answer(value=value, source=source, user=user)
                for each, (value, source, user) in answers.items()
            },
            agui_thread_id=thread,
            agui_messages=held,
            agui_messages_key=key,
            agui_answer_fields=fields,
            agui_forms=forms,
            agui_span=span,
        )
        payload = {
            "pending": list(IDS),
            "answers": {
                each: {"value": value, "source": source, "user": user}
                for each, (value, source, user) in answers.items()
            },
            "agui_thread_id": thread,
        }
        # What is empty is left out.
        for name, value in (
            ("agui_messages", list(held)),
            ("agui_messages_key", key),
            ("agui_answer_fields", fields),
            ("agui_forms", forms),
            (
                "agui_span",
                span and {"newest_ts": span.newest_ts, "oldest_ts": span.oldest_ts},
            ),
        ):
            if value:
                payload[name] = value
        yield state, payload


def test_a_state_is_carried_whole_as_json():
    for state, payload in _states():
        before = deepcopy(state)
        metadata = build_collection_metadata(state)
        assert metadata == {"event_type": "welt_interrupt", "event_payload": payload}
        assert json.loads(json.dumps(metadata)) == metadata
        assert state == before


def test_a_carried_state_is_read_whole():
    for state, payload in _states():
        metadata = {"event_type": "welt_interrupt", "event_payload": payload}
        message = {"text": "?", "metadata": metadata}
        before = deepcopy(message)
        assert parse_collection_state(message) == state
        assert message == before


def test_a_message_without_an_intact_state_has_none():
    absent = object()
    # Each part of a message with a state, and what makes it none. Questions
    # asked before Welt spoke AG-UI carry no thread to answer on.
    broken: dict[str, list[object]] = {
        "pending": [absent, None, "i-1", [], [1], [""], ["i-1", None], {"i-1": 1}],
        "answers": [absent, None, "x", []],
        "agui_thread_id": [absent, None, "", 1],
    }
    intact = {"pending": ["i-1"], "answers": {}, "agui_thread_id": "t"}
    for name, values in broken.items():
        for value in values:
            payload = {**intact, name: value}
            if value is absent:
                del payload[name]
            metadata = {"event_type": "welt_interrupt", "event_payload": payload}
            assert parse_collection_state({"metadata": metadata}) is None, payload
    for message in (
        None,
        "not a dict",
        {},
        {"metadata": None},
        {"metadata": "not a dict"},
        {"metadata": {"event_type": "welt_interrupt"}},
        {"metadata": {"event_type": "welt_interrupt", "event_payload": "x"}},
        {"metadata": {"event_type": "other", "event_payload": intact}},
        {"metadata": {"event_payload": intact}},
    ):
        assert parse_collection_state(message) is None, message


def test_a_mangled_answer_is_dropped_and_the_others_kept():
    whole = {"value": "y", "source": "option", "user": "U1"}
    mangled: list[tuple[object, object]] = [
        ("i-1", "not a dict"),
        (1, whole),
        *(
            ("i-1", {key: value for key, value in whole.items() if key != left_out})
            for left_out in whole
        ),
        ("i-1", {**whole, "user": 1}),
        ("i-1", {**whole, "source": "button"}),
        ("i-1", {**whole, "source": None}),
    ]
    for (key, answer), others in product(mangled, ({}, {"i-2": whole})):
        payload = {
            "pending": ["i-1", "i-2"],
            "answers": {key: answer, **others},
            "agui_thread_id": "t",
        }
        metadata = {"event_type": "welt_interrupt", "event_payload": payload}
        assert parse_collection_state({"metadata": metadata}) == CollectionState(
            pending=("i-1", "i-2"),
            answers={
                each: Answer(value="y", source="option", user="U1") for each in others
            },
            agui_thread_id="t",
        )


def test_a_new_message_waits_for_every_question_and_keeps_what_answers_it():
    kinds: list[dict] = [{}, {"answer_field": "name"}, {"form_schema": FORM}]
    span = ThreadSpan(newest_ts="1700000000.000200")
    for count, held, given in product(
        range(1, 4), ((), ({"id": "a", "role": "user"},)), (None, span)
    ):
        for chosen in product(kinds, repeat=count):
            interrupts = [
                Interrupt(id=IDS[n], name="q", reason=None, **kind)
                for n, kind in enumerate(chosen)
            ]
            state = initial_collection_state(
                interrupts, agui_thread_id="t", agui_messages=held, agui_span=given
            )
            assert state.pending == IDS[:count]
            assert state.answers == {}
            assert (state.agui_thread_id, state.agui_messages) == ("t", held)
            assert state.agui_span == given
            assert state.agui_messages_key is None
            for interrupt_id, kind in zip(IDS, chosen, strict=False):
                field = state.agui_answer_fields.get(interrupt_id)
                assert field == kind.get("answer_field")
                form = state.agui_forms.get(interrupt_id)
                assert form == kind.get("form_schema")


EMPTY = CollectionState(pending=IDS, answers={}, agui_thread_id="t")


def test_an_answer_replaces_only_the_one_to_its_own_question():
    earlier = Answer(value="y", source="option", user="U1")
    for answered, source, value in product(
        product((False, True), repeat=len(IDS)), ANSWER_SOURCES, VALUES
    ):
        state = replace(
            EMPTY,
            answers={
                each: earlier for each, yes in zip(IDS, answered, strict=True) if yes
            },
        )
        before = deepcopy(state)
        for asked in IDS:
            updated = record_answer(
                state, interrupt_id=asked, value=value, source=source, user_id="U2"
            )
            answer = Answer(value=value, source=source, user="U2")
            assert updated == replace(state, answers={**state.answers, asked: answer})
            assert state == before
        # A question this message does not ask is not answered here.
        for other in ("i-9", ""):
            assert (
                record_answer(
                    state, interrupt_id=other, value=value, source=source, user_id="U2"
                )
                is None
            )


def test_a_stop_is_answered_once_every_question_is():
    answer = Answer(value=None, source="option", user="U1")
    for answered in product((False, True), repeat=len(IDS)):
        chosen = [each for each, yes in zip(IDS, answered, strict=True) if yes]
        for extra in ([], ["i-9"]):
            state = replace(EMPTY, answers=dict.fromkeys([*chosen, *extra], answer))
            assert is_fully_answered(state) == all(answered)


def test_the_agent_gets_each_answer_as_its_question_takes_it():
    # The widget an answer came from, whether the question has a field for
    # it, and what the agent then gets.
    for answers in product(
        product(ANSWER_SOURCES, (None, "name"), ("岩本", {"approved": True})),
        repeat=2,
    ):
        state = CollectionState(
            pending=IDS[:2],
            # Answered last to first; the agent gets them as they were asked.
            answers={
                each: Answer(value=value, source=source, user="U1")
                for each, (source, _, value) in reversed(
                    [*zip(IDS, answers, strict=False)]
                )
            },
            agui_thread_id="t",
            agui_answer_fields={
                each: field
                for each, (_, field, _) in zip(IDS, answers, strict=False)
                if field is not None
            },
            agui_forms={
                each: {"type": "object", "properties": {"approved": {}}}
                for each in IDS[:2]
            },
        )
        sent = build_agui_answers(state)
        assert list(sent) == list(IDS[:2])
        for each, (source, field, value) in zip(IDS, answers, strict=False):
            if source == "cancel":
                assert sent[each] is CANCELLED
            elif source == "input" and field is not None:
                assert sent[each] == {field: value}
            else:
                assert sent[each] == value


def _call(call_id: str, token: str = "") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": "delete_file", "arguments": "{}"},
        "metadata": {"ag-ui": {"heldCall": token}},
    }


def test_only_calls_without_a_result_are_open():
    for calls in product((None, "waits", "answered"), repeat=3):
        asked = [n for n, each in enumerate(calls) if each is not None]
        waiting = [n for n in asked if calls[n] == "waits"]
        results = [
            {"id": f"r-{n}", "role": "tool", "toolCallId": f"c-{n}", "content": "x"}
            for n in asked
            if n not in waiting
        ]
        said = {"id": "a-0", "role": "assistant", "content": "Hm."}
        user = {"id": "u-0", "role": "user", "content": "hi"}
        together = [
            {
                "id": "a-1",
                "role": "assistant",
                "content": "Let me see.",
                "toolCalls": [_call(f"c-{n}") for n in asked],
            }
        ]
        apart = [
            {"id": f"a-{n}", "role": "assistant", "toolCalls": [_call(f"c-{n}")]}
            for n in asked
        ]
        for messages, expected in (
            (
                together,
                [
                    {
                        "id": "a-1",
                        "role": "assistant",
                        "toolCalls": [_call(f"c-{n}") for n in waiting],
                    }
                ]
                if waiting
                else [],
            ),
            (apart, [apart[asked.index(n)] for n in waiting]),
        ):
            given = [user, said, *messages, *results]
            before = deepcopy(given)
            assert open_calls(given) == tuple(expected)
            assert given == before


# What Slack counts a character as: 1 for a letter, 2 for a slash, 6 for a
# kana. It drops metadata of more than 4,000 bytes, and the sizes below leave
# room for the JSON around the text.
COSTS = (("x", 1), ("/", 2), ("あ", 6))


def test_held_messages_are_kept_as_far_as_the_metadata_has_room():
    # A run that called two tools, got one result, and stopped on the other.
    for (filler, cost), size, token in product(
        COSTS, (0, 300, 600, 3000, 5000), ("t", "t" * 800, "t" * 5000)
    ):
        paused = {
            "id": "a-1",
            "role": "assistant",
            "content": "Let me see.",
            "toolCalls": [_call("c-1"), _call("c-2", token)],
        }
        result = {
            "id": "r-1",
            "role": "tool",
            "toolCallId": "c-1",
            "content": filler * size,
        }
        waiting = {
            "id": "a-1",
            "role": "assistant",
            "toolCalls": [_call("c-2", token)],
        }
        state = replace(EMPTY, agui_messages=(paused, result))
        payload = build_collection_metadata(state)["event_payload"]
        assert payload["pending"] == list(IDS)
        kept = payload.get("agui_messages")
        if len(token) == 5000:
            assert kept is None
        elif cost * size + len(token) <= 3000:
            assert kept == [paused, result]
        elif cost * size > 4000:
            assert kept == [waiting]
        else:
            assert kept in ([paused, result], [waiting])


def test_what_slack_would_drop_does_not_fit():
    for (filler, cost), held in product(COSTS, (False, True)):
        for size, fits in ((3000 // cost, True), (4000 // cost, False)):
            text = filler * size
            message = {"id": "a", "role": "user", "content": text}
            answer = Answer(value=text, source="input", user="U1")
            state = (
                replace(EMPTY, agui_messages=(message,))
                if held
                else replace(EMPTY, answers={"i-1": answer})
            )
            assert fits_metadata(state) == fits, (filler, held)


def test_answers_have_room_up_to_the_limit_whatever_else_is_held():
    large = ({"id": "a", "role": "user", "content": "x" * 4000},)
    for (filler, cost), held in product(COSTS, ((), large)):
        for size, fits in ((3000 // cost, True), (4000 // cost, False)):
            answer = Answer(value=filler * size, source="input", user="U1")
            state = replace(EMPTY, answers={"i-1": answer}, agui_messages=held)
            assert has_room_for_answers(state) == fits


def test_only_the_calls_that_wait_need_room():
    # What else is held gives way, however large.
    large = {"id": "a", "role": "user", "content": "x" * 5000}
    answered = {"id": "r-1", "role": "tool", "toolCallId": "c-1", "content": "x"}
    for size, others, waits in product(
        (0, 2000, 5000), ((), (large,)), (True, False, None)
    ):
        call = {
            "id": "a-1",
            "role": "assistant",
            "toolCalls": [_call("c-1", "t" * size)],
        }
        calls = () if waits is None else (call,) if waits else (call, answered)
        state = replace(EMPTY, agui_messages=(*others, *calls))
        before = deepcopy(state)
        assert has_room_for_open_calls(state) == (not waits or size < 5000)
        assert state == before


def test_a_paused_run_is_stored_unless_kept_whole_and_lost_when_none_is_kept():
    def calling(token: str) -> dict:
        calls = [_call("c-1", token)]
        return {"id": "a-1", "role": "assistant", "toolCalls": calls}

    small = {"id": "u-1", "role": "user", "content": "x"}
    large = {"id": "u-1", "role": "user", "content": "x" * 5000}
    # The messages held, whether they need storing, and whether none is kept
    # when they are not stored.
    runs: list[tuple[tuple[dict, ...], bool, bool]] = [
        ((), False, False),
        ((small,), False, False),
        ((small, calling("t")), False, False),
        # The call that waits is kept without the rest.
        ((large, calling("t")), True, False),
        ((large,), True, True),
        ((small, calling("t" * 5000)), True, True),
    ]
    for (held, stores, lost), forms in product(runs, ({}, {"i-2": FORM})):
        state = replace(EMPTY, agui_messages=held, agui_forms=forms)
        before = deepcopy(state)
        assert must_store_messages(state) == stores
        assert loses_paused_run(state) == lost
        assert state == before
        # Once stored, there is nothing left to store or to lose.
        stored = replace(state, agui_messages=(), agui_messages_key="k")
        assert not must_store_messages(stored)
        assert not loses_paused_run(stored)


def test_a_form_is_lost_when_its_schema_does_not_fit_whatever_else_is_held():
    large = ({"id": "a", "role": "user", "content": "x" * 5000},)
    for (filler, cost), held in product(COSTS, ((), large)):
        for size, lost in ((3000 // cost, False), (4000 // cost, True)):
            schema = {**FORM, "description": filler * size}
            state = replace(EMPTY, agui_messages=held, agui_forms={"i-2": schema})
            assert loses_form(state) == lost
            # Without a form there is none to lose, however little fits.
            answer = Answer(value=filler * size, source="input", user="U1")
            formless = replace(EMPTY, agui_messages=held, answers={"i-1": answer})
            assert not loses_form(formless)


def test_the_overflow_notice_goes_last_where_there_is_room():
    for count, text in product(range(51), ("too large", "日本 <b>")):
        blocks: list[dict] = [{"type": "divider"} for _ in range(count)]
        before = deepcopy(blocks)
        noticed = add_overflow_notice(blocks, text)
        notice = {"type": "context", "elements": [_plain(text)]}
        assert noticed == ([*before, notice] if count < 50 else before)
        assert blocks == before


# --- reading a press ------------------------------------------------------------

# What a button may carry that is no answer of Welt's.
NO_ENVELOPE: list[object] = [
    None,
    42,
    "",
    "not json",
    "[]",
    '"a string"',
    json.dumps({"v": "y"}),
    json.dumps({"iid": "", "v": "y"}),
    json.dumps({"iid": 1, "v": "y"}),
]


def test_a_button_answers_with_the_value_it_was_given():
    for interrupt_id, value in product(IDS, (*VALUES, False, 1, "", ["a", None])):
        for spaced in (None, (",", ":")):
            carried = json.dumps({"iid": interrupt_id, "v": value}, separators=spaced)
            read = parse_button_value(carried)
            # As JSON, so that True and 1 are told apart.
            assert json.dumps(read) == json.dumps([interrupt_id, value])
            action = {"type": "button", "action_id": "welt_interrupt_0_1"}
            pressed = parse_action_answer({**action, "value": carried})
            assert json.dumps(pressed) == json.dumps([interrupt_id, value, "option"])
    for value in (*NO_ENVELOPE, json.dumps({"iid": "i-1"})):
        assert parse_button_value(value) is None, value


def test_a_press_that_carries_no_answer_is_none():
    for value in NO_ENVELOPE:
        for action_id in (
            "welt_interrupt_0_0",
            "welt_interrupt_form_send_0",
            "welt_interrupt_form_cancel_0",
        ):
            action = {"type": "button", "action_id": action_id, "value": value}
            # A form's buttons carry the question alone.
            asks_nothing = value != json.dumps({"iid": "i-1"})
            assert (parse_action_answer(action) is None) == asks_nothing
    for action in (None, "not a dict", {}):
        assert parse_action_answer(action) is None


def test_typed_text_answers_the_question_its_field_names():
    # Text that reads like an option's value is still typed text.
    texts = ("Tokyo", "true", "n", " ", '{"iid":"i-9","v":1}')
    ids: list[tuple[object, str | None]] = [
        *((f"welt_interrupt_input_{each}", each) for each in IDS),
        ("welt_interrupt_input_", None),
        ("other_input", None),
        ("x_welt_interrupt_input_i-1", None),
        (42, None),
        (None, None),
    ]
    for (action_id, asked), text in product(ids, (*texts, "", None, 1)):
        action = {"type": "plain_text_input", "action_id": action_id, "value": text}
        expected = (asked, text, "input") if asked and text in texts else None
        assert parse_action_answer(action) == expected


def test_a_forms_buttons_name_their_question_and_which_was_pressed():
    for interrupt_id, index in product(IDS, (0, 1, 10)):
        for label, source in (("send", "form"), ("cancel", "cancel")):
            action = {
                "type": "button",
                "action_id": f"welt_interrupt_form_{label}_{index}",
                "value": json.dumps({"iid": interrupt_id}),
            }
            assert parse_action_answer(action) == (interrupt_id, None, source)


def test_a_press_without_its_message_or_its_timestamps_says_which():
    whole = {"ts": "2.0", "thread_ts": "1.0", "text": "Go?"}
    assert read_asked_message({"message": whole, "user": {}}) == AskedMessage(
        message=whole, ts="2.0", thread_ts="1.0"
    )
    for message in (None, "x", []):
        assert read_asked_message({"message": message}) == "that carried no message"
    assert read_asked_message({}) == "that carried no message"
    for name, wrong in product(("ts", "thread_ts"), (None, 1.0)):
        lacking = {key: value for key, value in whole.items() if key != name}
        for message in (lacking, {**lacking, name: wrong}):
            read = read_asked_message({"message": message})
            assert read == "without message timestamps"


def test_a_press_is_read_whole_or_says_the_first_thing_wrong_with_it():
    button = json.dumps({"iid": "i-1", "v": "y"})
    form = json.dumps({"iid": "i-1"})
    blocks = [{"type": "divider"}]
    # Each widget's action_id, type, and value, and what it answers with.
    widgets = (
        ("welt_interrupt_0_0", "button", button, "y", "option"),
        ("welt_interrupt_input_i-1", "plain_text_input", "Tokyo", "Tokyo", "input"),
        ("welt_interrupt_form_send_0", "button", form, None, "form"),
        ("welt_interrupt_form_cancel_0", "button", form, None, "cancel"),
    )
    for (action_id, kind, value, choice, source), named, readable, held in product(
        widgets, (True, False), (True, False), (True, False)
    ):
        action = {
            "type": kind,
            **({"action_id": action_id} if named else {}),
            "value": value if readable else "",
        }
        message: dict[str, object] = {
            "text": "Go?",
            **({"blocks": blocks} if held else {}),
        }
        before = deepcopy((message, action))
        press = read_press(message, action)
        assert (message, action) == before
        if not named:
            assert press == "without an action id"
        elif not readable:
            assert press == "with an unreadable answer"
        elif not held:
            assert press == "whose message has no blocks"
        else:
            assert press == Press(action_id, "i-1", choice, source, blocks)


# --- replace_answered_blocks ----------------------------------------------------


def test_an_answered_question_becomes_one_receipt_and_the_rest_stays():
    # Eleven questions, so that the second is told from the tenth and on.
    for kind, other, index in product(
        range(len(QUESTIONS)), range(len(QUESTIONS)), (0, 1, 10)
    ):
        kinds = [other] * 11
        kinds[index] = kind
        asked = [_question_blocks(each, n, f"i-{n}") for n, each in enumerate(kinds)]
        blocks = [block for question in asked for block in question]
        before = deepcopy(blocks)
        _, buttons, text_field = QUESTIONS[kind]
        presses: list[tuple[str, object, str]] = [
            (f"welt_interrupt_{index}_{n}", value, label)
            for n, (value, label, _) in enumerate(buttons)
        ]
        if text_field is not None:
            # A text field submits text; the receipt can show anything.
            field = f"welt_interrupt_input_i-{index}"
            presses += [
                (field, "Tokyo & <Yokohama>", "Tokyo & <Yokohama>"),
                (field, {"picked": "日本語"}, '{"picked": "日本語"}'),
            ]
        for action_id, answer, shown in presses:
            receipt = {
                "type": "context",
                "elements": [_plain(f"“{shown}” — answered by A <b>")],
            }
            expected = [
                block
                for n, question in enumerate(asked)
                for block in ([question[0], receipt] if n == index else question)
            ]
            replaced = replace_answered_blocks(
                blocks, action_id=action_id, presser_name="A <b>", answer=answer
            )
            assert replaced == expected
            assert blocks == before
            # Once answered, it is not answered again.
            assert (
                replace_answered_blocks(
                    expected, action_id=action_id, presser_name="B", answer=answer
                )
                is None
            )


def test_a_receipt_is_cut_to_what_a_line_holds():
    [body, field] = _question_blocks(2, 0, "i-1")
    for length in (1, 2900, 3000, 4000):
        replaced = replace_answered_blocks(
            [body, field],
            action_id="welt_interrupt_input_i-1",
            presser_name="T",
            answer="x" * length,
        )
        assert replaced is not None
        text = replaced[1]["elements"][0]["text"]
        whole = f"“{'x' * length}” — answered by T"
        assert len(text) == min(len(whole), 3000)
        assert text == whole if len(whole) <= 3000 else text.endswith("x…")


def test_only_the_block_that_was_pressed_is_replaced_when_ids_say_no_more():
    def button(action_id: str, text: object) -> dict:
        return {"type": "button", "text": text, "action_id": action_id}

    # Whatever has no widget of the question is kept as it came.
    foreign: list[object] = [
        "not a dict",
        {"type": "actions", "elements": "not a list"},
        {"type": "actions", "elements": ["not a dict"]},
        {"type": "input", "element": "not a dict"},
        {"type": "input", "element": {"action_id": "other"}},
        {
            "type": "actions",
            "block_id": "welt_interrupt_q_1",
            "elements": [button("welt_interrupt_1_0", _plain("Later"))],
        },
    ]
    labels: list[tuple[object, str]] = [
        (_plain("Go"), "Go"),
        # A button without a readable label gets a stand-in.
        (None, "Selected"),
        (_plain(""), "Selected"),
    ]
    for (text, shown), block_id in product(labels, ({}, {"block_id": "q_0"})):
        pressed = {
            "type": "actions",
            **block_id,
            "elements": [button("welt_interrupt_0_0", text)],
        }
        receipt = {
            "type": "context",
            "elements": [_plain(f"“{shown}” — answered by x")],
        }
        for position in range(len(foreign) + 1):
            replaced = replace_answered_blocks(
                [*foreign[:position], pressed, *foreign[position:]],
                action_id="welt_interrupt_0_0",
                presser_name="x",
                answer="y",
            )
            assert replaced == [*foreign[:position], receipt, *foreign[position:]]
    for blocks in (foreign, [], None, "not a list"):
        assert (
            replace_answered_blocks(
                blocks, action_id="welt_interrupt_0_0", presser_name="x", answer="y"
            )
            is None
        )


def test_a_notice_joins_the_last_receipt_and_adds_no_block():
    receipt = {"type": "context", "elements": [_plain("“Go” — answered by T")]}
    body = {"type": "markdown", "text": "Deploy?"}
    for count, text in product(range(1, 26), (":warning: No.", "<@U1> 日本")):
        blocks = [body, receipt] * count
        before = deepcopy(blocks)
        *rest, last = append_context_notice(blocks, text)
        assert rest == before[:-1]
        assert last == {
            "type": "context",
            "elements": [*receipt["elements"], _plain(text)],
        }
        assert blocks == before


# --- build_fallback_text ---------------------------------------------------------


def test_the_fallback_text_says_what_each_block_holds():
    shown: list[tuple[dict, str]] = [
        ({"type": "markdown", "text": "Send the invoice?"}, "Send the invoice?"),
        (
            {
                "type": "actions",
                "elements": [{"type": "button", "text": _plain("Approve")}],
            },
            "[buttons: Approve]",
        ),
        (
            {"type": "context", "elements": [_plain("“Yes” — answered by T")]},
            "[context: “Yes” — answered by T]",
        ),
    ]
    for size in range(4):
        for chosen in product(shown, repeat=size):
            text = build_fallback_text([block for block, _ in chosen], default="Hm?")
            assert text == ("\n\n".join(says for _, says in chosen) or "Hm?")


def test_the_fallback_text_is_cut_to_what_slack_takes():
    for length in (39_999, 40_000, 40_001, 50_000):
        blocks = [{"type": "markdown", "text": "x" * length}]
        text = build_fallback_text(blocks, default="?")
        assert len(text) == min(length, 40_000)
        assert text.endswith("…") == (length > 40_000)


# --- questions asked as a form -----------------------------------------------

ASKED = [
    Interrupt(id="i-1", name="q", reason={"message": "Fill in"}, form_schema=FORM),
    Interrupt(id="i-2", name="q", reason="Go?"),
    Interrupt(id="i-3", name="q", reason={"message": "When"}, form_schema=TIMED_FORM),
]
FORMS = CollectionState(
    pending=("i-1", "i-2", "i-3"),
    answers={},
    agui_thread_id="t",
    agui_forms={"i-1": FORM, "i-3": TIMED_FORM},
)
# A question asked with buttons, and one that was not asked here.
NO_FORM = ("i-2", "i-9")


def _entered(name: str | None, size: str | None, ok: str | None) -> dict:
    """The `state` of a press, holding what was entered in the form."""
    picked = None if ok is None else {"value": ok}
    fields = [
        {"type": "plain_text_input", "value": name},
        {"type": "plain_text_input", "value": size},
        {"type": "radio_buttons", "selected_option": picked},
    ]
    return {
        "values": {
            f"welt_interrupt_f_0.{n}": {"welt_form_field": field}
            for n, field in enumerate(fields)
        }
    }


def test_a_form_answers_with_the_fields_filled_or_says_what_is_wrong():
    # What is entered in each field, and what the agent gets; the name and
    # the size are required.
    sizes = {"3": 3, "1.5": 1.5, "x": None, None: None}
    choices = {"true": True, "false": False, None: None}
    for name, (size, number), (ok, picked) in product(
        ("日本", "a/b", None), sizes.items(), choices.items()
    ):
        read = read_form_answer(
            FORMS,
            interrupt_id="i-1",
            press_state=_entered(name, size, ok),
            time_zone=None,
        )
        wrong = [
            title
            for title, value in (("Name", name), ("Size", number))
            if value is None
        ]
        if wrong:
            assert isinstance(read, list)
            assert len(read) == len(wrong)
            for problem, title in zip(read, wrong, strict=True):
                assert title in problem
        else:
            filled = {"name": name, "size": number}
            assert read == (filled if picked is None else {**filled, "ok": picked})
    for interrupt_id in NO_FORM:
        entered = _entered("a", "1", None)
        assert (
            read_form_answer(
                FORMS, interrupt_id=interrupt_id, press_state=entered, time_zone=None
            )
            is None
        )


def test_only_a_form_with_a_date_time_needs_the_pressers_time_zone():
    needs = {"i-1": False, "i-2": False, "i-3": True, "i-9": False}
    for interrupt_id, expected in needs.items():
        assert form_needs_time_zone(FORMS, interrupt_id) == expected


def _press(source: str, interrupt_id: str, choice: object = None) -> Press:
    return Press("welt_interrupt_0", interrupt_id, choice, source, [])


def test_only_the_send_of_a_form_with_a_date_time_needs_a_time_zone():
    needing = [
        (source, interrupt_id)
        for source, interrupt_id in product(ANSWER_SOURCES, (*FORMS.pending, "i-9"))
        if needs_time_zone(_press(source, interrupt_id), FORMS)
    ]
    assert needing == [("form", "i-3")]


def test_a_press_answers_its_own_question_with_what_it_chose():
    earlier = Answer(value="y", source="option", user="U1")
    pressed = [("option", value) for value in VALUES]
    pressed += [("input", "日本"), ("cancel", None)]
    for (source, choice), answered in product(pressed, ((), ("i-1",), FORMS.pending)):
        state = replace(FORMS, answers=dict.fromkeys(answered, earlier))
        before = deepcopy(state)
        for interrupt_id in FORMS.pending:
            taken = take_answer(
                _press(source, interrupt_id, choice),
                state,
                user_id="U2",
                # What a form holds is no part of another widget's answer.
                press_state=_entered("a", "1", None),
                time_zone=None,
            )
            assert isinstance(taken, CollectionState)
            assert taken.answers[interrupt_id] == Answer(choice, source, "U2")
            others = {*state.answers} - {interrupt_id}
            assert {*taken.answers} == {*others, interrupt_id}
            assert all(taken.answers[each] == earlier for each in others)
            assert replace(taken, answers=state.answers) == before
            assert state == before


def test_a_sent_form_answers_with_its_fields_or_with_its_problems():
    for name, size in product(("日本", None), ("3", "x", None)):
        taken = take_answer(
            _press("form", "i-1"),
            FORMS,
            user_id="U2",
            press_state=_entered(name, size, None),
            time_zone=None,
        )
        if name is not None and size == "3":
            assert isinstance(taken, CollectionState)
            sent = {"name": name, "size": 3}
            assert taken.answers == {"i-1": Answer(sent, "form", "U2")}
        else:
            assert isinstance(taken, list)
            assert taken


def test_a_sent_date_time_is_read_in_the_pressers_time_zone():
    entered = {"type": "datetimepicker", "selected_date_time": 1700000000}
    for time_zone, at in (
        ("Asia/Tokyo", "2023-11-15T07:13:20+09:00"),
        ("America/New_York", "2023-11-14T17:13:20-05:00"),
    ):
        taken = take_answer(
            _press("form", "i-3"),
            FORMS,
            user_id="U2",
            press_state={
                "values": {"welt_interrupt_f_2.0": {"welt_form_field": entered}}
            },
            time_zone=time_zone,
        )
        assert isinstance(taken, CollectionState)
        assert taken.answers["i-3"].value == {"at": at}


def test_a_press_that_answers_nothing_asked_here_says_what_it_is():
    asked = dict.fromkeys(ANSWER_SOURCES, FORMS.pending)
    # A Send answers only a question that was asked as a form.
    asked["form"] = tuple(FORMS.agui_forms)
    for source, interrupt_id in product(ANSWER_SOURCES, (*FORMS.pending, *NO_FORM)):
        taken = take_answer(
            _press(source, interrupt_id),
            FORMS,
            user_id="U2",
            press_state=_entered("a", "1", None),
            time_zone=None,
        )
        assert isinstance(taken, str) == (interrupt_id not in asked[source])
        if isinstance(taken, str):
            assert ("Send" in taken) == (source == "form")


def test_an_answer_needs_room_only_while_another_question_is_open():
    earlier = Answer(value="y", source="option", user="U1")
    for (filler, cost), answered, source in product(
        COSTS, product((False, True), repeat=2), ("input", "form")
    ):
        others = [
            each for each, yes in zip(("i-2", "i-3"), answered, strict=True) if yes
        ]
        state = replace(FORMS, answers=dict.fromkeys(others, earlier))
        for size, fits in ((2000 // cost, True), (4000 // cost, False)):
            text = filler * size
            taken = take_answer(
                _press(source, "i-1", text if source == "input" else None),
                state,
                user_id="U2",
                press_state=_entered(text, "1", None),
                time_zone=None,
            )
            if fits or all(answered):
                assert isinstance(taken, CollectionState)
            else:
                assert taken is ANSWER_TOO_LONG


def test_what_is_wrong_shows_under_the_form_which_stays():
    blocks = build_interrupt_blocks(ASKED)
    before = deepcopy(blocks)
    # Where the form of each question ends, right after its buttons.
    ends = {
        interrupt_id: 1
        + next(
            n
            for n, block in enumerate(blocks)
            if block.get("block_id") == f"welt_interrupt_f_{index}.actions"
        )
        for interrupt_id, index in (("i-1", 0), ("i-3", 2))
    }
    for (interrupt_id, end), problems in product(
        ends.items(), (["Name is required."], ["Name is required.", "Size: a number."])
    ):
        shown = show_form_answer_problems(
            blocks, FORMS, interrupt_id=interrupt_id, problems=problems
        )
        assert [*shown[:end], *shown[end + 1 :]] == before
        assert shown[end]["type"] == "context"
        said = json.dumps(shown[end])
        assert all(problem in said for problem in problems)
        assert blocks == before
    for interrupt_id in NO_FORM:
        assert (
            show_form_answer_problems(
                blocks, FORMS, interrupt_id=interrupt_id, problems=["x"]
            )
            == before
        )


def test_a_form_becomes_a_receipt_saying_what_was_sent_and_by_whom():
    blocks = build_interrupt_blocks(ASKED)
    before = deepcopy(blocks)
    fields = [
        str(block.get("block_id", "")).startswith("welt_interrupt_f_0.")
        for block in blocks
    ]
    start, end = fields.index(True), fields.index(True) + sum(fields)
    receipts: list[tuple[object, str]] = [
        ({"name": "Ann", "size": 2}, "*Name*: Ann\n*Size*: 2\n— answered by {}"),
        ({"size": 2}, "*Size*: 2\n— answered by {}"),
        ({}, "Sent with no fields filled — answered by {}"),
        (None, "Cancelled by {}"),
    ]
    names = {"iwamot": "iwamot", "A <b> &": "A &lt;b&gt; &amp;"}
    for (answer, says), (name, shown) in product(receipts, names.items()):
        replaced = replace_answered_form(
            blocks, FORMS, interrupt_id="i-1", presser_name=name, answer=answer
        )
        receipt = {
            "type": "context",
            "block_id": "welt_interrupt_f_0.receipt",
            "elements": [
                {"type": "mrkdwn", "text": says.format(shown), "verbatim": True}
            ],
        }
        assert replaced == [*before[:start], receipt, *before[end:]]
        assert blocks == before
    for interrupt_id in NO_FORM:
        assert (
            replace_answered_form(
                blocks, FORMS, interrupt_id=interrupt_id, presser_name="a", answer={}
            )
            == before
        )


def test_an_answer_shows_in_place_of_whatever_widget_was_pressed():
    blocks = build_interrupt_blocks(ASKED)
    before = deepcopy(blocks)
    presses: list[tuple[Press, object, str]] = [
        (Press("welt_interrupt_1_0", "i-2", True, "option", blocks), True, "Approve"),
        (
            Press("welt_interrupt_form_send_0", "i-1", None, "form", blocks),
            {"name": "Ann", "size": 2},
            "Ann",
        ),
        (
            Press("welt_interrupt_form_cancel_0", "i-1", None, "cancel", blocks),
            None,
            "Cancelled",
        ),
    ]
    for press, answer, says in presses:
        shown = show_answer(press, FORMS, presser_name="iwamot", answer=answer)
        # One receipt is new, and what it replaced was the question's own.
        [receipt] = [block for block in shown if block not in before]
        assert says in json.dumps(receipt)
        assert "iwamot" in json.dumps(receipt)
        assert press.action_id in json.dumps(before)
        assert press.action_id not in json.dumps(shown)
        kept = [block for block in before if block in shown]
        assert [block for block in shown if block is not receipt] == kept
        assert blocks == before
        # Without the question's widgets, there is nothing to replace.
        again = replace(press, blocks=[blocks[0]])
        given = show_answer(again, FORMS, presser_name="iwamot", answer=answer)
        assert given == [blocks[0]]


# --- the parts, one by one -------------------------------------------------------


def test_a_reason_is_structured_whole_or_not_at_all():
    for reason, message, extra, declared in _reasons():
        # A reason that is not rendered by its message is not structured.
        whole = _expected(reason, message, extra, declared)
        parsed = _parse_structured_reason(reason, 12_000)
        if whole.text != message:
            assert parsed is None
            continue
        assert parsed is not None
        assert (parsed.text, parsed.input) == (message, whole.input)
        # The default buttons are not the reason's to give.
        asks = parsed.options or parsed.input is not None
        assert parsed.options == (whole.options if asks else ())
        assert bool(asks) == bool(declared)
    for reason in OTHER_REASONS:
        assert _parse_structured_reason(reason, 12_000) is None
    cut = _parse_structured_reason({"message": "x" * 11}, 10)
    assert cut == InterruptPrompt(text="x" * 9 + "…")


def test_alike_choices_are_listed_only_where_the_message_has_room():
    # Slack takes about 13,000 bytes of blocks as JSON escaped to ASCII, and 50
    # blocks, in a message with a markdown block.
    seen = set()
    for char, length, size, others in product(
        ("x", "あ"), (80, 300, 600, 1700), (2, 5, 25), (0, 10, 23)
    ):
        labels = [f"{char * length}{n:02}" for n in range(size)]
        reason = {
            "message": "Which?",
            "options": [{"value": n, "label": text} for n, text in enumerate(labels)],
        }
        asked = Interrupt(id="i-1", name="q", reason=reason)
        rest = [Interrupt(id=f"o-{n}", name="q", reason="Go?") for n in range(others)]
        blocks = build_interrupt_blocks([asked, *rest])
        alone = 2 * (1 + others)
        listed = len(blocks) > alone
        seen.add(listed)
        if listed:
            assert len(blocks) <= 50
            assert len(json.dumps(blocks)) <= 13_000
        else:
            wanted = "\n".join(f"{n}. {text}" for n, text in enumerate(labels, start=1))
            whole = len(json.dumps(blocks)) + len(json.dumps(wanted))
            assert whole > 12_000 or alone + 1 + len(wanted) // 3000 > 50
        shown = [button["text"]["text"] for button in blocks[-alone + 1]["elements"]]
        assert [label.startswith("1. ") for label in shown[:1]] == [listed]
    assert seen == {True, False}


def test_the_blocks_of_each_question_follow_each_other_however_many_there_are():
    choices = [ALIKE[0], "Cancel", ALIKE[1]]
    options = [{"value": n, "label": text} for n, text in enumerate(choices)]
    cut = f"{SAME_START[:74]}…"
    numbered = [f"{n}. {text}" for n, text in enumerate(choices, start=1)]
    listing = {"type": "section", "text": _plain("\n".join(numbered))}

    def asked(kind: int | None, n: int) -> Interrupt:
        if kind is None:
            reason: object = {"message": "Which?", "options": options}
        else:
            reason = QUESTIONS[kind][0]
        return Interrupt(id=f"i-{n}", name="q", reason=reason)

    def expected(kind: int | None, n: int, *, lists_alike: bool) -> list[dict]:
        if kind is not None:
            return _question_blocks(kind, n, f"i-{n}")
        labels = [cut, "Cancel", cut]
        if lists_alike:
            labels = [f"1. {SAME_START[:71]}…", "2. Cancel", f"3. {SAME_START[:71]}…"]
        elements = [
            {
                "type": "button",
                "text": _plain(label),
                "action_id": f"welt_interrupt_{n}_{place}",
                "value": {"iid": f"i-{n}", "v": place},
            }
            for place, label in enumerate(labels)
        ]
        group = f"welt_interrupt_q_{n}_options"
        return [
            {"type": "markdown", "text": "Which?"},
            *([listing] if lists_alike else []),
            {"type": "actions", "block_id": group, "elements": elements},
        ]

    # None is the question whose buttons read alike once cut.
    kinds = (None, *range(len(QUESTIONS)))
    # The last asks for more blocks than a message holds, which is not for this
    # function to refuse.
    stops = [
        *(stop for count in range(3) for stop in product(kinds, repeat=count)),
        (None,) * 30,
    ]
    for stop, lists_alike in product(stops, (True, False)):
        interrupts = [asked(kind, n) for n, kind in enumerate(stop)]
        before = deepcopy(interrupts)
        blocks = _build_question_blocks(interrupts, lists_alike=lists_alike)
        wanted = [
            block
            for n, kind in enumerate(stop)
            for block in expected(kind, n, lists_alike=lists_alike)
        ]
        assert json.dumps(_with_values_read(blocks)) == json.dumps(wanted)
        assert interrupts == before


def test_labels_are_alike_when_only_the_cut_makes_them_so():
    def alike(*labels: str) -> bool:
        return _are_labels_alike([Opt(value=None, label=label) for label in labels])

    for one, other in permutations((*ALIKE, "Cancel", "x" * 75, "x" * 74 + "y"), 2):
        assert alike(one, other) == (one in ALIKE and other in ALIKE)
        assert alike("Later", one, other) == alike(one, other)
        # A label an agent gave twice reads alike whole, so a list adds nothing.
        assert not alike(one, one)
    assert alike("x" * 76, "x" * 77)
    assert alike("x" * 76, "x" * 74 + "…")
    assert not alike()


def test_numbered_options_differ_from_the_given_only_by_their_number():
    given = [
        Opt(value=n, label=label, style=style)
        for n, (label, style) in enumerate(product(ALIKE, (None, "danger")))
    ]
    for size in range(len(given) + 1):
        numbered = _number_options(given[:size])
        assert len(numbered) == size
        for n, (option, plain) in enumerate(zip(numbered, given, strict=False)):
            assert option.label.partition(". ") == (str(n + 1), ". ", plain.label)
            assert replace(option, label=plain.label) == plain


def test_a_list_says_every_option_in_blocks_slack_takes():
    lengths = (1, 80, 1499, 1500, 2999, 3000)
    for size in (1, 2, 3):
        for chosen in product(lengths, repeat=size):
            labels = [f"{n}" * length for n, length in enumerate(chosen)]
            blocks = _list_options([Opt(value=None, label=label) for label in labels])
            texts = [block["text"]["text"] for block in blocks]
            assert "\n".join(texts) == "\n".join(labels)
            assert all(len(text) <= 3000 for text in texts)
            # No two blocks in a row would fit one.
            for one, other in pairwise(texts):
                first, *_ = other.split("\n")
                assert len(one) + 1 + len(first) > 3000
            for block in blocks:
                assert block["type"] == "section"
                assert block["text"]["type"] == "plain_text"
    [cut] = _list_options([Opt(value=None, label="x" * 3001)])
    assert _clipped(cut["text"]["text"], 3000)
    # As many of the longest choices as a question takes leave room for it.
    long = [Opt(value=None, label="x" * 3000)] * 25
    assert len(_list_options(long)) <= 48


def test_a_decision_keeps_welts_value_and_takes_the_looks_it_is_given():
    for default in DEFAULT_OPTIONS:
        assert _parse_decision({}, default) == default
        for label, style in product(("Deploy", "本番"), ("primary", "danger")):
            named = {"label": label}
            styled = {"style": style}
            assert _parse_decision(named, default) == replace(default, label=label)
            assert _parse_decision(styled, default) == replace(default, style=style)
            both = _parse_decision({**named, **styled}, default)
            assert both == Opt(value=default.value, label=label, style=style)
        for spec in (*BROKEN["approve"], None, []):
            assert _parse_decision(spec, default) is None


def test_options_are_read_in_order_or_not_at_all():
    for written, options in OPTIONS:
        before = deepcopy(written)
        # As text, so that True and 1 are told apart.
        assert repr(_parse_options(written)) == repr(options)
        assert written == before
    small = [pair for pair in OPTIONS if len(pair[0]) < 5]
    for (one, first), (two, second) in product(small, repeat=2):
        assert repr(_parse_options([*one, *two])) == repr((*first, *second))
        for broken in BROKEN["options"]:
            if isinstance(broken, list) and broken:
                assert _parse_options([*one, *broken, *two]) is None
    for broken in (*BROKEN["options"], None, {}):
        assert _parse_options(broken) is None


def test_json_is_written_compactly_and_reads_back():
    for value in (None, True, 1.5, "", "日本", 'a "b"\n', [1, "あ"], {"k": {"v": []}}):
        written = _as_json(value)
        assert json.dumps(json.loads(written)) == json.dumps(value)
        assert "\\u" not in written
        assert not {", ", ": "} & {written[at : at + 2] for at in range(len(written))}


def test_a_value_fits_a_button_while_its_json_is_within_1800_characters():
    # A quote and a backslash take two characters each in JSON.
    for text, cost in (("x", 1), ("あ", 1), ('"', 2), ("\\", 2)):
        for wrap, around in (
            (lambda choice: choice, len('""')),
            (lambda choice: {"env": choice}, len('{"env":""}')),
        ):
            for spent in (1798, 1800, 1802):
                value = wrap(text * ((spent - around) // cost))
                assert fits_button(value) == (spent <= 1800)
                if not fits_button(value):
                    continue
                # Slack takes 2,000, the interrupt's id included.
                reason = {"message": "Which?", "options": [{"value": value}]}
                asked = Interrupt(id="i" * 128, name="ask", reason=reason)
                [_, buttons] = build_interrupt_blocks([asked])
                [button] = buttons["elements"]
                assert len(button["value"]) <= 2000
                assert parse_button_value(button["value"]) == (asked.id, value)
    for value in (None, True, 0, "", [], {}):
        assert fits_button(value)


def test_a_text_field_takes_the_looks_it_is_given():
    for written, field in INPUTS:
        assert _parse_input_field(written) == field
    for label, multiline in product(("City", "都市"), (True, False)):
        both = {"label": label, "multiline": multiline}
        assert _parse_input_field(both) == InterruptInput(label, multiline)
    for broken in (*BROKEN["input"], None, []):
        assert _parse_input_field(broken) is None


def test_clipped_text_fits_and_shows_as_much_as_it_can():
    for text, limit in product(("", "a", "abc", "日本語です", "x" * 50), (1, 3, 5, 49)):
        clipped = _clip(text, limit)
        if len(text) <= limit:
            assert clipped == text
        else:
            assert _clipped(clipped, limit)
            assert text.startswith(clipped[:-1])


def test_fenced_json_reads_back_unless_it_is_cut():
    for reason in (*OTHER_REASONS, {"k": "日本", "n": [1, {"a": None}]}):
        whole = _fenced_json(reason, 12_000)
        inside = whole.removeprefix("```\n").removesuffix("\n```")
        assert json.dumps(json.loads(inside)) == json.dumps(reason)
        for limit in (9, 12, max(9, len(whole) - 1), len(whole)):
            fenced = _fenced_json(reason, limit)
            assert fenced.startswith("```\n")
            assert fenced.endswith("\n```")
            assert len(fenced) == min(limit, len(whole))


def test_a_schema_is_a_form_when_slack_can_show_it():
    for schema, names in ((FORM, ["name", "size", "ok"]), (TIMED_FORM, ["at"])):
        form = _form(schema)
        assert form is not None
        assert [each.name for each in form.fields] == names
    for schema in ({"type": "object"}, {}, {"type": "array"}, None):
        assert _form(schema) is None


# Schemas of one value, and the field a form asks each with.
VALUE_SCHEMAS: list[tuple[dict, str]] = [
    ({"type": "string"}, "text"),
    ({"type": "string", "maxLength": 5}, "text"),
    ({"type": "string", "format": "date"}, "date"),
    ({"type": "string", "enum": ["S", "L"]}, "choice"),
    ({"type": "integer", "minimum": 1}, "integer"),
    ({"type": "number"}, "number"),
    ({"type": "boolean"}, "boolean"),
    ({"type": "array", "items": {"enum": ["a", "b"]}}, "choices"),
]
# Schemas whose choices a form's field would not hold the answer to.
LOOSE_CHOICES: list[dict] = [
    {"type": "integer", "enum": [1, 2]},
    {"type": "number", "const": 1.5},
    {"enum": [1, "a"]},
]


def _nullable(schema: dict) -> list[dict]:
    """The ways to write the schema of a value that may be null."""
    null = {"type": "null"}
    ways = [{"anyOf": [schema, null]}, {"anyOf": [null, schema]}]
    if "enum" not in schema and "const" not in schema:
        kind = schema["type"]
        ways += [{**schema, "type": [kind, "null"]}, {**schema, "type": ["null", kind]}]
    return ways


def test_a_form_requires_a_value_unless_it_may_be_null():
    for (schema, kind), title in product(VALUE_SCHEMAS, (None, "Size")):
        named = {} if title is None else {"title": title}
        for spec, required in (
            ({**schema, **named}, True),
            *(({**way, **named}, False) for way in _nullable(schema)),
        ):
            before = deepcopy(spec)
            alone = parse_form_schema(spec)
            assert not isinstance(alone, str)
            [field] = alone.fields
            assert (field.kind, field.required) == (kind, required)
            assert field.title == (title or "Answer")
            for listed in ([], ["f"], ["f", "other"]):
                among = {
                    "type": "object",
                    "properties": {"other": {"type": "string"}, "f": spec},
                    "required": listed,
                }
                form = parse_form_schema(among)
                assert not isinstance(form, str)
                [other, field] = form.fields
                assert other.required == ("other" in listed)
                assert (field.name, field.kind) == ("f", kind)
                assert field.required == (required and "f" in listed)
            assert spec == before
    for schema in LOOSE_CHOICES:
        for spec in (schema, *_nullable(schema)):
            assert isinstance(parse_form_schema(spec), str)


def test_a_value_that_may_be_null_is_read_as_what_else_it_may_be():
    notes = {"title": "Size", "default": None}
    for schema, _ in VALUE_SCHEMAS:
        assert _without_null(schema) is None
        for way in _nullable(schema):
            assert _without_null(way) == schema
            # What is said beside the types is said of the value.
            assert _without_null({**way, **notes}) == {**schema, **notes}
    for schema in LOOSE_CHOICES:
        assert all(_without_null(way) is None for way in _nullable(schema))
    text, number = {"type": "string"}, {"type": "number"}
    for several in (
        {"anyOf": [text, number]},
        {"anyOf": [text, number, {"type": "null"}]},
        {"anyOf": [text]},
        {"type": ["string", "number"]},
        {"type": ["string", "number", "null"]},
        {},
    ):
        assert _without_null(several) is None


def test_only_the_choices_of_a_string_are_checked_by_a_form():
    assert all(_checks_choices(schema) for schema, _ in VALUE_SCHEMAS)
    assert not any(_checks_choices(schema) for schema in LOOSE_CHOICES)


def test_a_payload_has_null_for_each_field_left_empty_that_may_be_null():
    fields = {"a": 1, "b": "x", "c": False}
    for filled in product((False, True), repeat=3):
        for nullable in product((False, True), repeat=3):
            schema = {
                "type": "object",
                "properties": {
                    name: {"anyOf": [{"type": "string"}, {"type": "null"}]}
                    if may
                    else {"type": "string"}
                    for name, may in zip(fields, nullable, strict=True)
                },
            }
            given = {
                name: value
                for (name, value), yes in zip(fields.items(), filled, strict=True)
                if yes
            }
            before = deepcopy(given)
            payload = build_form_payload(schema, given)
            assert given == before
            assert payload == {
                name: value if yes else None
                for (name, value), yes, may in zip(
                    fields.items(), filled, nullable, strict=True
                )
                if yes or may
            }
    # A value that is not an object is sent as itself.
    for value in fields.values():
        assert build_form_payload({"type": "integer"}, {"Answer": value}) is value
    assert build_form_payload({"type": ["integer", "null"]}, {}) is None


def test_each_question_has_a_form_id_of_its_own():
    ids = [_form_id(index) for index in range(50)]
    assert len(set(ids)) == 50
    assert all(INTERRUPT_ACTION_PATTERN.match(each) for each in ids)
    # No other widget of a question claims a form's blocks.
    assert all(_widget_group(each) is None for each in ids)


def test_the_blocks_of_a_form_name_its_question_and_nothing_else():
    for index, interrupt_id, (schema, count) in product(
        (0, 1, 10), IDS, ((FORM, 3), (TIMED_FORM, 1))
    ):
        asked = Interrupt(id=interrupt_id, name="q", reason="?", form_schema=schema)
        *fields, actions = _form_blocks(asked, index)
        assert [field["block_id"] for field in fields] == [
            f"{_form_id(index)}.{n}" for n in range(count)
        ]
        read = [parse_action_answer(button) for button in actions["elements"]]
        assert read == [(interrupt_id, None, "form"), (interrupt_id, None, "cancel")]
    for schema in ({"type": "object"}, None):
        asked = Interrupt(id="i-1", name="q", reason="?", form_schema=schema)
        with pytest.raises(ValueError, match="i-1 has no form"):
            _form_blocks(asked, 0)


def test_a_forms_button_carries_the_question_it_answers():
    for interrupt_id, more in product(IDS, ({}, {"v": "y"})):
        value = json.dumps({**more, "iid": interrupt_id})
        assert _form_button_interrupt(value) == interrupt_id
    for value in (*NO_ENVELOPE, "{}"):
        assert _form_button_interrupt(value) is None


def test_metadata_holds_what_is_set_of_a_state():
    for state, payload in _states():
        before = deepcopy(state)
        metadata = _collection_metadata(state)
        assert metadata == {"event_type": "welt_interrupt", "event_payload": payload}
        assert json.loads(json.dumps(metadata)) == metadata
        assert state == before


def test_only_whole_answers_are_read():
    whole = {
        f"i-{n}": ({"value": value, "source": source, "user": "U1"}, value, source)
        for n, (value, source) in enumerate(product((*VALUES, ""), ANSWER_SOURCES))
    }
    recorded: dict[object, object] = {key: each[0] for key, each in whole.items()}
    mangled: dict[object, object] = {
        "m-1": "y",
        "m-2": None,
        "m-3": {},
        "m-4": {"source": "option", "user": "U1"},
        "m-5": {"value": "y", "user": "U1"},
        "m-6": {"value": "y", "source": "option"},
        "m-7": {"value": "y", "source": "button", "user": "U1"},
        "m-8": {"value": "y", "source": "option", "user": None},
        7: {"value": "y", "source": "option", "user": "U1"},
    }
    assert _parsed_answers({**mangled, **recorded}) == {
        key: Answer(value=value, source=source, user="U1")
        for key, (_, value, source) in whole.items()
    }
    assert _parsed_answers(mangled) == {}


def test_the_form_of_a_question_is_found_by_the_place_it_was_asked_in():
    for ids in permutations(FORMS.pending):
        state = replace(FORMS, pending=ids)
        for index, interrupt_id in enumerate(ids):
            asked = _asked_form(state, interrupt_id)
            if interrupt_id in NO_FORM:
                assert asked is None
                continue
            assert asked == (
                _form_id(index),
                _form(FORMS.agui_forms[interrupt_id]),
            )
        assert _asked_form(state, "i-9") is None
        # A form kept for a question that is not asked here is no form.
        for interrupt_id in FORMS.agui_forms:
            left = tuple(each for each in ids if each != interrupt_id)
            assert _asked_form(replace(state, pending=left), interrupt_id) is None


def test_an_escaped_name_holds_no_markup_and_reads_as_written():
    for pieces in product(("&", "<", ">", "&lt;", "@U1", "岩"), repeat=3):
        name = "".join(pieces)
        escaped = _escape_mrkdwn(name)
        assert "<" not in escaped
        assert ">" not in escaped
        assert html.unescape(escaped) == name


def test_the_widgets_of_a_question_share_a_group_and_no_other_question_does():
    def groups(kind: int, index: int) -> set[str | None]:
        _, *widgets = _question_blocks(kind, index, "i-1")
        return {_widget_group(block["block_id"]) for block in widgets}

    for kind in range(len(QUESTIONS)):
        each = [groups(kind, index) for index in range(12)]
        assert all(len(group) == 1 and None not in group for group in each)
        assert len(set().union(*each)) == 12
    for block_id in (None, 1, "", "welt_interrupt_q_1", "options", "q_options_0"):
        assert _widget_group(block_id) is None


def test_a_receipt_is_labelled_by_the_block_that_was_pressed():
    for kind, index in product(range(len(QUESTIONS)), (0, 10)):
        body, *widgets = _question_blocks(kind, index, "i-1")
        for block in widgets:
            if block["type"] == "actions":
                pressed = {
                    button["action_id"]: button["text"]["text"]
                    for button in block["elements"]
                }
            else:
                pressed = {block["element"]["action_id"]: "Tokyo"}
            for action_id, label in pressed.items():
                assert _receipt_label(block, action_id, "Tokyo") == label
                # The other blocks do not hold the widget.
                for other in (body, *widgets):
                    if other is not block:
                        assert _receipt_label(other, action_id, "Tokyo") is None
            assert _receipt_label(block, "welt_interrupt_99_0", "Tokyo") is None
    for block in (None, "x", {}, {"type": "actions"}, {"type": "input"}):
        assert _receipt_label(block, "welt_interrupt_0_0", "Tokyo") is None
