from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from itertools import product

import pytest

from app.interrupt_logic import (
    DEFAULT_OPTIONS,
    METADATA_EVENT_TYPE,
    Answer,
    CollectionState,
    InterruptInput,
    InterruptOption,
    InterruptPrompt,
    add_overflow_notice,
    append_context_notice,
    build_agui_answers,
    build_collection_metadata,
    build_fallback_text,
    build_interrupt_blocks,
    derive_interrupt_prompt,
    fits_metadata,
    form_needs_time_zone,
    has_room_for_answers,
    initial_collection_state,
    is_fully_answered,
    parse_action_answer,
    parse_button_value,
    parse_collection_state,
    read_form_answer,
    record_answer,
    replace_answered_blocks,
    replace_answered_form,
    show_form_answer_problems,
)
from app.stream_logic import CANCELLED, Interrupt

# --- derive_interrupt_prompt: the structured shape ---------------------------


def test_structured_reason_renders_message_and_options():
    reason = {
        "message": "Deploy to prod?",
        "options": [
            {"value": "approve", "label": "Deploy", "style": "primary"},
            {"value": "reject", "label": "Cancel"},
        ],
    }

    assert derive_interrupt_prompt(reason) == InterruptPrompt(
        text="Deploy to prod?",
        options=(
            InterruptOption(value="approve", label="Deploy", style="primary"),
            InterruptOption(value="reject", label="Cancel"),
        ),
    )


def test_structured_option_label_defaults_to_its_value():
    reason = {"message": "Sure?", "options": [{"value": "y"}]}

    assert derive_interrupt_prompt(reason).options == (
        InterruptOption(value="y", label="y", style=None),
    )


def test_structured_option_value_is_any_json_value():
    reason = {
        "message": "Sure?",
        "options": [
            {"value": False, "label": "No"},
            {"value": 42},
            {"value": {"decision": "hold"}, "label": "Hold"},
        ],
    }

    assert derive_interrupt_prompt(reason).options == (
        InterruptOption(value=False, label="No", style=None),
        InterruptOption(value=42, label="42", style=None),
        InterruptOption(value={"decision": "hold"}, label="Hold", style=None),
    )


def test_structured_option_value_is_capped_by_its_json_length():
    # `["…"]` spends four characters of the budget on top of the text.
    fits = {"message": "Sure?", "options": [{"value": ["v" * 1796]}]}
    over = {"message": "Sure?", "options": [{"value": ["v" * 1797]}]}

    assert derive_interrupt_prompt(fits).options != DEFAULT_OPTIONS
    assert derive_interrupt_prompt(over).options == DEFAULT_OPTIONS


def test_structured_danger_style_is_kept():
    reason = {"message": "Sure?", "options": [{"value": "n", "style": "danger"}]}

    assert derive_interrupt_prompt(reason).options[0].style == "danger"


def test_structured_message_is_kept_verbatim_and_clipped():
    reason = {"message": "a <b> & c" + "x" * 12000, "options": [{"value": "y"}]}

    text = derive_interrupt_prompt(reason).text

    assert text.startswith("a <b> & c")
    assert len(text) == 12000
    assert text.endswith("…")


# --- derive_interrupt_prompt: fallbacks --------------------------------------


def test_string_reason_gets_default_buttons():
    prompt = derive_interrupt_prompt(
        'Tool "use_aws" requires human approval. Input: {"region": "us-east-1"}'
    )

    assert prompt.text == (
        'Tool "use_aws" requires human approval. Input: {"region": "us-east-1"}'
    )
    assert prompt.options == DEFAULT_OPTIONS
    assert prompt.input is None


def test_message_only_reason_renders_as_its_message_with_default_buttons():
    prompt = derive_interrupt_prompt({"message": "Deleting a file. OK?"})

    assert prompt == InterruptPrompt(
        text="Deleting a file. OK?", options=DEFAULT_OPTIONS
    )


def test_default_buttons_answer_with_booleans():
    assert DEFAULT_OPTIONS == (
        InterruptOption(value=True, label="Approve", style="primary"),
        InterruptOption(value=False, label="Reject", style="danger"),
    )


def test_a_reason_asking_only_for_text_keeps_the_field_alone():
    prompt = derive_interrupt_prompt({"message": "Notes?", "input": {}})

    assert prompt.options == ()


def test_string_reason_is_kept_verbatim_and_clipped():
    prompt = derive_interrupt_prompt("<ok> & " + "x" * 12000)

    assert prompt.text.startswith("<ok> & ")
    assert len(prompt.text) == 12000
    assert prompt.text.endswith("…")


def test_single_key_dict_reason_falls_back_to_a_code_block():
    prompt = derive_interrupt_prompt({"reason": "Authorize get_patient_vitals"})

    assert prompt.text == ('```\n{\n  "reason": "Authorize get_patient_vitals"\n}\n```')
    assert prompt.options == DEFAULT_OPTIONS


def test_raw_data_dict_reason_falls_back_to_a_code_block():
    prompt = derive_interrupt_prompt({"paths": ["/etc/passwd", "/etc/shadow"]})

    assert prompt.text.startswith("```\n{\n")
    assert '"/etc/passwd"' in prompt.text
    assert prompt.options == DEFAULT_OPTIONS


def test_none_reason_falls_back_to_a_code_block():
    assert derive_interrupt_prompt(None).text == "```\nnull\n```"


def test_empty_string_reason_falls_back_to_a_code_block():
    assert derive_interrupt_prompt("").text == '```\n""\n```'


def test_code_block_fallback_is_kept_verbatim_and_clipped_inside_the_fence():
    prompt = derive_interrupt_prompt({"cmd": "<rm> & " + "y" * 13000})

    assert "<rm> &" in prompt.text
    assert len(prompt.text) == 12000
    assert prompt.text.endswith("…\n```")


def test_almost_structured_reasons_fall_back():
    base_option = {"value": "y", "label": "Yes"}
    almost = [
        {"message": "Sure?", "options": [base_option], "extra": True},
        {"options": [base_option]},
        {"message": 42, "options": [base_option]},
        {"message": "", "options": [base_option]},
        {"message": "Sure?", "options": "not a list"},
        {"message": "Sure?", "options": []},
        {"message": "Sure?", "options": [base_option] * 26},
        {"message": "Sure?", "options": ["not a dict"]},
        {"message": "Sure?", "options": [{"value": "y", "emoji": True}]},
        {"message": "Sure?", "options": [{"label": "Yes"}]},
        # An unlabelled empty string leaves the button with no label.
        {"message": "Sure?", "options": [{"value": ""}]},
        {"message": "Sure?", "options": [{"value": "v" * 1799}]},
        {"message": "Sure?", "options": [{"value": "y", "label": 42}]},
        {"message": "Sure?", "options": [{"value": "y", "label": ""}]},
        {"message": "Sure?", "options": [{"value": "y", "style": "default"}]},
        {"message": "Sure?", "options": [{"value": "y", "style": 42}]},
        {"message": "Sure?", "options": [{"value": "y", "style": None}]},
    ]

    for reason in almost:
        assert derive_interrupt_prompt(reason).options == DEFAULT_OPTIONS, reason


