"""Pure logic for rendering agent interrupts and collecting the answers.

An interrupted agent run surfaces as `Interrupt` render events at the end of
the reply stream. Welt turns them into one button-carrying message in the
thread: per interrupt a body derived from its reason plus one button per
option, with the collection state (which interrupts are pending, which are
answered) kept in the message's own metadata so Welt stays stateless. A
button press records an answer into that state; once every pending interrupt
is answered, the recorded answers resume the run on the AG-UI thread the
questions were asked on.

The reason contract: a reason shaped like `{"message": str, ...}` renders as
its message with the widgets its remaining keys ask for. `approve` and
`reject` (`{"label"?, "style"?}`) are the two buttons Welt words and values
itself; `options` (`[{"value", "label"?, "style"?}, ...]`) are buttons the
reason words and values itself; `input` (`{"label"?, "multiline"?}`) is a
free-text field (submitted with Enter, via dispatch_action). Any of them
combine, whichever answer comes first settling the question, and buttons
render approve, reject, then the reason's own. A string reason renders as
that text; anything else is shown as pretty-printed JSON in a code block.
Matching is all-or-nothing — one malformed field drops the whole reason to
the fallback, never a partial repair.

A reason that declares no widget at all — a string, a bare `{"message":
...}`, any other JSON — gets the default Approve / Reject buttons, since a
question with no way to answer it would never be answered. The defaults
are buttons and nothing else: a free-text field renders only where a
structured reason asks for one, so no answer can arrive that the question
never offered.

An option's value is any JSON value, and the answer it submits arrives
back the way it was declared. Slack carries a button's value as a string,
but that string is Welt's JSON envelope, so the declared value crosses
unchanged rather than flattened to text.

An answer also carries the widget that produced it — `option` or `input`
— since the two are told apart here, at the listener that received the
press, and nowhere downstream: a typed answer that reads like an option's
value is otherwise indistinguishable from the press of that option.

An AG-UI question whose `responseSchema` no press or text can answer is
asked as a form (cobito's), one input per field under Send and Cancel. Its
schema rides in the metadata, since the form is read with it when Send is
pressed; until then, anyone can review and change any field. A schema that is
not an object is asked as a form of one field. Send answers with the fields,
or with that one field's value (`form`), and Cancel closes the question
unanswered (`cancel`), which the agent hears as a cancelled resume.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import tzinfo
from typing import Literal, TypeGuard

from cobito import (
    METADATA_MAX_BYTES,
    FormButton,
    build_form_blocks,
    describe_answer,
    metadata_bytes,
    read_form,
    replace_form_blocks,
    show_form_problems,
)
from slack_as_markdown import blocks_as_markdown

from app.bolt_logic import FORM_FIELD_ACTION_ID, INTERRUPT_ACTION_PREFIX
from app.converse_logic import ThreadSpan, read_span
from app.form_logic import QuestionForm, build_form_payload, read_question_form
from app.json_logic import entries_in, fields_in, read_json, text_in
from app.stream_logic import CANCELLED, AguiMessage, Interrupt, is_message

# The metadata event type marking a message as Welt's interrupt collector.
METADATA_EVENT_TYPE = "welt_interrupt"

# Slack rendering limits. A question body renders as a markdown block, and
# the 12,000-character markdown cap is cumulative across one message, so a
# stop's questions split it evenly. Labels have per-element caps. Bodies and
# labels are clipped to fit; a structured reason with too many options falls
# back instead (a partial button row could not be answered completely, so it
# must not render). A stop whose questions need more blocks than one message
# holds is refused outright: every question needs its body and a widget, so
# no rendering of the stop could be answered completely.
_MARKDOWN_TEXT_MAX = 12000
_MAX_BLOCKS = 50

# Slack refuses a message with a markdown block once its blocks pass about
# 13,000 bytes of JSON with every character escaped to ASCII (measured on
# 2026-12-29, not documented).
_LISTED_BLOCKS_MAX = 12_500
# Slack's cap on a message's `text`. The bodies above share a smaller
# budget, so only a stop carrying many questions comes near it.
_FALLBACK_TEXT_MAX = 40000
_TEXT_OBJECT_MAX = 3000
_BUTTON_LABEL_MAX = 75
MAX_OPTIONS = 25

# A button value must fit Slack's 2000-character cap together with the JSON
# envelope that carries the interrupt id alongside the option value. The
# budget is spent by the option value's JSON, not by its characters: what
# Slack carries is the serialized form.
_OPTION_VALUE_MAX = 1800

# Fixed texts of Welt's own messages — deliberately not configurable, so
# the frame around the conversation reads the same on every deployment.

# Only some agents need what did not fit, and Welt cannot tell which.
PAUSED_RUN_TOO_LARGE_TEXT = (
    ":warning: This is too large for Welt to keep with the question, so some "
    "agents may not be able to carry on after the answer."
)
FORM_TOO_LARGE_TEXT = (
    ":warning: The agent asked with a form too large for Slack to keep with "
    "the question, so it cannot be answered here."
)
# For whoever answered, with the question left open and what they typed in it.
ANSWER_TOO_LONG_TEXT = (
    ":warning: There is no room to keep this answer while other questions are "
    "open. Answer the others first, or shorten it."
)
# What stands in for a button message whose blocks read as nothing at all.
# Every message Welt builds says more than this; it is here so that `text`
# is never empty.
INTERRUPT_PROMPT_TEXT = "The agent needs your decision to continue."

_ALLOWED_REASON_KEYS = frozenset({"message", "approve", "reject", "options", "input"})
_ALLOWED_OPTION_KEYS = frozenset({"value", "label", "style"})
_ALLOWED_DECISION_KEYS = frozenset({"label", "style"})
_ALLOWED_INPUT_KEYS = frozenset({"label", "multiline"})
_BUTTON_STYLES = frozenset({"primary", "danger"})

# Slack caps an input block's label at 2000 characters.
_INPUT_LABEL_MAX = 2000

# The action_id of a free-text field: the listener-matched prefix, the kind
# marker, and the interrupt id (a text answer cannot carry the id in its
# value the way a button does — the value is whatever the human typed).
_INPUT_ACTION_ID_PREFIX = INTERRUPT_ACTION_PREFIX + "input_"

# The action_ids of a form's two buttons, the question's index after them.
# Their value carries the interrupt id; the answer is in the press's state.
_FORM_SEND_ACTION_ID_PREFIX = INTERRUPT_ACTION_PREFIX + "form_send_"
_FORM_CANCEL_ACTION_ID_PREFIX = INTERRUPT_ACTION_PREFIX + "form_cancel_"


@dataclass(frozen=True)
class InterruptOption:
    """One button: the response value it submits, its label, its style."""

    value: object
    label: str
    style: str | None = None


@dataclass(frozen=True)
class InterruptInput:
    """A free-text field: its label and whether it is multiline."""

    label: str = "Answer"
    multiline: bool = False


@dataclass(frozen=True)
class InterruptPrompt:
    """The rendering of one interrupt: markdown body plus buttons or a field."""

    text: str
    options: tuple[InterruptOption, ...] = ()
    input: InterruptInput | None = None


# The default buttons: Approve / Reject for a question that declared no
# widget of its own. Their values are booleans because the code reading
# them is code the agent's author did not write and cannot configure — a
# question reaches these buttons precisely because nothing declared what
# to send back. Booleans are what such code expects: Strands' steering
# annotates the response `bool` and tests it for truthiness (where every
# non-empty string, `"n"` included, reads as approval), and the default
# evaluator of its HumanInTheLoop intervention accepts True by identity.
# Deliberately no free-text field: an unrequested field would accept
# answers the asking side never offered — a question that wants free text
# asks for it with the structured reason's `input`.
DEFAULT_OPTIONS = (
    InterruptOption(value=True, label="Approve", style="primary"),
    InterruptOption(value=False, label="Reject", style="danger"),
)

# The same two buttons under the names a reason declares them by. A
# reason asking for one takes this rendering unless it says otherwise,
# which is what lets an agent ask for approval without deciding how
# approval is worded.
_DECISION_DEFAULTS = {
    "approve": DEFAULT_OPTIONS[0],
    "reject": DEFAULT_OPTIONS[1],
}


def derive_interrupt_prompt(
    reason: object, *, text_limit: int = _MARKDOWN_TEXT_MAX
) -> InterruptPrompt:
    """
    Derive an interrupt's body text and buttons from its reason.

    Only the shape of the reason decides the rendering (Welt cannot know
    what produced it): the structured shape renders as its message, a
    non-empty string as that text, and everything else as pretty-printed
    JSON in a code block.

    The widgets follow from what the reason declared, and a reason that
    declared none gets the default buttons — the one rule covering a
    string, a bare `{"message": ...}`, and any other JSON alike. A reason
    asking only for a free-text field has declared one, and keeps it
    alone. Asking for `approve` or `reject` is asking for a default
    button by name, so a reason that named one keeps only what it named.

    Args:
        reason (object): The interrupt's reason, any JSON value.
        text_limit (int): The body's character budget — this question's
            share of the message's cumulative markdown cap.

    Returns:
        InterruptPrompt: The markdown body (clipped to the budget) and the
            widgets to render.
    """
    prompt = _parse_structured_reason(reason, text_limit)
    if prompt is None:
        if isinstance(reason, str) and reason:
            prompt = InterruptPrompt(text=_clip(reason, text_limit))
        else:
            prompt = InterruptPrompt(text=_fenced_json(reason, text_limit))
    if not prompt.options and prompt.input is None:
        return replace(prompt, options=DEFAULT_OPTIONS)
    return prompt


def _parse_structured_reason(reason: object, text_limit: int) -> InterruptPrompt | None:
    """
    Parse a reason against the structured shape, all-or-nothing.

    A structured reason carries `message` plus any of `approve` and
    `reject` (the two buttons Welt words and values itself), `options`
    (buttons the reason words and values itself), and `input` (a free-text
    field) — or none of them, which is a message the caller wants rendered
    as itself and leaves the answering to the default buttons. Whichever
    answer comes first settles the question.

    A key's presence is what asks for its widget; its value says how that
    widget looks. Buttons render in the order the keys are named here,
    `approve` and `reject` ahead of the reason's own.

    Args:
        reason (object): The interrupt's reason, any JSON value.
        text_limit (int): The body's character budget.

    Returns:
        InterruptPrompt | None: The prompt, or None when anything about the
            shape is off — unknown keys, a missing or empty message, a
            missing value, an option value too long for a Slack button, an
            unknown style, an option answering with the value `approve` or
            `reject` already answers with, or more buttons than one actions
            block can hold.
    """
    if not isinstance(reason, dict):
        return None
    keys = set(reason)
    if "message" not in keys:
        return None
    if not keys <= _ALLOWED_REASON_KEYS:
        return None
    message = reason.get("message")
    if not isinstance(message, str) or not message:
        return None
    input_field = None
    if "input" in keys:
        input_field = _parse_input_field(reason.get("input"))
        if input_field is None:
            return None
    decisions: list[InterruptOption] = []
    for key, default in _DECISION_DEFAULTS.items():
        if key not in keys:
            continue
        decision = _parse_decision(reason.get(key), default)
        if decision is None:
            return None
        decisions.append(decision)
    options: tuple[InterruptOption, ...] = ()
    if "options" in keys:
        parsed_options = _parse_options(reason.get("options"))
        if parsed_options is None:
            return None
        options = parsed_options
    buttons = tuple(decisions) + options
    if len(buttons) > MAX_OPTIONS:
        return None
    # Two buttons answering with one value leave the answer ambiguous, and
    # the reason that wrote both cannot have meant either.
    taken = {decision.value for decision in decisions}
    if any(
        isinstance(option.value, bool) and option.value in taken for option in options
    ):
        return None
    return InterruptPrompt(
        text=_clip(message, text_limit),
        options=buttons,
        input=input_field,
    )


def _parse_decision(spec: object, default: InterruptOption) -> InterruptOption | None:
    """
    Parse a structured reason's `approve` or `reject` field.

    The value it answers with is Welt's, not the reason's: these are the
    buttons an agent asks for when the decision is approval, so the answer
    is the same `true` / `false` the default buttons send and no agent
    has to invent a vocabulary for it. What the reason may say is how the
    button looks, and saying nothing takes Welt's wording.

    Args:
        spec (object): The `approve` or `reject` value of a structured
            reason.
        default (InterruptOption): Welt's rendering of that button.

    Returns:
        InterruptOption | None: The button, or None when the shape is off —
            not a dict, unknown keys, an empty or non-string label, or an
            unknown style.
    """
    if not isinstance(spec, dict) or not set(spec) <= _ALLOWED_DECISION_KEYS:
        return None
    label = spec.get("label", default.label)
    if not isinstance(label, str) or not label:
        return None
    style = default.style
    if "style" in spec:
        given = spec.get("style")
        if not isinstance(given, str) or given not in _BUTTON_STYLES:
            return None
        style = given
    return InterruptOption(value=default.value, label=label, style=style)


def fits_button(value: object) -> bool:
    """
    Tell whether a button can carry a value as its answer.

    Args:
        value (object): The value, any JSON value.

    Returns:
        bool: True when its JSON fits a button beside the interrupt's id.
    """
    return len(_as_json(value)) <= _OPTION_VALUE_MAX


def _as_json(value: object) -> str:
    """Write a value the way a button carries it."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _parse_options(options: object) -> tuple[InterruptOption, ...] | None:
    """
    Parse a structured reason's `options` field, all-or-nothing.

    Args:
        options (object): The `options` value of a structured reason.

    Returns:
        tuple[InterruptOption, ...] | None: The options, or None when the
            shape is off.
    """
    if not isinstance(options, list) or not 0 < len(options) <= MAX_OPTIONS:
        return None
    parsed: list[InterruptOption] = []
    for option in options:
        if not isinstance(option, dict) or not set(option) <= _ALLOWED_OPTION_KEYS:
            return None
        # Read by presence: an explicit null is a value the option declared,
        # an absent key is an option with nothing to submit.
        if "value" not in option:
            return None
        value = option["value"]
        if not fits_button(value):
            return None
        # An option without a label is labelled by its value: as itself
        # when it is text, as the JSON it is otherwise.
        label = option.get(
            "label", value if isinstance(value, str) else _as_json(value)
        )
        if not isinstance(label, str) or not label:
            return None
        # Read by presence, not by None: an explicit null is a malformed
        # style rather than an omitted one, as it is for label and multiline.
        style: str | None = None
        if "style" in option:
            given = option.get("style")
            if not isinstance(given, str) or given not in _BUTTON_STYLES:
                return None
            style = given
        parsed.append(InterruptOption(value=value, label=label, style=style))
    return tuple(parsed)