def test_value_at_the_length_cap_still_matches_the_structured_shape():
    reason = {"message": "Sure?", "options": [{"value": "v" * 1798}]}

    assert derive_interrupt_prompt(reason).options != DEFAULT_OPTIONS


def test_input_reason_renders_a_text_field():
    reason = {"message": "Which city?", "input": {"label": "City"}}

    assert derive_interrupt_prompt(reason) == InterruptPrompt(
        text="Which city?",
        input=InterruptInput(label="City", multiline=False),
    )


def test_input_reason_defaults_and_multiline():
    prompt = derive_interrupt_prompt({"message": "Notes?", "input": {}})
    assert prompt.input == InterruptInput(label="Answer", multiline=False)

    multiline = derive_interrupt_prompt(
        {"message": "Notes?", "input": {"multiline": True}}
    )
    assert multiline.input == InterruptInput(label="Answer", multiline=True)


def test_mixed_reason_carries_both_buttons_and_field():
    reason = {
        "message": "Which city?",
        "options": [{"value": "tokyo", "label": "Tokyo"}],
        "input": {"label": "City"},
    }

    prompt = derive_interrupt_prompt(reason)

    assert prompt.options == (InterruptOption(value="tokyo", label="Tokyo"),)
    assert prompt.input == InterruptInput(label="City", multiline=False)


def test_approve_and_reject_take_welts_own_wording_and_values():
    reason = {"message": "Deploy?", "approve": {}, "reject": {}}

    prompt = derive_interrupt_prompt(reason)

    assert prompt.options == DEFAULT_OPTIONS
    assert prompt.input is None


def test_approve_and_reject_are_worded_by_the_reason_when_it_says_so():
    reason = {
        "message": "Deploy?",
        "approve": {"label": "Deploy", "style": "danger"},
        "reject": {"label": "Cancel"},
    }

    prompt = derive_interrupt_prompt(reason)

    assert prompt.options == (
        InterruptOption(value=True, label="Deploy", style="danger"),
        InterruptOption(value=False, label="Cancel", style="danger"),
    )


def test_a_reason_keeps_only_the_decision_it_named():
    prompt = derive_interrupt_prompt({"message": "Ready?", "approve": {}})

    assert prompt.options == (
        InterruptOption(value=True, label="Approve", style="primary"),
    )


def test_decisions_render_ahead_of_the_reasons_own_buttons():
    reason = {
        "message": "Deploy?",
        "reject": {},
        "options": [{"value": "later", "label": "Ask me later"}],
        "approve": {},
    }

    prompt = derive_interrupt_prompt(reason)

    assert [option.label for option in prompt.options] == [
        "Approve",
        "Reject",
        "Ask me later",
    ]


def test_decisions_combine_with_a_field():
    reason = {"message": "Deploy?", "approve": {}, "input": {"label": "Or say why"}}

    prompt = derive_interrupt_prompt(reason)

    assert prompt.options == (
        InterruptOption(value=True, label="Approve", style="primary"),
    )
    assert prompt.input == InterruptInput(label="Or say why")


def test_an_option_answering_as_a_named_decision_falls_back():
    colliding = [
        {"message": "Deploy?", "approve": {}, "options": [{"value": True}]},
        {"message": "Deploy?", "reject": {}, "options": [{"value": False}]},
    ]

    for reason in colliding:
        assert derive_interrupt_prompt(reason).options == DEFAULT_OPTIONS, reason


def test_a_number_beside_a_named_decision_is_not_a_collision():
    reason = {"message": "How many?", "approve": {}, "options": [{"value": 1}]}

    prompt = derive_interrupt_prompt(reason)

    assert [option.value for option in prompt.options] == [True, 1]


def test_named_decisions_count_against_the_button_cap():
    base_option = {"value": "y", "label": "Yes"}
    reason = {
        "message": "Sure?",
        "approve": {},
        "reject": {},
        "options": [base_option] * 24,
    }

    assert derive_interrupt_prompt(reason).options == DEFAULT_OPTIONS


def test_almost_decision_reasons_fall_back():
    almost = [
        {"message": "Deploy?", "approve": "yes"},
        {"message": "Deploy?", "approve": {"value": True}},
        {"message": "Deploy?", "approve": {"label": ""}},
        {"message": "Deploy?", "approve": {"label": 42}},
        {"message": "Deploy?", "approve": {"style": "default"}},
        {"message": "Deploy?", "approve": {"style": 42}},
        {"message": "Deploy?", "reject": {"style": None}},
    ]

    for reason in almost:
        assert derive_interrupt_prompt(reason).options == DEFAULT_OPTIONS, reason


def test_almost_input_reasons_fall_back():
    almost = [
        {"message": "Q?", "input": "not a dict"},
        {"message": "Q?", "input": {"label": ""}},
        {"message": "Q?", "input": {"label": 42}},
        {"message": "Q?", "input": {"multiline": "yes"}},
        {"message": "Q?", "input": {"placeholder": "hm"}},
        {"message": "Q?", "input": {}, "options": "not a list"},
        {"message": "Q?", "input": {}, "extra": True},
    ]

    for reason in almost:
        prompt = derive_interrupt_prompt(reason)
        assert prompt.input is None, reason
        assert prompt.options == DEFAULT_OPTIONS, reason


# --- build_interrupt_blocks ---------------------------------------------------


def test_blocks_carry_one_section_and_one_actions_row_per_interrupt():
    interrupts = [
        Interrupt(id="i-1", name="a", reason="First?"),
        Interrupt(
            id="i-2",
            name="b",
            reason={
                "message": "Second?",
                "options": [{"value": "go", "style": "primary"}],
            },
        ),
    ]

    blocks = build_interrupt_blocks(interrupts)

    # The first question is a fallback rendering, so it gets the default
    # widgets: the Approve / Reject buttons, and no free-text field.
    assert [block["type"] for block in blocks] == [
        "markdown",
        "actions",
        "markdown",
        "actions",
    ]
    assert blocks[0] == {"type": "markdown", "text": "First?"}
    assert blocks[2] == {"type": "markdown", "text": "Second?"}

    first_row = blocks[1]["elements"]
    assert [element["action_id"] for element in first_row] == [
        "welt_interrupt_0_0",
        "welt_interrupt_0_1",
    ]
    assert json.loads(first_row[0]["value"]) == {"iid": "i-1", "v": True}
    assert first_row[0]["style"] == "primary"
    assert first_row[1]["style"] == "danger"
    assert blocks[1]["block_id"] == "welt_interrupt_q_0_options"

    second_row = blocks[3]["elements"]
    assert second_row[0]["action_id"] == "welt_interrupt_1_0"
    assert json.loads(second_row[0]["value"]) == {"iid": "i-2", "v": "go"}


def test_block_button_labels_are_clipped():
    reason = {"message": "Sure?", "options": [{"value": "y", "label": "L" * 80}]}
    blocks = build_interrupt_blocks([Interrupt(id="i-1", name="a", reason=reason)])

    label = blocks[1]["elements"][0]["text"]["text"]

    assert len(label) == 75
    assert label.endswith("…")


def test_input_reason_becomes_an_input_block():
    reason = {"message": "Which city?", "input": {"label": "City"}}
    blocks = build_interrupt_blocks([Interrupt(id="i-1", name="q", reason=reason)])

    assert blocks[0] == {"type": "markdown", "text": "Which city?"}
    assert blocks[1] == {
        "type": "input",
        "block_id": "welt_interrupt_q_0_input",
        "dispatch_action": True,
        "label": {"type": "plain_text", "text": "City"},
        "element": {
            "type": "plain_text_input",
            "action_id": "welt_interrupt_input_i-1",
            "multiline": False,
            "dispatch_action_config": {"trigger_actions_on": ["on_enter_pressed"]},
        },
    }


def test_bodies_split_the_cumulative_markdown_budget():
    # Slack's 12,000-character markdown cap is cumulative across a message,
    # so two questions get 6,000 each.
    interrupts = [
        Interrupt(id="i-1", name="a", reason="a" * 12000),
        Interrupt(id="i-2", name="b", reason="b" * 12000),
    ]

    blocks = build_interrupt_blocks(interrupts)

    bodies = [block["text"] for block in blocks if block["type"] == "markdown"]
    assert [len(body) for body in bodies] == [6000, 6000]
    assert all(body.endswith("…") for body in bodies)


def test_a_stop_filling_one_message_renders():
    # 25 questions with buttons alone are 50 blocks, the cap; so are 16
    # questions carrying both buttons and a field (48) plus one with buttons.
    button_only = [
        Interrupt(id=f"i-{i}", name="q", reason="Continue?") for i in range(25)
    ]
    mixed = [
        Interrupt(
            id=f"i-{i}",
            name="q",
            reason={"message": "Which?", "approve": {}, "input": {}},
        )
        for i in range(16)
    ] + [Interrupt(id="i-16", name="q", reason="Continue?")]

    assert len(build_interrupt_blocks(button_only)) == 50
    assert len(build_interrupt_blocks(mixed)) == 50


def test_a_stop_overflowing_one_message_is_refused():
    # One more question than the message holds: nothing renders, since a
    # message carrying only some of the questions could not be answered
    # completely.
    button_only = [
        Interrupt(id=f"i-{i}", name="q", reason="Continue?") for i in range(26)
    ]
    mixed = [
        Interrupt(
            id=f"i-{i}",
            name="q",
            reason={"message": "Which?", "approve": {}, "input": {}},
        )
        for i in range(17)
    ]

    with pytest.raises(ValueError, match="26 interrupts need 52 blocks"):
        build_interrupt_blocks(button_only)
    with pytest.raises(ValueError, match="17 interrupts need 51 blocks"):
        build_interrupt_blocks(mixed)


# --- collection state ----------------------------------------------------------


def test_initial_state_and_metadata_wrap():
    interrupts = [
        Interrupt(id="i-1", name="a", reason=None),
        Interrupt(id="i-2", name="b", reason=None),
    ]

    state = initial_collection_state(interrupts, agui_thread_id="t")

    assert state == CollectionState(
        pending=("i-1", "i-2"), answers={}, agui_thread_id="t"
    )
    assert build_collection_metadata(state) == {
        "event_type": METADATA_EVENT_TYPE,
        "event_payload": {
            "agui_thread_id": "t",
            "pending": ["i-1", "i-2"],
            "answers": {},
        },
    }


def test_the_ag_ui_thread_survives_the_message_and_the_answers():
    interrupts = [Interrupt(id="i-1", name="a", reason=None)]
    for thread_id in ("thread-1", "日本"):
        state = initial_collection_state(interrupts, agui_thread_id=thread_id)
        answered = record_answer(
            state, interrupt_id="i-1", value=True, source="option", user_id="U1"
        )
        assert answered is not None
        for each in (state, answered):
            assert each.agui_thread_id == thread_id
            message = {"metadata": build_collection_metadata(each)}
            assert parse_collection_state(message) == each


def test_an_ag_ui_question_is_resumed_with_what_it_takes():
    interrupts = [
        Interrupt(id="i-1", name="a", reason=None, answer_field="name"),
        Interrupt(id="i-2", name="b", reason=None),
        Interrupt(id="i-3", name="c", reason=None),
    ]
    state = initial_collection_state(interrupts, agui_thread_id="thread-1")
    for interrupt_id, value, source in (
        ("i-3", "typed", "input"),
        ("i-1", "岩本", "input"),
        ("i-2", {"approved": True}, "option"),
    ):
        answered = record_answer(
            state, interrupt_id=interrupt_id, value=value, source=source, user_id="U1"
        )
        assert answered is not None
        message = {"metadata": build_collection_metadata(answered)}
        state = parse_collection_state(message)
        assert state == answered

    assert build_agui_answers(state) == {
        "i-1": {"name": "岩本"},
        "i-2": {"approved": True},
        "i-3": "typed",
    }


def _call(call_id: str, token: str = "") -> dict:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": "delete_file", "arguments": "{}"},
        "metadata": {"ag-ui": {"heldCall": token}},
    }


def test_a_state_says_where_its_messages_are_kept():
    interrupts = [Interrupt(id="i-1", name="a", reason=None)]
    small = initial_collection_state(
        interrupts, agui_thread_id="t", agui_messages=({"id": "a", "role": "user"},)
    )
    large = replace(small, agui_messages=({**small.agui_messages[0], "c": "x" * 4000},))
    stored = replace(small, agui_messages=(), agui_messages_key="paused-runs/1.json")

    assert fits_metadata(small)
    assert not fits_metadata(large)
    assert parse_collection_state({"metadata": build_collection_metadata(stored)}) == (
        stored
    )