def _parse_input_field(input_spec: object) -> InterruptInput | None:
    """
    Parse a structured reason's `input` field, all-or-nothing.

    Args:
        input_spec (object): The `input` value of a structured reason.

    Returns:
        InterruptInput | None: The field, or None when the shape is off —
            not a dict, unknown keys, an empty or non-string label, or a
            non-boolean multiline flag.
    """
    if not isinstance(input_spec, dict) or not set(input_spec) <= _ALLOWED_INPUT_KEYS:
        return None
    label = input_spec.get("label", "Answer")
    if not isinstance(label, str) or not label:
        return None
    multiline = input_spec.get("multiline", False)
    if not isinstance(multiline, bool):
        return None
    return InterruptInput(label=label, multiline=multiline)


def _clip(text: str, limit: int) -> str:
    """
    Clip text to a length limit, marking the cut with an ellipsis.

    Args:
        text (str): The text to clip.
        limit (int): The maximum length in characters.

    Returns:
        str: The text, unchanged if it fits.
    """
    if len(text) <= limit:
        return text
    return (text[: max(limit - 1, 0)] + "…")[: max(limit, 0)]


def _fenced_json(reason: object, text_limit: int) -> str:
    """
    Render a reason as pretty-printed JSON in a markdown code block.

    Args:
        reason (object): The interrupt's reason; guaranteed JSON-native,
            since it was decoded from the agent's JSON events.
        text_limit (int): The body's character budget, fence included.

    Returns:
        str: The fenced code block, its content clipped so the whole body
            (fence included) fits the budget.
    """
    dumped = json.dumps(reason, ensure_ascii=False, indent=2)
    budget = text_limit - len("```\n\n```")
    return f"```\n{_clip(dumped, budget)}\n```"