def test_answers_have_room_up_to_the_limit_whatever_else_is_held():
    state = initial_collection_state(
        [Interrupt(id="i-1", name="a", reason=None), Interrupt("i-2", "b", None)],
        agui_thread_id="t",
        agui_messages=({"id": "a", "role": "user", "content": "x" * 4000},),
    )
    for character, size in (("x", 1), ("/", 2), ("\u3042", 6)):
        answered = [
            record_answer(
                state,
                interrupt_id="i-1",
                value=character * length,
                source="input",
                user_id="U1",
            )
            for length in (3000 // size, 4000 // size)
        ]
        kept, dropped = (answer for answer in answered if answer is not None)
        assert has_room_for_answers(kept)
        carried = parse_collection_state({"metadata": build_collection_metadata(kept)})
        assert carried is not None
        assert carried.answers == kept.answers
        assert not has_room_for_answers(dropped)


def test_the_overflow_notice_goes_last_where_there_is_room():
    for count in (2, 49):
        blocks = [{"type": "divider"} for _ in range(count)]
        *rest, notice = add_overflow_notice(blocks, "too large")
        assert rest == blocks
        assert notice["elements"] == [{"type": "plain_text", "text": "too large"}]
    full = [{"type": "divider"} for _ in range(50)]
    assert add_overflow_notice(full, "too large") == full


def test_held_messages_are_kept_as_far_as_the_metadata_has_room():
    # What Slack counts: 1 for a letter, 2 for a slash, 6 for a kana.
    # A run that called two tools, got one result, and stopped on the other.
    for filler, cost in (("x", 1), ("/", 2), ("あ", 6)):
        for size in (0, 300, 600, 3000, 5000):
            for token in ("t", "t" * 800, "t" * 5000):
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
                state = CollectionState(
                    pending=("c-2",),
                    answers={},
                    agui_thread_id="thread-1",
                    agui_messages=(paused, result),
                )

                metadata = build_collection_metadata(state)
                read = parse_collection_state({"metadata": metadata})

                assert read is not None
                assert read.pending == ("c-2",)
                if len(token) == 5000:
                    assert read.agui_messages == ()
                elif cost * size + len(token) <= 3000:
                    assert read.agui_messages == (paused, result)
                elif cost * size > 4000:
                    assert read.agui_messages == (waiting,)
                else:
                    assert read.agui_messages in ((paused, result), (waiting,))


def test_metadata_carries_only_json_types():
    state = CollectionState(
        pending=("i-1",),
        answers={"i-1": Answer(value="y", source="option", user="U1")},
        agui_thread_id="t",
    )

    payload = build_collection_metadata(state)["event_payload"]

    assert payload == {
        "pending": ["i-1"],
        "answers": {"i-1": {"value": "y", "source": "option", "user": "U1"}},
        "agui_thread_id": "t",
    }


def test_collection_state_rejects_foreign_or_broken_messages():
    intact = {"agui_thread_id": "t", "pending": ["i-1"], "answers": {}}
    broken = [
        "not a dict",
        {},
        {"metadata": "not a dict"},
        {"metadata": {"event_type": "other", "event_payload": intact}},
        {"metadata": {"event_type": METADATA_EVENT_TYPE, "event_payload": "x"}},
        {
            "metadata": {
                "event_type": METADATA_EVENT_TYPE,
                "event_payload": {"agui_thread_id": "t", "answers": {}},
            }
        },
        {
            "metadata": {
                "event_type": METADATA_EVENT_TYPE,
                "event_payload": {"agui_thread_id": "t", "pending": [], "answers": {}},
            }
        },
        {
            "metadata": {
                "event_type": METADATA_EVENT_TYPE,
                "event_payload": {
                    "agui_thread_id": "t",
                    "pending": "i-1",
                    "answers": {},
                },
            }
        },
        {
            "metadata": {
                "event_type": METADATA_EVENT_TYPE,
                "event_payload": {"agui_thread_id": "t", "pending": [1], "answers": {}},
            }
        },
        {
            "metadata": {
                "event_type": METADATA_EVENT_TYPE,
                "event_payload": {
                    "agui_thread_id": "t",
                    "pending": [""],
                    "answers": {},
                },
            }
        },
        {
            "metadata": {
                "event_type": METADATA_EVENT_TYPE,
                "event_payload": {
                    "agui_thread_id": "t",
                    "pending": ["i-1"],
                    "answers": "x",
                },
            }
        },
    ]
    # A question an earlier release asked over the welt-io wire carries no
    # AG-UI thread to answer on.
    broken += [
        {"metadata": {"event_type": METADATA_EVENT_TYPE, "event_payload": payload}}
        for payload in (
            {"pending": ["i-1"], "answers": {}},
            {"agui_thread_id": "", "pending": ["i-1"], "answers": {}},
            {"agui_thread_id": 1, "pending": ["i-1"], "answers": {}},
        )
    ]

    for message in broken:
        assert parse_collection_state(message) is None, message


def test_a_mangled_answer_is_dropped_leaving_its_question_pending():
    mangled = [
        "not a dict",
        {"user": "U1"},
        {"value": "y", "source": "option"},
        {"value": "y", "source": "option", "user": 1},
        {"value": "y", "user": "U1"},
        {"value": "y", "source": "button", "user": "U1"},
    ]

    for answer in mangled:
        message = {
            "metadata": {
                "event_type": METADATA_EVENT_TYPE,
                "event_payload": {
                    "agui_thread_id": "t",
                    "pending": ["i-1"],
                    "answers": {"i-1": answer},
                },
            }
        }

        state = parse_collection_state(message)

        assert state == CollectionState(
            pending=("i-1",), answers={}, agui_thread_id="t"
        ), answer
        assert is_fully_answered(state) is False


def test_an_answer_under_a_non_string_id_is_dropped():
    message = {
        "metadata": {
            "event_type": METADATA_EVENT_TYPE,
            "event_payload": {
                "agui_thread_id": "t",
                "pending": ["i-1"],
                "answers": {1: {"value": "y", "source": "option", "user": "U1"}},
            },
        }
    }

    assert parse_collection_state(message) == CollectionState(
        pending=("i-1",), answers={}, agui_thread_id="t"
    )


def test_record_answer_overwrites_an_earlier_answer():
    state = CollectionState(
        pending=("i-1",),
        answers={"i-1": Answer(value="y", source="option", user="U1")},
        agui_thread_id="t",
    )

    updated = record_answer(
        state,
        interrupt_id="i-1",
        value="n",
        source="option",
        user_id="U2",
    )

    assert updated is not None
    assert updated.answers["i-1"] == Answer(value="n", source="option", user="U2")


def test_record_answer_rejects_an_unknown_interrupt():
    state = CollectionState(pending=("i-1",), answers={}, agui_thread_id="t")

    assert (
        record_answer(
            state,
            interrupt_id="i-9",
            value="y",
            source="option",
            user_id="U1",
        )
        is None
    )


# --- answering a stop, end to end ----------------------------------------------

# Reasons, each with the answers its widgets submit, in the order the
# reason contract renders them: approve, reject, the reason's own options,
# then the free-text field (whose answer is whatever was typed).
_ANSWERABLE_REASONS: list[tuple[object, list[tuple[str, object]]]] = [
    ("Continue?", [("option", True), ("option", False)]),
    (None, [("option", True), ("option", False)]),
    (
        {
            "message": "Pick",
            "options": [
                {"value": value}
                for value in (None, 42, "approve", {"decision": "hold"}, True, "日本")
            ],
        },
        [
            ("option", value)
            for value in (None, 42, "approve", {"decision": "hold"}, True, "日本")
        ],
    ),
    (
        {"message": "Which city?", "input": {"label": "City"}},
        # Typed text that reads like an option's value is still typed text.
        [("input", "Tokyo"), ("input", "true"), ("input", "n")],
    ),
    (
        {
            "message": "Deploy?",
            "approve": {},
            "reject": {"label": "No"},
            "options": [{"value": "later"}],
            "input": {"multiline": True},
        },
        [("option", True), ("option", False), ("option", "later"), ("input", "y")],
    ),
]


def _press(blocks: list, question: int, choice: int, typed: object) -> dict:
    """Build the block_actions action Slack sends for one widget."""
    widgets = [
        block
        for block in blocks
        if block.get("block_id", "").startswith(f"welt_interrupt_q_{question}_")
    ]
    buttons = [
        element
        for block in widgets
        if block["type"] == "actions"
        for element in block["elements"]
    ]
    if choice < len(buttons):
        button = buttons[choice]
        return {
            "type": "button",
            "action_id": button["action_id"],
            "value": button["value"],
        }
    (field,) = [block for block in widgets if block["type"] == "input"]
    return {
        "type": "plain_text_input",
        "action_id": field["element"]["action_id"],
        "value": typed,
    }


def test_every_answer_given_is_the_answer_the_agent_gets():
    ids = ("i-1", "i-2", "日本-3")
    for count in (1, 2):
        for picked in product(range(len(_ANSWERABLE_REASONS)), repeat=count):
            interrupts = [
                Interrupt(id=ids[n], name="q", reason=_ANSWERABLE_REASONS[k][0])
                for n, k in enumerate(picked)
            ]
            answer_sets = [_ANSWERABLE_REASONS[k][1] for k in picked]
            for choices in product(*(range(len(a)) for a in answer_sets)):
                for order in (range(count), reversed(range(count))):
                    blocks = build_interrupt_blocks(interrupts)
                    message = {
                        "blocks": blocks,
                        "metadata": build_collection_metadata(
                            initial_collection_state(interrupts, agui_thread_id="t")
                        ),
                    }
                    expected: dict[str, object] = {}
                    recorded = initial_collection_state(interrupts, agui_thread_id="t")
                    for step, question in enumerate(order):
                        source, value = answer_sets[question][choices[question]]
                        action = _press(
                            message["blocks"], question, choices[question], value
                        )
                        iid = interrupts[question].id
                        assert parse_action_answer(action) == (iid, value, source)

                        # The state rides in metadata, which is JSON in Slack.
                        metadata = json.loads(json.dumps(message["metadata"]))
                        state = parse_collection_state({"metadata": metadata})
                        assert state == recorded
                        assert state.pending == ids[:count]
                        before = deepcopy(state)
                        updated = record_answer(
                            state,
                            interrupt_id=iid,
                            value=value,
                            source=source,
                            user_id=f"U{step}",
                        )
                        assert state == before
                        assert updated is not None
                        expected[iid] = value

                        replaced = replace_answered_blocks(
                            message["blocks"],
                            action_id=action["action_id"],
                            presser_name="iwamot",
                            answer=value,
                        )
                        assert replaced is not None
                        # The question's widgets are gone, so it cannot be
                        # answered again; the other questions' remain.
                        assert _press_ids(replaced) == _press_ids(
                            message["blocks"]
                        ) - _question_press_ids(message["blocks"], question)
                        message = {
                            "blocks": replaced,
                            "metadata": build_collection_metadata(updated),
                        }
                        assert is_fully_answered(updated) == (step == count - 1)
                        recorded = updated
                    state = parse_collection_state(message)
                    assert state == recorded
                    assert state is not None
                    answers = build_agui_answers(state)
                    assert answers == expected
                    assert list(answers) == list(ids[:count])


def _press_ids(blocks: list) -> set[str]:
    return {
        element["action_id"]
        for block in blocks
        if block["type"] == "actions"
        for element in block["elements"]
    } | {block["element"]["action_id"] for block in blocks if block["type"] == "input"}


def _question_press_ids(blocks: list, question: int) -> set[str]:
    return _press_ids(
        [
            block
            for block in blocks
            if block.get("block_id", "").startswith(f"welt_interrupt_q_{question}_")
        ]
    )


# --- parse_button_value ---------------------------------------------------------


def test_malformed_button_values_are_rejected():
    malformed = [
        None,
        42,
        "not json",
        '"a string"',
        json.dumps({"v": "y"}),
        json.dumps({"iid": "", "v": "y"}),
        json.dumps({"iid": 1, "v": "y"}),
        json.dumps({"iid": "i-1"}),
    ]

    for value in malformed:
        assert parse_button_value(value) is None, value


def test_malformed_actions_are_rejected():
    malformed = [
        "not a dict",
        {"type": "plain_text_input", "action_id": "other_input", "value": "x"},
        {
            "type": "plain_text_input",
            "action_id": "welt_interrupt_input_",
            "value": "x",
        },
        {"type": "plain_text_input", "action_id": "welt_interrupt_input_i-1"},
        {
            "type": "plain_text_input",
            "action_id": "welt_interrupt_input_i-1",
            "value": "",
        },
        {"type": "plain_text_input", "action_id": 42, "value": "x"},
        {"type": "button", "action_id": "welt_interrupt_0_0", "value": "not json"},
    ]

    for action in malformed:
        assert parse_action_answer(action) is None, action


# --- replace_answered_blocks ----------------------------------------------------


def _button(action_id: str, label: str) -> dict:
    return {
        "type": "button",
        "text": {"type": "plain_text", "text": label},
        "action_id": action_id,
        "value": "{}",
    }


def test_pressed_row_becomes_a_receipt_with_the_presser():
    blocks = [
        {"type": "markdown", "text": "First?"},
        {
            "type": "actions",
            "elements": [_button("welt_interrupt_0_0", "Deploy <now>")],
        },
        {"type": "markdown", "text": "Second?"},
        {"type": "actions", "elements": [_button("welt_interrupt_1_0", "Go")]},
    ]

    updated = replace_answered_blocks(
        blocks,
        action_id="welt_interrupt_0_0",
        presser_name="Takashi Iwamoto",
        answer="approve",
    )

    assert updated is not None
    assert updated[0] == blocks[0]
    assert updated[1] == {
        "type": "context",
        "elements": [
            {
                "type": "plain_text",
                "text": "“Deploy <now>” — answered by Takashi Iwamoto",
            }
        ],
    }
    assert updated[2] == blocks[2]
    assert updated[3] == blocks[3]


def test_a_field_receipt_renders_an_answer_that_is_not_text():
    # A text field submits text, so this is the receipt saying what it would
    # show for anything else rather than a claim that a field could send it.
    # `ensure_ascii=False` keeps the rendering readable to the people in the
    # thread, unlike the wire payload, which travels escaped.
    blocks = [
        {
            "type": "input",
            "element": {
                "type": "plain_text_input",
                "action_id": "welt_interrupt_0_input",
            },
            "label": {"type": "plain_text", "text": "Answer"},
        }
    ]

    updated = replace_answered_blocks(
        blocks,
        action_id="welt_interrupt_0_input",
        presser_name="Takashi Iwamoto",
        answer={"picked": "日本語"},
    )

    assert updated == [
        {
            "type": "context",
            "elements": [
                {
                    "type": "plain_text",
                    "text": '“{"picked": "日本語"}” — answered by Takashi Iwamoto',
                }
            ],
        }
    ]


def test_replacement_without_the_pressed_button_returns_none():
    blocks = [
        {"type": "actions", "elements": [_button("welt_interrupt_0_0", "Go")]},
    ]

    assert (
        replace_answered_blocks(blocks, action_id="other", presser_name="x", answer="y")
        is None
    )
    assert (
        replace_answered_blocks(
            "not a list", action_id="a", presser_name="x", answer="y"
        )
        is None
    )


def test_answered_text_field_receipt_echoes_the_submitted_text():
    blocks = [
        {"type": "markdown", "text": "Which city?"},
        {
            "type": "input",
            "dispatch_action": True,
            "label": {"type": "plain_text", "text": "City"},
            "element": {
                "type": "plain_text_input",
                "action_id": "welt_interrupt_input_i-1",
            },
        },
    ]

    updated = replace_answered_blocks(
        blocks,
        action_id="welt_interrupt_input_i-1",
        presser_name="Takashi",
        answer="Tokyo & <Yokohama>",
    )

    assert updated is not None
    assert updated[1] == {
        "type": "context",
        "elements": [
            {
                "type": "plain_text",
                "text": "“Tokyo & <Yokohama>” — answered by Takashi",
            }
        ],
    }


def test_input_block_with_a_different_action_id_is_kept():
    blocks = [
        {
            "type": "input",
            "element": {"type": "plain_text_input", "action_id": "other"},
        },
    ]

    assert (
        replace_answered_blocks(
            blocks, action_id="welt_interrupt_input_i-1", presser_name="x", answer="y"
        )
        is None
    )


def test_replacement_skips_unreadable_blocks_and_elements():
    blocks = [
        "not a dict",
        {"type": "actions", "elements": "not a list"},
        {"type": "actions", "elements": ["not a dict"]},
        {
            "type": "actions",
            "elements": [
                {"type": "button", "action_id": "welt_interrupt_0_0"},
            ],
        },
    ]

    updated = replace_answered_blocks(
        blocks, action_id="welt_interrupt_0_0", presser_name="x", answer="y"
    )

    assert updated is not None
    assert updated[:3] == blocks[:3]
    # The pressed button had no readable label, so the receipt gets a stand-in.
    assert updated[3]["elements"][0]["text"] == "“Selected” — answered by x"


def test_context_notice_joins_the_last_receipt_line():
    blocks = [
        {"type": "markdown", "text": "Deploy?"},
        {
            "type": "context",
            "elements": [{"type": "plain_text", "text": "“Go” — answered by T"}],
        },
    ]

    updated = append_context_notice(blocks, ":warning: Could not resume.")

    assert updated == [
        blocks[0],
        {
            "type": "context",
            "elements": [
                {"type": "plain_text", "text": "“Go” — answered by T"},
                {"type": "plain_text", "text": ":warning: Could not resume."},
            ],
        },
    ]


def test_a_notice_on_an_answered_stop_fits_one_message():
    # Two blocks a question (body and buttons) can fill a message to the
    # limit, and answering leaves the count as it was. A question with a text
    # field takes three, and its answer gives one back.
    reasons = (
        "Continue?",
        {"message": "Pick", "options": [{"value": "a"}, {"value": "b"}]},
        {"message": "City?", "options": [{"value": "x"}], "input": {"label": "C"}},
    )
    notice = ":warning: Could not resume."
    for count in range(1, 26):
        for first, last in product(range(len(reasons)), repeat=2):
            kinds = [first] * (count - 1) + [last]
            interrupts = [
                Interrupt(id=f"i-{n}", name="q", reason=reasons[k])
                for n, k in enumerate(kinds)
            ]
            try:
                blocks = build_interrupt_blocks(interrupts)
            except ValueError:
                continue  # refused before it is shown: more than one message
            for question in range(count):
                action = _press(blocks, question, 0, "x")
                replaced = replace_answered_blocks(
                    blocks,
                    action_id=action["action_id"],
                    presser_name="iwamot",
                    answer=action["value"],
                )
                assert replaced is not None
                blocks = replaced
            before = deepcopy(blocks)

            noticed = append_context_notice(blocks, notice)

            case = (count, kinds)
            assert blocks == before, case
            # Everything shown stays, and the notice reads last, at the end
            # of the last question's receipt line.
            assert len(noticed) == len(blocks) <= 50, case
            assert noticed[:-1] == blocks[:-1], case
            assert noticed[-1] == {
                **blocks[-1],
                "elements": [
                    *blocks[-1]["elements"],
                    {"type": "plain_text", "text": notice},
                ],
            }, case
            assert noticed[-1]["type"] == "context", case
            assert len(noticed[-1]["elements"]) <= 10, case


def test_mixed_question_widgets_share_a_group_and_retire_together():
    reason = {
        "message": "Which city?",
        "options": [{"value": "tokyo", "label": "Tokyo"}],
        "input": {"label": "City"},
    }
    blocks = build_interrupt_blocks([Interrupt(id="i-1", name="q", reason=reason)])

    assert [block["type"] for block in blocks] == ["markdown", "actions", "input"]
    assert blocks[1]["block_id"] == "welt_interrupt_q_0_options"
    assert blocks[2]["block_id"] == "welt_interrupt_q_0_input"

    # Answered via button: the text field retires with the button row.
    by_button = replace_answered_blocks(
        blocks,
        action_id="welt_interrupt_0_0",
        presser_name="Takashi",
        answer="tokyo",
    )
    assert by_button is not None
    assert [block["type"] for block in by_button] == ["markdown", "context"]
    assert by_button[1]["elements"][0]["text"] == "“Tokyo” — answered by Takashi"

    # Answered via the field: the button row retires with it.
    by_text = replace_answered_blocks(
        blocks,
        action_id="welt_interrupt_input_i-1",
        presser_name="Takashi",
        answer="Osaka",
    )
    assert by_text is not None
    assert [block["type"] for block in by_text] == ["markdown", "context"]
    assert by_text[1]["elements"][0]["text"] == "“Osaka” — answered by Takashi"


def test_answering_one_question_keeps_the_other_questions_widgets():
    interrupts = [
        Interrupt(id="i-1", name="a", reason="First?"),
        Interrupt(id="i-2", name="b", reason="Second?"),
    ]
    blocks = build_interrupt_blocks(interrupts)
    assert [block["type"] for block in blocks] == ["markdown", "actions"] * 2

    updated = replace_answered_blocks(
        blocks,
        action_id="welt_interrupt_0_0",
        presser_name="Takashi",
        answer="y",
    )

    assert updated is not None
    assert [block["type"] for block in updated] == [
        "markdown",
        "context",
        "markdown",
        "actions",
    ]
    assert updated[2:] == blocks[2:]


def test_a_widget_id_without_a_suffix_retires_only_the_pressed_block():
    # A bare group id carries no widget suffix, so it groups with nothing;
    # the pressed block retires alone.
    blocks = [
        {
            "type": "actions",
            "block_id": "welt_interrupt_q_0",
            "elements": [_button("welt_interrupt_0_0", "Go")],
        },
        {
            "type": "actions",
            "block_id": "welt_interrupt_q_1",
            "elements": [_button("welt_interrupt_1_0", "Later")],
        },
    ]

    updated = replace_answered_blocks(
        blocks,
        action_id="welt_interrupt_0_0",
        presser_name="Takashi",
        answer="y",
    )

    assert updated is not None
    assert [block["type"] for block in updated] == ["context", "actions"]
    assert updated[1] == blocks[1]


# --- build_fallback_text ---------------------------------------------------------


def test_fallback_text_says_what_the_message_holds():
    blocks = [
        {"type": "markdown", "text": "Send the invoice?"},
        {
            "type": "actions",
            "elements": [
                {"type": "button", "text": {"type": "plain_text", "text": "Approve"}}
            ],
        },
    ]

    assert build_fallback_text(blocks, default="A decision is needed.") == (
        "Send the invoice?\n\n[buttons: Approve]"
    )


def test_fallback_text_follows_the_message_as_it_is_answered():
    blocks = [
        {"type": "markdown", "text": "Send the invoice?"},
        {
            "type": "context",
            "elements": [
                {
                    "type": "plain_text",
                    "text": "\u201cApprove\u201d — answered by Takashi",
                }
            ],
        },
    ]

    assert build_fallback_text(blocks, default="A decision is needed.") == (
        "Send the invoice?\n\n[context: \u201cApprove\u201d — answered by Takashi]"
    )


def test_fallback_text_stands_in_when_the_blocks_read_as_nothing():
    assert build_fallback_text([], default="A decision is needed.") == (
        "A decision is needed."
    )


def test_fallback_text_is_clipped_to_what_slack_takes():
    text = build_fallback_text(
        [{"type": "markdown", "text": "x" * 40_001}], default="A decision is needed."
    )

    assert len(text) == 40_000
    assert text.endswith("…")


# --- questions asked as a form -----------------------------------------------

_FORM = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "title": "Name"},
        "size": {"type": "number", "title": "Size"},
        "ok": {"type": "boolean", "title": "OK"},
    },
    "required": ["name", "size"],
}