def build_interrupt_blocks(interrupts: Sequence[Interrupt]) -> list[dict] | ValueError:
    """
    Build the blocks of the button message for a stop's interrupts.

    Per interrupt, a markdown block carrying the body derived from its
    reason — the questions split the message's cumulative markdown budget
    evenly — followed by a numbered list of its choices when their buttons
    would read alike and the message has room for it, and by its answering
    widget: an actions block with its buttons, or an input block with its
    free-text field (dispatch_action, so Enter submits a block_actions
    payload just like a button press). A
    press alone must identify which question was answered with what — a button
    carries the interrupt id and the option value in its `value`, a text
    field carries the interrupt id in its action_id (its value is whatever
    the human typed). Every action_id starts with the listener-matched
    prefix.

    Args:
        interrupts (Sequence[Interrupt]): The interrupts of one stop.

    Returns:
        list[dict] | ValueError: The Block Kit blocks for chat.postMessage; or,
            returned rather than raised, that the stop's questions need more
            blocks than one message holds.
    """
    blocks = _build_question_blocks(interrupts, lists_alike=True)
    if len(blocks) > _MAX_BLOCKS or len(json.dumps(blocks)) > _LISTED_BLOCKS_MAX:
        # Choices that read alike are better than no question.
        blocks = _build_question_blocks(interrupts, lists_alike=False)
    if len(blocks) > _MAX_BLOCKS:
        return ValueError(
            f"{len(interrupts)} interrupts need {len(blocks)} blocks, "
            f"more than the {_MAX_BLOCKS} one Slack message holds"
        )
    return blocks


def _build_question_blocks(
    interrupts: Sequence[Interrupt], *, lists_alike: bool
) -> list[dict]:
    """Build the questions' blocks, with or without lists of alike choices."""
    blocks: list[dict] = []
    for index, interrupt in enumerate(interrupts):
        prompt = derive_interrupt_prompt(
            interrupt.reason, text_limit=_MARKDOWN_TEXT_MAX // len(interrupts)
        )
        blocks.append({"type": "markdown", "text": prompt.text})
        if lists_alike and _are_labels_alike(prompt.options):
            prompt = replace(prompt, options=_number_options(prompt.options))
            blocks.extend(_list_options(prompt.options))
        if interrupt.form is not None:
            blocks.extend(_form_blocks(interrupt.id, interrupt.form, index))
            continue
        # One question can render several widget blocks (buttons plus a
        # free-text alternative). Slack rejects duplicate block_ids within
        # a message, so each widget gets its own id; the shared group stem
        # lets the first answer retire them together.
        group_id = f"{INTERRUPT_ACTION_PREFIX}q_{index}"
        if prompt.options:
            elements: list[dict] = []
            for option_index, option in enumerate(prompt.options):
                element: dict = {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": _clip(option.label, _BUTTON_LABEL_MAX),
                    },
                    "action_id": f"{INTERRUPT_ACTION_PREFIX}{index}_{option_index}",
                    "value": _as_json({"iid": interrupt.id, "v": option.value}),
                }
                if option.style is not None:
                    element["style"] = option.style
                elements.append(element)
            blocks.append(
                {
                    "type": "actions",
                    "block_id": f"{group_id}_options",
                    "elements": elements,
                }
            )
        if prompt.input is not None:
            blocks.append(
                {
                    "type": "input",
                    "block_id": f"{group_id}_input",
                    "dispatch_action": True,
                    "label": {
                        "type": "plain_text",
                        "text": _clip(prompt.input.label, _INPUT_LABEL_MAX),
                    },
                    "element": {
                        "type": "plain_text_input",
                        "action_id": f"{_INPUT_ACTION_ID_PREFIX}{interrupt.id}",
                        "multiline": prompt.input.multiline,
                        "dispatch_action_config": {
                            "trigger_actions_on": ["on_enter_pressed"]
                        },
                    },
                }
            )
    return blocks


def _are_labels_alike(options: Sequence[InterruptOption]) -> bool:
    """Tell whether cutting labels to fit their buttons makes any two the same."""
    labels = {option.label for option in options}
    return len({_clip(label, _BUTTON_LABEL_MAX) for label in labels}) < len(labels)


def _number_options(
    options: Sequence[InterruptOption],
) -> tuple[InterruptOption, ...]:
    """Put each option's number in front of its label, where no cut reaches it."""
    return tuple(
        replace(option, label=f"{number}. {option.label}")
        for number, option in enumerate(options, start=1)
    )


def _list_options(options: Sequence[InterruptOption]) -> list[dict]:
    """
    List options in full above their buttons, in as few blocks as hold them.

    The text is plain, so that a label reads the way its button shows it.

    Args:
        options (Sequence[InterruptOption]): The options.

    Returns:
        list[dict]: The section blocks, one option a line. A label is cut only
            when it does not fit a block of its own.
    """
    texts: list[str] = []
    for option in options:
        line = _clip(option.label, _TEXT_OBJECT_MAX)
        if texts and len(texts[-1]) + len("\n") + len(line) <= _TEXT_OBJECT_MAX:
            texts[-1] += f"\n{line}"
        else:
            texts.append(line)
    return [
        {"type": "section", "text": {"type": "plain_text", "text": text}}
        for text in texts
    ]


def _form_blocks(interrupt_id: str, asked: QuestionForm, index: int) -> list[dict]:
    """Build the fields of a question asked as a form, under Send and Cancel."""
    value = json.dumps({"iid": interrupt_id}, ensure_ascii=False)
    return build_form_blocks(
        asked.form,
        form_id=_form_id(index),
        field_action_id=FORM_FIELD_ACTION_ID,
        buttons=[
            FormButton(
                action_id=f"{_FORM_SEND_ACTION_ID_PREFIX}{index}",
                label="Send",
                value=value,
                style="primary",
            ),
            FormButton(
                action_id=f"{_FORM_CANCEL_ACTION_ID_PREFIX}{index}",
                label="Cancel",
                value=value,
            ),
        ],
    )


def _form_id(index: int) -> str:
    """Name the form of the question at this index in its stop."""
    return f"{INTERRUPT_ACTION_PREFIX}f_{index}"


# The widgets an answer can come from, named after the reason keys that
# declare them, then a form's two buttons. The default buttons are the
# options Welt supplies for a reason that declared none, so their answers
# are `option` answers too.
AnswerSource = Literal["option", "input", "form", "cancel"]
_ANSWER_SOURCES: frozenset[AnswerSource] = frozenset(
    ("option", "input", "form", "cancel")
)


@dataclass(frozen=True)
class PressedWidget:
    """What one of Welt's widgets says when it is pressed."""

    interrupt_id: str
    # The option's declared value, or the typed text; None for a form's
    # buttons, whose answer is in the press's state (`take_answer`).
    choice: object
    source: AnswerSource


def read_pressed_widget(action: object) -> PressedWidget | None:
    """
    Decode one pressed action into its interrupt id and answer.

    Every answering widget arrives as block_actions: a button press carries
    Welt's envelope in the action's `value`, a submitted text field carries
    the interrupt id in its action_id and the typed text as its `value`. A
    form's Send and Cancel carry the interrupt id alone.

    Args:
        action (object): The pressed action from the block_actions payload.

    Returns:
        PressedWidget | None: What it says, or None when the action is not
            one of Welt's answering widgets (or the submitted text is empty —
            nothing to answer with).
    """
    action_id, value = text_in(action, "action_id"), text_in(action, "value")
    if action_id is None or not value:
        return None
    if action_id.startswith(_FORM_SEND_ACTION_ID_PREFIX):
        return _read_form_button(value, "form")
    if action_id.startswith(_FORM_CANCEL_ACTION_ID_PREFIX):
        return _read_form_button(value, "cancel")
    if text_in(action, "type") == "plain_text_input":
        interrupt_id = action_id.removeprefix(_INPUT_ACTION_ID_PREFIX)
        if interrupt_id in ("", action_id):
            return None
        return PressedWidget(interrupt_id, value, "input")
    return _read_option_button(value)


def _read_form_button(value: str, source: AnswerSource) -> PressedWidget | None:
    """Read the interrupt id a form's button carries."""
    interrupt_id = text_in(read_json(value), "iid")
    return PressedWidget(interrupt_id, None, source) if interrupt_id else None


def _read_option_button(value: str) -> PressedWidget | None:
    """
    Decode a pressed button's value into its interrupt id and option value.

    Slack carries the envelope as a string, but the option value inside it
    is read back as the JSON value the option declared — a boolean stays a
    boolean, which is what makes the default buttons answerable by code
    that tests the answer rather than compares it.

    Args:
        value (str): The `value` of the pressed action, as built by
            `build_interrupt_blocks`.

    Returns:
        PressedWidget | None: What it says, or None when the value is not
            Welt's envelope (a button from some other message, or a mangled
            payload).
    """
    decoded = read_json(value)
    interrupt_id = text_in(decoded, "iid")
    # Read by presence: the envelope always carries `v`, and the value it
    # carries may legitimately be null.
    if not isinstance(decoded, dict) or not interrupt_id or "v" not in decoded:
        return None
    return PressedWidget(interrupt_id, decoded["v"], "option")


@dataclass(frozen=True)
class Press:
    """A press of one of Welt's widgets, and the message it was pressed in."""

    channel_id: str
    user_id: str
    message_ts: str
    thread_ts: str
    # The message it was pressed in, and its blocks.
    message: dict
    blocks: list[dict]
    action_id: str
    widget: PressedWidget
    # What every field of the message holds, which a form's answer is read from.
    fields: object


def read_press(
    body: Mapping[str, object],
    action: object,
    *,
    channel_id: str | None,
    user_id: str | None,
) -> Press | str:
    """
    Read which question a press answers, and with what.

    Args:
        body (Mapping[str, object]): The full block_actions payload.
        action (object): The pressed action from it.
        channel_id (str | None): The channel it was made in, if known.
        user_id (str | None): Who pressed, if known.

    Returns:
        Press | str: The press, or what is wrong with it, to follow "a button
            press" in the log.
    """
    if channel_id is None or user_id is None:
        return "without a channel or a user"
    message = body.get("message")
    if not isinstance(message, dict):
        return "that carried no message"
    ts, thread_ts = text_in(message, "ts"), text_in(message, "thread_ts")
    if ts is None or thread_ts is None:
        return "without message timestamps"
    action_id = text_in(action, "action_id")
    if action_id is None:
        return "without an action id"
    widget = read_pressed_widget(action)
    if widget is None:
        return "with an unreadable answer"
    blocks = message.get("blocks")
    if not _are_blocks(blocks):
        return "whose message has no blocks"
    return Press(
        channel_id=channel_id,
        user_id=user_id,
        message_ts=ts,
        thread_ts=thread_ts,
        message=message,
        blocks=blocks,
        action_id=action_id,
        widget=widget,
        fields=body.get("state"),
    )


def with_message_now(press: Press, messages: object) -> Press | None:
    """
    Give a press the message as it is now, not as it was when pressed.

    Args:
        press (Press): The press.
        messages (object): The `messages` that conversations.replies gave.

    Returns:
        Press | None: The press, or None when the message is not among them,
            or has no blocks.
    """
    message = find_message(messages, press.message_ts)
    if message is None:
        return None
    blocks = message.get("blocks")
    return (
        replace(press, message=message, blocks=blocks) if _are_blocks(blocks) else None
    )


def _are_blocks(value: object) -> TypeGuard[list[dict]]:
    """Tell whether a value lists blocks of a message."""
    return isinstance(value, list) and all(isinstance(each, dict) for each in value)


@dataclass(frozen=True)
class Answer:
    """One recorded answer: what it chose, where from, and who gave it."""

    value: object
    source: AnswerSource
    user: str


@dataclass(frozen=True)
class CollectionState:
    """What a button message has asked and collected so far.

    Welt keeps no state of its own, so this rides in the message's own
    metadata between presses. It is Welt-written, but a round trip through
    Slack is still a round trip through the outside world, which is why
    `parse_collection_state` — the only way back in — revalidates it.
    """

    pending: tuple[str, ...]
    answers: Mapping[str, Answer]
    # The AG-UI thread the questions were asked on, which is where the
    # answers go.
    agui_thread_id: str
    # The messages held from that run, to send back with the answers.
    agui_messages: tuple[AguiMessage, ...] = ()
    # Where they are kept instead, when they do not fit the metadata.
    agui_messages_key: str | None = None
    # The field a typed answer goes into, by the ID of the interrupt.
    agui_answer_fields: Mapping[str, str] = field(default_factory=dict)
    # The form of each question asked with one, by the ID of the interrupt, to
    # read its answer with. The metadata carries its schema.
    agui_forms: Mapping[str, QuestionForm] = field(default_factory=dict)
    # The stretch of the Slack thread that run was given. None for questions
    # an earlier version of Welt asked, which do not carry it.
    agui_span: ThreadSpan | None = None


def initial_collection_state(
    interrupts: Sequence[Interrupt],
    *,
    agui_thread_id: str,
    agui_messages: tuple[AguiMessage, ...] = (),
    agui_span: ThreadSpan | None = None,
) -> CollectionState:
    """
    Build the collection state for a freshly posted button message.

    Args:
        interrupts (Sequence[Interrupt]): The interrupts of one stop.
        agui_thread_id (str): The AG-UI thread they were asked on.
        agui_messages (tuple[AguiMessage, ...]): The messages held from that run.
        agui_span (ThreadSpan | None): The stretch of the Slack thread that
            run was given.

    Returns:
        CollectionState: The state — every interrupt pending, no answers yet.
    """
    return CollectionState(
        pending=tuple(interrupt.id for interrupt in interrupts),
        answers={},
        agui_thread_id=agui_thread_id,
        agui_messages=agui_messages,
        agui_answer_fields={
            interrupt.id: interrupt.answer_field
            for interrupt in interrupts
            if interrupt.answer_field is not None
        },
        agui_forms={
            interrupt.id: interrupt.form
            for interrupt in interrupts
            if interrupt.form is not None
        },
        agui_span=agui_span,
    )