def _form_question(interrupt_id: str, schema: dict = _FORM) -> Interrupt:
    return Interrupt(
        id=interrupt_id, name="q", reason={"message": "Fill in"}, form_schema=schema
    )


def _form_buttons(blocks: list, question: int) -> dict[str, dict]:
    """The Send and Cancel buttons of a question's form, by label."""
    [actions] = [
        block
        for block in blocks
        if block.get("block_id") == f"welt_interrupt_f_{question}.actions"
    ]
    return {element["text"]["text"]: element for element in actions["elements"]}


def _form_state(question: int, typed: dict) -> dict:
    """The `state` of a press, holding what was entered in a form."""
    elements = {
        "name": lambda value: {"type": "plain_text_input", "value": value},
        "size": lambda value: {"type": "plain_text_input", "value": value},
        "ok": lambda value: {
            "type": "radio_buttons",
            "selected_option": {"value": value},
        },
    }
    order = list(_FORM["properties"])
    return {
        "values": {
            f"welt_interrupt_f_{question}.{order.index(name)}": {
                "welt_form_field": elements[name](value)
            }
            for name, value in typed.items()
        }
    }


# What can be entered in the form, and what the agent then gets: the
# fields that were filled, typed as the schema asks.
_FORM_ANSWERS: list[tuple[str, dict | None, object]] = [
    (
        "form",
        {"name": "日本", "size": "3", "ok": "true"},
        {"name": "日本", "size": 3, "ok": True},
    ),
    ("form", {"name": "a/b", "size": "1.5"}, {"name": "a/b", "size": 1.5}),
    ("cancel", None, CANCELLED),
]