def build_agui_answers(state: CollectionState) -> dict[str, object]:
    """
    Build the payload each AG-UI question is resumed with.

    Args:
        state (CollectionState): The collection state, fully answered.

    Returns:
        dict[str, object]: The payload per interrupt id, in pending order; one
            without an answer has none. A
            button's value is the payload itself, a typed answer goes into
            the field its question takes, and a form's fields make up what
            its schema asks for; a cancelled question has `CANCELLED` instead.
    """
    return {
        interrupt_id: _build_agui_answer(
            state.answers[interrupt_id],
            answer_field=state.agui_answer_fields.get(interrupt_id),
            form=state.agui_forms.get(interrupt_id),
        )
        for interrupt_id in state.pending
        if interrupt_id in state.answers
    }


def _build_agui_answer(
    answer: Answer, *, answer_field: str | None, form: QuestionForm | None
) -> object:
    """Build what one question is resumed with."""
    match answer.source:
        case "cancel":
            return CANCELLED
        case "form" if form is not None and isinstance(answer.value, dict):
            return build_form_payload(form.schema, answer.value)
        case "input" if answer_field is not None:
            return {answer_field: answer.value}
        case _:
            return answer.value


def build_collection_metadata(state: CollectionState) -> dict:
    """
    Wrap a collection state as Slack message metadata.

    Slack drops metadata over its size limit altogether, so the held
    messages give way first: to the calls that still wait for a result, which
    are what a resume cannot do without, and then to nothing
    (`has_room_for_open_calls`).

    Args:
        state (CollectionState): The collection state to carry.

    Returns:
        dict: The `metadata` argument for chat.postMessage / chat.update.
    """
    for messages in (state.agui_messages, open_calls(state.agui_messages)):
        metadata = _collection_metadata(replace(state, agui_messages=messages))
        if metadata_bytes(metadata) <= METADATA_MAX_BYTES:
            return metadata
    return _collection_metadata(replace(state, agui_messages=()))


def add_overflow_notice(blocks: list[dict], text: str) -> list[dict]:
    """
    Say under the questions that the paused run could not be kept.

    Args:
        blocks (list[dict]): The blocks of the button message.
        text (str): The notice.

    Returns:
        list[dict]: The blocks with the notice, or as they are when the
            questions fill the message.
    """
    if len(blocks) >= _MAX_BLOCKS:
        return blocks
    element = {"type": "plain_text", "text": text}
    return [*blocks, {"type": "context", "elements": [element]}]


def fits_metadata(state: CollectionState) -> bool:
    """
    Tell whether a message's metadata has room for all of a state.

    Args:
        state (CollectionState): The collection state.

    Returns:
        bool: True when no held message has to give way.
    """
    return metadata_bytes(_collection_metadata(state)) <= METADATA_MAX_BYTES


def has_room_for_open_calls(state: CollectionState) -> bool:
    """
    Tell whether a message's metadata can carry the calls a resume needs.

    Args:
        state (CollectionState): The collection state.

    Returns:
        bool: True when the held calls that wait for a result fit, or none
            are held.
    """
    return not state.agui_messages or fits_metadata(
        replace(state, agui_messages=open_calls(state.agui_messages))
    )


def has_room_for_answers(state: CollectionState) -> bool:
    """
    Tell whether a message's metadata can carry the answers so far.

    Slack drops metadata over its limit altogether, and the questions still
    open with it. The held messages give way first, so they do not count.

    Args:
        state (CollectionState): The collection state.

    Returns:
        bool: True when the answers survive until the next press.
    """
    return fits_metadata(replace(state, agui_messages=()))


def names_to_log(interrupts: Sequence[Interrupt]) -> list[tuple[str, str]]:
    """
    Name the interrupts of a stop for the log.

    Args:
        interrupts (Sequence[Interrupt]): The interrupts.

    Returns:
        list[tuple[str, str]]: The ID and name of each. What they ask stays
            out, as it may quote what was said.
    """
    return [(interrupt.id, interrupt.name) for interrupt in interrupts]


def bucket_to_store_in(state: CollectionState, bucket: str | None) -> str | None:
    """
    Say where the held messages are to be kept, if not in the metadata.

    Args:
        state (CollectionState): The collection state.
        bucket (str | None): PAUSED_RUN_BUCKET, when it is set.

    Returns:
        str | None: The bucket; None when the metadata holds them, or there is
            nowhere else.
    """
    return bucket if must_store_messages(state) else None


def with_stored_messages(
    state: CollectionState, stored: str | Exception
) -> CollectionState:
    """
    Note where the held messages went.

    Args:
        state (CollectionState): The collection state.
        stored (str | Exception): The key they are kept under, or what keeping
            them failed with.

    Returns:
        CollectionState: The state, with the key in place of the messages. When
            they could not be kept there, the state as it was: the metadata
            still keeps what fits.
    """
    if isinstance(stored, Exception):
        return state
    return replace(state, agui_messages=(), agui_messages_key=stored)


@dataclass(frozen=True)
class RunInBucket:
    """Where the messages held from a run are kept."""

    bucket: str
    key: str


def find_held_messages(
    state: CollectionState, bucket: str | None
) -> tuple[AguiMessage, ...] | RunInBucket | ValueError:
    """
    Find the messages held from the run that asked.

    Args:
        state (CollectionState): The collection state.
        bucket (str | None): PAUSED_RUN_BUCKET, when it is set.

    Returns:
        tuple[AguiMessage, ...] | RunInBucket | ValueError: The messages, or
            where they are; or, returned rather than raised, that they are in
            a bucket that is no longer set.
    """
    if state.agui_messages_key is None:
        return state.agui_messages
    if bucket is None:
        return ValueError("The paused run is in a bucket that is no longer set")
    return RunInBucket(bucket, state.agui_messages_key)


def read_held_messages(run: object) -> tuple[AguiMessage, ...] | ValueError:
    """
    Read the messages held from a run back from where they were kept.

    Args:
        run (object): What was kept there.

    Returns:
        tuple[AguiMessage, ...] | ValueError: The messages; or, returned rather
            than raised, that they are not intact.
    """
    if not isinstance(run, list):
        return ValueError("The paused run holds no messages")
    messages = tuple(each for each in run if is_message(each))
    if len(messages) != len(run):
        return ValueError("The paused run holds a message Welt cannot read")
    return messages


def must_store_messages(state: CollectionState) -> bool:
    """
    Tell whether the held messages need a place outside the metadata.

    Args:
        state (CollectionState): The collection state.

    Returns:
        bool: True when messages are held and some would have to give way.
    """
    return bool(state.agui_messages) and not fits_metadata(state)


def loses_form(state: CollectionState) -> bool:
    """
    Tell whether a question asked as a form could not be answered.

    Slack would drop the metadata, and the form's schema with it.

    Args:
        state (CollectionState): The collection state.

    Returns:
        bool: True when a form is asked and does not fit the metadata.
    """
    return bool(state.agui_forms) and not has_room_for_answers(state)


def loses_paused_run(state: CollectionState) -> bool:
    """
    Tell whether nothing of the held messages is kept with the questions.

    Args:
        state (CollectionState): The collection state.

    Returns:
        bool: True when messages are held and the metadata carries none of
            them, not even the calls that wait for a result.
    """
    kept = build_collection_metadata(state)["event_payload"]
    return bool(state.agui_messages) and "agui_messages" not in kept


def open_calls(messages: Sequence[AguiMessage]) -> tuple[AguiMessage, ...]:
    """
    Keep only the tool calls that have no result, and the messages they are in.

    Args:
        messages (Sequence[AguiMessage]): AG-UI messages.

    Returns:
        tuple[AguiMessage, ...]: The assistant messages with such calls, holding
            those calls alone.
    """
    answered = {
        message.get("toolCallId") for message in messages if message["role"] == "tool"
    }
    kept: list[AguiMessage] = []
    for message in messages:
        calls = [
            call
            for call in message.get("toolCalls") or []
            if call["id"] not in answered
        ]
        if calls:
            kept.append({"id": message["id"], "role": "assistant", "toolCalls": calls})
    return tuple(kept)


def _collection_metadata(state: CollectionState) -> dict:
    return {
        "event_type": METADATA_EVENT_TYPE,
        "event_payload": {
            "pending": list(state.pending),
            "answers": {
                interrupt_id: {
                    "value": answer.value,
                    "source": answer.source,
                    "user": answer.user,
                }
                for interrupt_id, answer in state.answers.items()
            },
            "agui_thread_id": state.agui_thread_id,
            **(
                {}
                if state.agui_messages_key is None
                else {"agui_messages_key": state.agui_messages_key}
            ),
            **(
                {"agui_answer_fields": dict(state.agui_answer_fields)}
                if state.agui_answer_fields
                else {}
            ),
            **(
                {
                    "agui_forms": {
                        interrupt_id: asked.schema
                        for interrupt_id, asked in state.agui_forms.items()
                    }
                }
                if state.agui_forms
                else {}
            ),
            **(
                {}
                if state.agui_span is None
                else {"agui_span": asdict(state.agui_span)}
            ),
            **(
                {"agui_messages": list(state.agui_messages)}
                if state.agui_messages
                else {}
            ),
        },
    }


def parse_collection_state(message: object) -> CollectionState | None:
    """
    Read the collection state back out of a button message.

    An answer that did not survive the round trip intact is dropped rather
    than repaired, which leaves its question pending: pressing again is
    the recovery, and resuming the agent with an answer nobody gave is not.

    Args:
        message (object): The message object (from the block_actions
            payload, or fetched with include_all_metadata).

    Returns:
        CollectionState | None: The validated state, or None when the
            message carries no intact welt_interrupt metadata. Questions
            asked before Welt spoke AG-UI only name no AG-UI thread, and
            have nowhere to send their answers, so they read as None too.
    """
    metadata = fields_in(message, "metadata")
    if metadata.get("event_type") != METADATA_EVENT_TYPE:
        return None
    state = fields_in(metadata, "event_payload")
    pending = _parsed_pending(state.get("pending"))
    answers = state.get("answers")
    agui_thread_id = text_in(state, "agui_thread_id")
    if pending is None or not isinstance(answers, dict) or not agui_thread_id:
        return None
    kept = _parsed_run(state)
    if kept is None:
        return None
    return replace(
        kept,
        pending=pending,
        answers=_parsed_answers(answers),
        agui_thread_id=agui_thread_id,
    )


def _parsed_pending(pending: object) -> tuple[str, ...] | None:
    """Read the IDs of a state's questions, or None when they are not intact."""
    if not isinstance(pending, list) or not pending:
        return None
    ids = tuple(each for each in pending if isinstance(each, str) and each)
    return ids if len(ids) == len(pending) else None


def _parsed_run(state: dict) -> CollectionState | None:
    """
    Read what a state keeps of the run that asked the questions.

    Args:
        state (dict): The metadata's `event_payload`.

    Returns:
        CollectionState | None: A state with nothing else in it; None when any
            of it is there but not intact, since the run would be resumed with
            something else than it stopped on.
    """
    messages = state.get("agui_messages", [])
    key = state.get("agui_messages_key")
    answer_fields = state.get("agui_answer_fields", {})
    span = state.get("agui_span")
    if not isinstance(messages, list) or not all(is_message(each) for each in messages):
        return None
    if not isinstance(key, str | None) or not isinstance(answer_fields, dict):
        return None
    if not all(isinstance(each, str) for each in answer_fields.values()):
        return None
    forms = _parsed_forms(state.get("agui_forms", {}))
    read = None if span is None else read_span(span)
    if forms is None or (span is not None and read is None):
        return None
    return CollectionState(
        pending=(),
        answers={},
        agui_thread_id="",
        agui_messages=tuple(messages),
        agui_messages_key=key,
        agui_answer_fields=answer_fields,
        agui_forms=forms,
        agui_span=read,
    )


def _parsed_forms(schemas: object) -> dict[str, QuestionForm] | None:
    """Read the forms of a state's questions, or None when one is not intact."""
    if not isinstance(schemas, dict):
        return None
    forms: dict[str, QuestionForm] = {}
    for interrupt_id, schema in schemas.items():
        form = read_question_form(schema)
        if isinstance(form, str):
            return None
        forms[interrupt_id] = form
    return forms


def _parsed_answers(answers: dict) -> dict[str, Answer]:
    """
    Validate the recorded answers of a state read back from metadata.

    Args:
        answers (dict): The state's `answers` value, straight from the
            message metadata.

    Returns:
        dict[str, Answer]: The entries carrying both a value and an
            answerer; anything else is left out.
    """
    parsed: dict[str, Answer] = {}
    for interrupt_id, answer in answers.items():
        if not isinstance(interrupt_id, str) or not isinstance(answer, dict):
            continue
        # The value is read by presence — any JSON value is an answer,
        # null included — while the answerer must be a name and the source
        # one of the widgets an answer can come from.
        source = _parsed_source(answer.get("source"))
        user = text_in(answer, "user")
        if "value" not in answer or source is None or user is None:
            continue
        parsed[interrupt_id] = Answer(value=answer["value"], source=source, user=user)
    return parsed


def _parsed_source(source: object) -> AnswerSource | None:
    """Read the widget an answer came from."""
    return next((known for known in _ANSWER_SOURCES if known == source), None)


def record_answer(
    state: CollectionState,
    *,
    interrupt_id: str,
    value: object,
    source: AnswerSource,
    user_id: str,
) -> CollectionState | None:
    """
    Record one button press into a collection state.

    An answer the interrupt already has is overwritten.

    Args:
        state (CollectionState): The current collection state.
        interrupt_id (str): The interrupt the pressed button belongs to.
        value (object): The answer the press submitted — the option's
            declared value, or the typed text.
        source (AnswerSource): The widget the answer came from.
        user_id (str): The Slack user id of the presser, for the audit
            trail in the metadata.

    Returns:
        CollectionState | None: The new state, or None when the interrupt
            id is not one this message is collecting.
    """
    if interrupt_id not in state.pending:
        return None
    answers = dict(state.answers)
    answers[interrupt_id] = Answer(value=value, source=source, user=user_id)
    return replace(state, answers=answers)


def is_fully_answered(state: CollectionState) -> bool:
    """
    Check whether every pending interrupt has an answer.

    Args:
        state (CollectionState): The collection state.

    Returns:
        bool: True when the collected answers cover all pending ids.
    """
    return all(interrupt_id in state.answers for interrupt_id in state.pending)


def _asked_form(
    state: CollectionState, interrupt_id: str
) -> tuple[str, QuestionForm] | None:
    """Find the form a question was asked with, and its form_id."""
    asked = state.agui_forms.get(interrupt_id)
    if asked is None or interrupt_id not in state.pending:
        return None
    return _form_id(state.pending.index(interrupt_id)), asked