def test_every_form_answer_given_is_the_answer_the_agent_gets():
    questions = [_form_question("i-1"), Interrupt(id="i-2", name="q", reason="Go?")]
    for (source, typed, sent), button, order in product(
        _FORM_ANSWERS, (0, 1), ((0, 1), (1, 0))
    ):
        message = {
            "blocks": build_interrupt_blocks(questions),
            "metadata": build_collection_metadata(
                initial_collection_state(questions, agui_thread_id="t")
            ),
        }
        for question in order:
            metadata = json.loads(json.dumps(message["metadata"]))
            state = parse_collection_state({"metadata": metadata})
            assert state is not None
            if question == 1:
                action = _press(message["blocks"], 1, button, None)
                parsed = parse_action_answer(action)
                assert parsed is not None
                _, value, widget = parsed
                updated = record_answer(
                    state, interrupt_id="i-2", value=value, source=widget, user_id="U"
                )
                assert updated is not None
                blocks = replace_answered_blocks(
                    message["blocks"],
                    action_id=action["action_id"],
                    presser_name="iwamot",
                    answer=value,
                )
            else:
                label = "Send" if source == "form" else "Cancel"
                action = _form_buttons(message["blocks"], 0)[label]
                assert parse_action_answer(action) == ("i-1", None, source)
                value = None
                if source == "form":
                    value = read_form_answer(
                        state,
                        interrupt_id="i-1",
                        press_state=_form_state(0, typed or {}),
                        time_zone=None,
                    )
                    assert value == sent
                updated = record_answer(
                    state, interrupt_id="i-1", value=value, source=source, user_id="U"
                )
                assert updated is not None
                blocks = replace_answered_form(
                    message["blocks"],
                    state,
                    interrupt_id="i-1",
                    presser_name="iwamot",
                    answer=value,
                )
                # The form's fields and buttons are gone, so it is not
                # answered twice; the other question's buttons remain.
                assert not any(
                    str(block.get("block_id", "")).startswith("welt_interrupt_f_0.")
                    and block["type"] != "context"
                    for block in blocks
                )
            assert blocks is not None
            message = {
                "blocks": blocks,
                "metadata": build_collection_metadata(updated),
            }
        state = parse_collection_state(json.loads(json.dumps(message)))
        assert state is not None
        assert is_fully_answered(state)
        assert build_agui_answers(state) == {
            "i-1": sent,
            "i-2": [True, False][button],
        }


def test_a_form_asks_each_field_under_send_and_cancel():
    blocks = build_interrupt_blocks([_form_question("i-1")])

    assert blocks[0] == {"type": "markdown", "text": "Fill in"}
    assert [block["type"] for block in blocks[1:]] == [
        "input",
        "input",
        "input",
        "actions",
    ]
    assert {block["element"]["action_id"] for block in blocks[1:4]} == {
        "welt_form_field"
    }
    buttons = _form_buttons(blocks, 0)
    assert list(buttons) == ["Send", "Cancel"]
    assert buttons["Send"]["style"] == "primary"
    assert "style" not in buttons["Cancel"]


def test_a_form_slack_cannot_show_is_refused():
    with pytest.raises(ValueError):
        build_interrupt_blocks([_form_question("i-1", {"type": "object"})])


def test_a_form_missing_a_required_field_is_not_sent():
    questions = [_form_question("i-1")]
    state = initial_collection_state(questions, agui_thread_id="t")
    blocks = build_interrupt_blocks(questions)

    problems = read_form_answer(
        state,
        interrupt_id="i-1",
        press_state=_form_state(0, {"size": "x"}),
        time_zone=None,
    )

    assert isinstance(problems, list)
    assert len(problems) == 2
    shown = show_form_answer_problems(
        blocks, state, interrupt_id="i-1", problems=problems
    )
    # The problems go under the buttons, and the form stays to be fixed.
    assert shown[:-1] == blocks
    assert shown[-1]["type"] == "context"
    assert all(problem in shown[-1]["elements"][0]["text"] for problem in problems)