def form_needs_time_zone(state: CollectionState, interrupt_id: str) -> bool:
    """
    Tell whether a form's answer depends on the presser's time zone.

    Args:
        state (CollectionState): The collection state.
        interrupt_id (str): The question asked as a form.

    Returns:
        bool: True when the form has a date-time field, which Slack shows
            in the viewer's own time zone.
    """
    asked = _asked_form(state, interrupt_id)
    return asked is not None and any(
        form_field.kind == "date_time" for form_field in asked[1].form.fields
    )


def read_form_answer(
    state: CollectionState,
    *,
    interrupt_id: str,
    press_state: object,
    time_zone: tzinfo,
) -> dict | list[str] | None:
    """
    Read the answer of a question asked as a form, when Send is pressed.

    Args:
        state (CollectionState): The collection state.
        interrupt_id (str): The question whose Send was pressed.
        press_state (object): The press's `state`, which holds every
            field's current value.
        time_zone (tzinfo): The presser's time zone, for date-times.

    Returns:
        dict | list[str] | None: The fields that were filled; the problems
            that keep the answer from being sent, one sentence each; or
            None when the question was not asked as a form.
    """
    asked = _asked_form(state, interrupt_id)
    if asked is None:
        return None
    form_id, question = asked
    return read_form(
        question.form, form_id=form_id, state=press_state, time_zone=time_zone
    )


def find_message(messages: object, ts: str) -> dict | None:
    """
    Find a message among those Slack gave.

    Args:
        messages (object): The `messages` of conversations.replies.
        ts (str): The message's timestamp.

    Returns:
        dict | None: The message, or None when it is not among them.
    """
    listed = messages if isinstance(messages, list) else []
    return next(
        (each for each in listed if isinstance(each, dict) and each.get("ts") == ts),
        None,
    )


def needs_time_zone(press: Press, state: CollectionState) -> bool:
    """
    Tell whether reading a press takes the presser's time zone.

    Args:
        press (Press): The press.
        state (CollectionState): The collection state.

    Returns:
        bool: True for the Send of a form with a date-time field. Cancel
            reads no field.
    """
    return press.widget.source == "form" and form_needs_time_zone(
        state, press.widget.interrupt_id
    )


def read_time_zone(user: object) -> str | None:
    """
    Read the time zone a user is in.

    Args:
        user (object): The `user` that users.info gave.

    Returns:
        str | None: Its name, or None when Slack gave none.
    """
    return text_in(user, "tz")


@dataclass(frozen=True)
class AnswerTooLong:
    """An answer the metadata has no room for while other questions are open."""


@dataclass(frozen=True)
class IncompleteForm:
    """A form that was sent before it was filled in as asked."""

    # What to fix, one sentence each.
    problems: list[str]


def take_answer(
    press: Press,
    state: CollectionState,
    *,
    time_zone: tzinfo,
) -> CollectionState | IncompleteForm | AnswerTooLong | str:
    """
    Take the answer a press gives to its question.

    Args:
        press (Press): The press.
        state (CollectionState): The collection state.
        time_zone (tzinfo): The presser's time zone, for a press that
            `needs_time_zone`.

    Returns:
        CollectionState | IncompleteForm | AnswerTooLong | str: The state with
            the answer recorded; what keeps it from being taken; or what the
            press is when it answers nothing asked here, to follow "Ignoring"
            in the log.
    """
    widget = press.widget
    if widget.interrupt_id in state.answers:
        return "a button press for a question that has its answer"
    value = widget.choice
    if widget.source == "form":
        read = read_form_answer(
            state,
            interrupt_id=widget.interrupt_id,
            press_state=press.fields,
            time_zone=time_zone,
        )
        if read is None:
            return "a Send for a question not asked as a form"
        if isinstance(read, list):
            return IncompleteForm(read)
        value = read
    updated = record_answer(
        state,
        interrupt_id=widget.interrupt_id,
        value=value,
        source=widget.source,
        user_id=press.user_id,
    )
    if updated is None:
        return "a button press for an unknown interrupt"
    # The last answer goes straight to the agent, so it needs no room.
    if not is_fully_answered(updated) and not has_room_for_answers(updated):
        return AnswerTooLong()
    return updated


def show_form_answer_problems(
    blocks: list[dict],
    state: CollectionState,
    *,
    interrupt_id: str,
    problems: Sequence[str],
) -> list[dict]:
    """
    Show under a form why its answer was not sent.

    Args:
        blocks (list[dict]): The message's blocks.
        state (CollectionState): The collection state.
        interrupt_id (str): The question asked as a form.
        problems (Sequence[str]): What `read_form_answer` found.

    Returns:
        list[dict]: The blocks with the problems under the form's buttons.
    """
    asked = _asked_form(state, interrupt_id)
    if asked is None:
        return blocks
    return show_form_problems(blocks, form_id=asked[0], problems=problems)


def replace_answered_form(
    blocks: list[dict],
    state: CollectionState,
    *,
    interrupt_id: str,
    presser_name: str,
    answer: object,
) -> list[dict]:
    """
    Replace a form with what was sent, once Send or Cancel is pressed.

    Like a button's receipt, the line says who answered, and the form's
    fields and buttons are gone, so the question is not answered twice.

    Args:
        blocks (list[dict]): The message's blocks.
        state (CollectionState): The collection state.
        interrupt_id (str): The question asked as a form.
        presser_name (str): The answerer's display name.
        answer (object): The fields sent, or None for Cancel.

    Returns:
        list[dict]: The blocks, the form's own replaced by its receipt.
    """
    asked = _asked_form(state, interrupt_id)
    if asked is None:
        return blocks
    form_id, question = asked
    name = _escape_mrkdwn(presser_name)
    if not isinstance(answer, dict):
        receipt = f"Cancelled by {name}"
    else:
        described = describe_answer(question.form, answer)
        receipt = (
            f"{described}\n— answered by {name}"
            if described
            else (f"Sent with no fields filled — answered by {name}")
        )
    return replace_form_blocks(blocks, form_id=form_id, receipt=receipt)