def test_a_question_not_asked_as_a_form_has_no_form_to_read():
    questions = [_form_question("i-1"), Interrupt(id="i-2", name="q", reason="Go?")]
    state = initial_collection_state(questions, agui_thread_id="t")
    blocks = build_interrupt_blocks(questions)

    for interrupt_id in ("i-2", "i-3"):
        assert (
            read_form_answer(
                state, interrupt_id=interrupt_id, press_state={}, time_zone=None
            )
            is None
        )
        assert not form_needs_time_zone(state, interrupt_id)
        assert (
            show_form_answer_problems(
                blocks, state, interrupt_id=interrupt_id, problems=["x"]
            )
            == blocks
        )
        assert (
            replace_answered_form(
                blocks, state, interrupt_id=interrupt_id, presser_name="a", answer={}
            )
            == blocks
        )


def test_a_form_with_a_date_time_needs_the_pressers_time_zone():
    timed = {
        "type": "object",
        "properties": {"at": {"type": "string", "format": "date-time"}},
    }
    questions = [_form_question("i-1"), _form_question("i-2", timed)]
    state = initial_collection_state(questions, agui_thread_id="t")

    assert not form_needs_time_zone(state, "i-1")
    assert form_needs_time_zone(state, "i-2")


@pytest.mark.parametrize(
    "answer, receipt",
    [
        (
            {"name": "Ann", "size": 2},
            "*Name*: Ann\n*Size*: 2\n— answered by A &lt;b&gt;",
        ),
        ({}, "Sent with no fields filled — answered by A &lt;b&gt;"),
        (None, "Cancelled by A &lt;b&gt;"),
    ],
)
def test_a_form_becomes_a_receipt_saying_who_answered(answer: object, receipt: str):
    questions = [_form_question("i-1")]
    state = initial_collection_state(questions, agui_thread_id="t")

    blocks = replace_answered_form(
        build_interrupt_blocks(questions),
        state,
        interrupt_id="i-1",
        presser_name="A <b>",
        answer=answer,
    )

    assert blocks[1:] == [
        {
            "type": "context",
            "block_id": "welt_interrupt_f_0.receipt",
            "elements": [{"type": "mrkdwn", "text": receipt}],
        }
    ]


@pytest.mark.parametrize(
    "value",
    [None, 1, "not json", "[]", '{"iid": ""}', '{"iid": 1}', '{"v": true}'],
)
def test_a_form_button_without_its_question_is_not_an_answer(value: object):
    for label in ("send", "cancel"):
        action = {
            "type": "button",
            "action_id": f"welt_interrupt_form_{label}_0",
            "value": value,
        }
        assert parse_action_answer(action) is None