def _escape_mrkdwn(text: str) -> str:
    """Escape what mrkdwn would read as markup: a name is shown as written."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# The per-widget block_id suffixes of build_interrupt_blocks, named after
# the reason contract's widget keys.
_WIDGET_ID_SUFFIXES = ("_options", "_input")


def _widget_group(block_id: object) -> str | None:
    """
    Extract a widget block_id's question-group stem.

    Widget block_ids are unique within a message (Slack rejects
    duplicates), so a question's widgets share a group stem plus a
    per-widget suffix. Comparing stems for equality — rather than prefix
    matching — keeps `q_1` from also claiming `q_10`'s widgets.

    Args:
        block_id (object): A block's block_id, if any.

    Returns:
        str | None: The stem before the widget suffix, or None for ids
            without one (foreign blocks, or none at all).
    """
    if not isinstance(block_id, str):
        return None
    for suffix in _WIDGET_ID_SUFFIXES:
        if block_id.endswith(suffix):
            return block_id[: -len(suffix)]
    return None


def replace_answered_blocks(
    blocks: object, *, action_id: str, presser_name: str, answer: object
) -> list | None:
    """
    Rewrite a button message's blocks after a question is answered.

    The question's widget blocks become one context line carrying the
    answer — the pressed button's label, or the submitted text — and who
    gave it: the visible receipt, and the guard against double answers
    (the widgets are gone). A question rendering both buttons and a text
    field retires them together, whichever answered first. The line is
    plain text (no escaping needed), and the answerer deliberately not a
    mention. Other blocks (including other questions' still-pending
    widgets) are kept as they are.

    Args:
        blocks (object): The message's current blocks.
        action_id (str): The action_id of the answered widget.
        presser_name (str): The answerer's display name.
        answer (object): The decoded answer, echoed for a text field.

    Returns:
        list | None: The new blocks, or None when no block carries the
            answered widget (already replaced, or a foreign message).
    """
    if not isinstance(blocks, list):
        return None
    target_index = None
    label = None
    for index, block in enumerate(blocks):
        label = _receipt_label(block, action_id, answer)
        if label is not None:
            target_index = index
            break
    if target_index is None or label is None:
        return None
    target = blocks[target_index]
    group_id = (
        _widget_group(target.get("block_id")) if isinstance(target, dict) else None
    )
    updated: list = []
    inserted = False
    for index, block in enumerate(blocks):
        in_group = index == target_index or (
            group_id is not None
            and isinstance(block, dict)
            and _widget_group(block.get("block_id")) == group_id
        )
        if not in_group:
            updated.append(block)
            continue
        if inserted:
            continue  # the question's other widget, retired with the first
        updated.append(
            {
                "type": "context",
                "elements": [
                    {
                        "type": "plain_text",
                        # Plain-text objects cap at 3000 characters, in a
                        # context line as anywhere else.
                        "text": _clip(
                            f"“{label}” — answered by {presser_name}",
                            _TEXT_OBJECT_MAX,
                        ),
                    }
                ],
            }
        )
        inserted = True
    return updated


def show_answer(
    press: Press, state: CollectionState, *, names: Mapping[str, str]
) -> list[dict]:
    """
    Show in a button message what its pressed question was answered with.

    Args:
        press (Press): The press, with the message's current blocks.
        state (CollectionState): The collection state, with the answer.
        names (Mapping[str, str]): Display names by Slack ID, for who
            answered. A name that could not be looked up leaves the raw ID.

    Returns:
        list[dict]: The blocks with the question's widgets replaced by its
            receipt, or as they are when they do not hold the pressed widget.
    """
    interrupt_id = press.widget.interrupt_id
    answer = state.answers.get(interrupt_id)
    if answer is None:
        return press.blocks
    presser_name = names.get(answer.user, answer.user)
    if answer.source in ("form", "cancel"):
        return replace_answered_form(
            press.blocks,
            state,
            interrupt_id=interrupt_id,
            presser_name=presser_name,
            answer=answer.value,
        )
    replaced = replace_answered_blocks(
        press.blocks,
        action_id=press.action_id,
        presser_name=presser_name,
        answer=answer.value,
    )
    return press.blocks if replaced is None else replaced


@dataclass(frozen=True)
class QuestionMessage:
    """A message of Welt's about the questions a run stopped on."""

    text: str
    # None for a message without any, and so for its metadata.
    blocks: list[dict] | None = None
    metadata: dict | None = None
    # What the log is told of what the message could not keep.
    warning: str | None = None


def build_question_message(
    blocks: Sequence[dict], state: CollectionState
) -> QuestionMessage:
    """
    Build the message that asks, or shows what was answered so far.

    Args:
        blocks (Sequence[dict]): Its blocks.
        state (CollectionState): The collection state to carry.

    Returns:
        QuestionMessage: The message.
    """
    return QuestionMessage(
        text=build_fallback_text(blocks, default=INTERRUPT_PROMPT_TEXT),
        blocks=list(blocks),
        metadata=build_collection_metadata(state),
        warning=(
            None
            if has_room_for_open_calls(state)
            else "The paused calls do not fit the message's metadata, so an agent "
            "that keeps no paused run cannot resume"
        ),
    )


def build_asking_message(blocks: list[dict], state: CollectionState) -> QuestionMessage:
    """
    Build the message that a stop's questions are first asked with.

    Args:
        blocks (list[dict]): The questions (`build_interrupt_blocks`).
        state (CollectionState): The collection state to carry.

    Returns:
        QuestionMessage: The message, which says so where the paused run could
            not be kept, or, for a form that could not be answered here, that
            instead of the questions.
    """
    if loses_form(state):
        return QuestionMessage(
            text=FORM_TOO_LARGE_TEXT,
            warning="A form does not fit the question's metadata",
        )
    if loses_paused_run(state):
        blocks = add_overflow_notice(blocks, PAUSED_RUN_TOO_LARGE_TEXT)
    return build_question_message(blocks, state)


def build_fallback_text(blocks: Sequence, *, default: str) -> str:
    """
    Say what a button message holds, for where its blocks cannot be drawn.

    A message's `text` stands in for its blocks wherever they are not
    rendered — a preview, a search result, a screen reader. A button
    message is posted asking for a decision and then rewritten as the
    answers come in, so the line it was posted with stops describing it.
    Reading the blocks it now renders keeps the two saying the same
    thing: the questions, the answers given, and the widgets still
    waiting, since what a reader cannot see is exactly what they most
    need told. The reading is the one a thread's history is built with,
    so nothing is worded twice.

    Args:
        blocks (Sequence): The blocks the message renders.
        default (str): The text to stand in when the blocks read as
            nothing.

    Returns:
        str: What the blocks say, clipped to what Slack takes.
    """
    return _clip(blocks_as_markdown(list(blocks)), _FALLBACK_TEXT_MAX) or default


def append_context_notice(blocks: Sequence[dict], text: str) -> list[dict]:
    """
    Add a notice to the end of the receipt line a stop ends with.

    Used for the resume-failure notice once every question is answered, so
    the last block is the receipt line of the last question — the same
    understated visual language, plain text so nothing in it parses as a
    mention. Joining that line rather than adding a block of its own keeps
    the count where it was: a stop may fill all the blocks one message
    holds, and answering it leaves the count unchanged.

    Args:
        blocks (Sequence[dict]): The message's current blocks.
        text (str): The notice text.

    Returns:
        list[dict]: The blocks with the notice at the end of the last one, or
            under it when it is no such line and the message has room.
    """
    notice = {"type": "plain_text", "text": text}
    last = blocks[-1] if blocks else {}
    if last.get("type") == "context":
        joined = {**last, "elements": [*entries_in(last, "elements"), notice]}
        return [*blocks[:-1], joined]
    if len(blocks) >= _MAX_BLOCKS:
        return [*blocks]
    return [*blocks, {"type": "context", "elements": [notice]}]


def _receipt_label(block: object, action_id: str, answer: object) -> str | None:
    """
    Derive the receipt text if this block holds the answered widget.

    A button is receipted by its own label, so what it submitted never has
    to be rendered. A text field is receipted by the text that was typed,
    which is text already — the JSON rendering is the receipt's way of
    saying it can show any answer, not a claim that a field could submit
    something else.

    Args:
        block (object): One block of the message.
        action_id (str): The action_id of the answered widget.
        answer (object): The decoded answer.

    Returns:
        str | None: The pressed button's label, the submitted text for a
            text field, or None when this block does not hold the widget.
    """
    if not isinstance(block, dict):
        return None
    if block.get("type") == "input":
        element = block.get("element")
        if isinstance(element, dict) and element.get("action_id") == action_id:
            if isinstance(answer, str):
                return answer
            return json.dumps(answer, ensure_ascii=False)
        return None
    if block.get("type") != "actions":
        return None
    elements = block.get("elements")
    if not isinstance(elements, list):
        return None
    for element in elements:
        if not isinstance(element, dict) or element.get("action_id") != action_id:
            continue
        text = element.get("text")
        label = text.get("text") if isinstance(text, dict) else None
        return label if isinstance(label, str) and label else "Selected"
    return None
