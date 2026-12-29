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

from cobito import (
    METADATA_MAX_BYTES,
    Form,
    FormButton,
    build_form_blocks,
    describe_answer,
    metadata_bytes,
    parse_form,
    read_form,
    replace_form_blocks,
    show_form_problems,
)
from slack_as_markdown import blocks_as_markdown

from app.bolt_logic import FORM_FIELD_ACTION_ID, INTERRUPT_ACTION_PREFIX
from app.converse_logic import ThreadSpan
from app.stream_logic import CANCELLED, Interrupt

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

# The field of a form that asks for one value rather than an object of them,
# which is also its label where the schema has no title.
_VALUE_FIELD = "Answer"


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
    return text[: limit - 1] + "…"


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


def build_interrupt_blocks(interrupts: Sequence[Interrupt]) -> list[dict]:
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
        list[dict]: The Block Kit blocks for chat.postMessage.

    Raises:
        ValueError: If the stop's questions need more blocks than one
            message holds.
    """
    blocks = _build_question_blocks(interrupts, lists_alike=True)
    if len(blocks) > _MAX_BLOCKS or len(json.dumps(blocks)) > _LISTED_BLOCKS_MAX:
        # Choices that read alike are better than no question.
        blocks = _build_question_blocks(interrupts, lists_alike=False)
    if len(blocks) > _MAX_BLOCKS:
        raise ValueError(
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
        if interrupt.form_schema is not None:
            blocks.extend(_form_blocks(interrupt, index))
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


def _form_blocks(interrupt: Interrupt, index: int) -> list[dict]:
    """Build the fields of a question asked as a form, under Send and Cancel."""
    form = _form(interrupt.form_schema)
    if form is None:
        raise ValueError(f"interrupt {interrupt.id} has no form Slack can show")
    value = json.dumps({"iid": interrupt.id}, ensure_ascii=False)
    return build_form_blocks(
        form,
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


def parse_form_schema(schema: dict) -> Form | str:
    """
    Read a question's schema as the form it is asked with.

    A form is an object of fields and knows no null, so a value that is not an
    object is asked as the only field of one, and a value that may be null as
    a field that may be left empty. `build_form_payload` turns the fields back
    into what the schema asks for.

    Args:
        schema (dict): The question's `responseSchema`.

    Returns:
        Form | str: The form, or why it cannot be asked in a message.
    """
    if schema.get("type") != "object":
        if not _checks_choices(schema):
            return "its choices cannot be offered in a form"
        schema = {
            "type": "object",
            "properties": {_VALUE_FIELD: schema},
            "required": [_VALUE_FIELD],
        }
    properties = schema.get("properties") or {}
    fillable = {name: _without_null(spec) for name, spec in properties.items()}
    return parse_form(
        {
            **schema,
            "properties": {
                name: properties[name] if spec is None else spec
                for name, spec in fillable.items()
            },
            "required": [
                name
                for name in schema.get("required") or []
                if fillable.get(name) is None
            ],
        }
    )


def _without_null(schema: dict) -> dict | None:
    """
    Read the schema of a value that may be null as the value's own.

    Args:
        schema (dict): The schema: `anyOf` it and null, as Pydantic writes
            `X | None`, or with `"null"` as a second type.

    Returns:
        dict | None: The value's schema; None when it may not be null, or a
            field could not hold the answer to it.
    """
    match schema:
        case {"anyOf": [{"type": "null"}, dict(value)]}:
            pass
        case {"anyOf": [dict(value), {"type": "null"}]}:
            pass
        case {"type": ["null", kind] | [kind, "null"]}:
            value = {"type": kind}
        case _:
            return None
    around = {key: each for key, each in schema.items() if key not in ("anyOf", "type")}
    value = {**value, **around}
    return value if _checks_choices(value) else None


def _checks_choices(schema: dict) -> bool:
    """
    Tell whether a form's field takes only the choices a schema names, if any.

    A form offers only strings to choose from. A number is typed, whatever its
    schema names.
    """
    return schema.get("type") == "string" or not {"enum", "const"} & schema.keys()


def build_form_payload(schema: dict, fields: dict) -> object:
    """
    Build what a schema asks for from the fields its form was sent with.

    Args:
        schema (dict): The question's `responseSchema`.
        fields (dict): The fields that were filled.

    Returns:
        object: The fields, with null for each that was left empty and may be
            null, or the one value of a schema that is not an object.
    """
    if schema.get("type") != "object":
        return fields.get(_VALUE_FIELD)
    empty = {
        name: None
        for name, spec in schema["properties"].items()
        if name not in fields and _without_null(spec) is not None
    }
    return {**fields, **empty}


def _form(schema: dict | None) -> Form | None:
    form = None if schema is None else parse_form_schema(schema)
    return None if isinstance(form, str) else form


def _form_id(index: int) -> str:
    """Name the form of the question at this index in its stop."""
    return f"{INTERRUPT_ACTION_PREFIX}f_{index}"


def parse_action_answer(action: object) -> tuple[str, object, str] | None:
    """
    Decode one pressed action into its interrupt id and answer.

    Both answering widgets arrive as block_actions: a button press carries
    Welt's envelope in the action's `value`, a submitted text field carries
    the interrupt id in its action_id and the typed text as its `value`. A
    form's Send and Cancel carry the interrupt id alone, since the answer
    of a form is read from the press's state (`read_form_answer`).

    Args:
        action (object): The pressed action from the block_actions payload.

    Returns:
        tuple[str, object, str] | None: The interrupt id, the answer — the
            option's declared value for a button, the typed text for a
            field, None for a form's buttons — and the widget it came from,
            or None when the action is not one of Welt's answering widgets
            (or the submitted text is empty — nothing to answer with).
    """
    if not isinstance(action, dict):
        return None
    action_id = action.get("action_id")
    for prefix, source in (
        (_FORM_SEND_ACTION_ID_PREFIX, "form"),
        (_FORM_CANCEL_ACTION_ID_PREFIX, "cancel"),
    ):
        if isinstance(action_id, str) and action_id.startswith(prefix):
            interrupt_id = _form_button_interrupt(action.get("value"))
            return None if interrupt_id is None else (interrupt_id, None, source)
    if action.get("type") == "plain_text_input":
        if not isinstance(action_id, str):
            return None
        if not action_id.startswith(_INPUT_ACTION_ID_PREFIX):
            return None
        interrupt_id = action_id[len(_INPUT_ACTION_ID_PREFIX) :]
        value = action.get("value")
        if not interrupt_id or not isinstance(value, str) or not value:
            return None
        return interrupt_id, value, "input"
    pressed = parse_button_value(action.get("value"))
    if pressed is None:
        return None
    interrupt_id, choice = pressed
    return interrupt_id, choice, "option"


@dataclass(frozen=True)
class AskedMessage:
    """The message a press came from, which holds the questions."""

    message: dict
    ts: str
    thread_ts: str


def read_asked_message(body: Mapping[str, object]) -> AskedMessage | str:
    """
    Read which message a press came from.

    Args:
        body (Mapping[str, object]): The full block_actions payload.

    Returns:
        AskedMessage | str: The message, or what the press lacks, to follow
            "a button press" in the log.
    """
    message = body.get("message")
    if not isinstance(message, dict):
        return "that carried no message"
    ts = message.get("ts")
    thread_ts = message.get("thread_ts")
    if not isinstance(ts, str) or not isinstance(thread_ts, str):
        return "without message timestamps"
    return AskedMessage(message=message, ts=ts, thread_ts=thread_ts)


@dataclass(frozen=True)
class Press:
    """A press of one of Welt's widgets, and the blocks it was pressed in."""

    action_id: str
    interrupt_id: str
    # The answer; None for a form's buttons, whose answer is in the state.
    choice: object
    # The widget it came from, one of `ANSWER_SOURCES`.
    source: str
    blocks: list[dict]


def read_press(message: Mapping[str, object], action: dict) -> Press | str:
    """
    Read which question a press answers, and with what.

    Args:
        message (Mapping[str, object]): The message the press came from.
        action (dict): The pressed action from the block_actions payload.

    Returns:
        Press | str: The press, or what is wrong with it, to follow "a button
            press" in the log.
    """
    action_id = action.get("action_id")
    if not isinstance(action_id, str):
        return "without an action id"
    pressed = parse_action_answer(action)
    if pressed is None:
        return "with an unreadable answer"
    interrupt_id, choice, source = pressed
    blocks = message.get("blocks")
    if not isinstance(blocks, list):
        return "whose message has no blocks"
    return Press(
        action_id=action_id,
        interrupt_id=interrupt_id,
        choice=choice,
        source=source,
        blocks=blocks,
    )


def _form_button_interrupt(value: object) -> str | None:
    """Read the interrupt id a form's button carries, or None."""
    if not isinstance(value, str):
        return None
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return None
    interrupt_id = decoded.get("iid") if isinstance(decoded, dict) else None
    return interrupt_id if isinstance(interrupt_id, str) and interrupt_id else None


def parse_button_value(value: object) -> tuple[str, object] | None:
    """
    Decode a pressed button's value into its interrupt id and option value.

    Slack carries the envelope as a string, but the option value inside it
    is read back as the JSON value the option declared — a boolean stays a
    boolean, which is what makes the default buttons answerable by code
    that tests the answer rather than compares it.

    Args:
        value (object): The `value` of the pressed action, as built by
            `build_interrupt_blocks`.

    Returns:
        tuple[str, object] | None: The interrupt id and the selected option
            value, or None when the value is not Welt's envelope (a button
            from some other message, or a mangled payload).
    """
    if not isinstance(value, str):
        return None
    try:
        decoded = json.loads(value)
    except json.JSONDecodeError:
        return None
    if not isinstance(decoded, dict):
        return None
    interrupt_id = decoded.get("iid")
    if not isinstance(interrupt_id, str) or not interrupt_id:
        return None
    # Read by presence: the envelope always carries `v`, and the value it
    # carries may legitimately be null.
    if "v" not in decoded:
        return None
    return interrupt_id, decoded["v"]


# The widgets an answer can come from, named after the reason keys that
# declare them, then a form's two buttons. The default buttons are the
# options Welt supplies for a reason that declared none, so their answers
# are `option` answers too.
ANSWER_SOURCES = ("option", "input", "form", "cancel")


@dataclass(frozen=True)
class Answer:
    """One recorded answer: what it chose, where from, and who gave it."""

    value: object
    source: str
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
    agui_messages: tuple[dict, ...] = ()
    # Where they are kept instead, when they do not fit the metadata.
    agui_messages_key: str | None = None
    # The field a typed answer goes into, by the ID of the interrupt.
    agui_answer_fields: Mapping[str, str] = field(default_factory=dict)
    # The schema of each question asked as a form, by the ID of the
    # interrupt, to read its answer with.
    agui_forms: Mapping[str, dict] = field(default_factory=dict)
    # The stretch of the Slack thread that run was given. None for questions
    # an earlier version of Welt asked, which do not carry it.
    agui_span: ThreadSpan | None = None


def initial_collection_state(
    interrupts: Sequence[Interrupt],
    *,
    agui_thread_id: str,
    agui_messages: tuple[dict, ...] = (),
    agui_span: ThreadSpan | None = None,
) -> CollectionState:
    """
    Build the collection state for a freshly posted button message.

    Args:
        interrupts (Sequence[Interrupt]): The interrupts of one stop.
        agui_thread_id (str): The AG-UI thread they were asked on.
        agui_messages (tuple[dict, ...]): The messages held from that run.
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
            interrupt.id: interrupt.form_schema
            for interrupt in interrupts
            if interrupt.form_schema is not None
        },
        agui_span=agui_span,
    )


def build_agui_answers(state: CollectionState) -> dict[str, object]:
    """
    Build the payload each AG-UI question is resumed with.

    Args:
        state (CollectionState): The collection state, fully answered.

    Returns:
        dict[str, object]: The payload per interrupt id, in pending order. A
            button's value is the payload itself, a typed answer goes into
            the field its question takes, and a form's fields make up what
            its schema asks for; a cancelled question has `CANCELLED` instead.
    """
    payloads: dict[str, object] = {}
    for interrupt_id in state.pending:
        answer = state.answers[interrupt_id]
        if answer.source == "cancel":
            payloads[interrupt_id] = CANCELLED
            continue
        if answer.source == "form" and isinstance(answer.value, dict):
            payloads[interrupt_id] = build_form_payload(
                state.agui_forms[interrupt_id], answer.value
            )
            continue
        answer_field = state.agui_answer_fields.get(interrupt_id)
        typed_into_field = answer.source == "input" and answer_field is not None
        payloads[interrupt_id] = (
            {answer_field: answer.value} if typed_into_field else answer.value
        )
    return payloads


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


def open_calls(messages: Sequence[dict]) -> tuple[dict, ...]:
    """
    Keep only the tool calls that have no result, and the messages they are in.

    Args:
        messages (Sequence[dict]): AG-UI messages.

    Returns:
        tuple[dict, ...]: The assistant messages with such calls, holding
            those calls alone.
    """
    answered = {
        message["toolCallId"] for message in messages if message["role"] == "tool"
    }
    kept = []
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
            **({"agui_forms": dict(state.agui_forms)} if state.agui_forms else {}),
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
    if not isinstance(message, dict):
        return None
    metadata = message.get("metadata")
    if not isinstance(metadata, dict):
        return None
    if metadata.get("event_type") != METADATA_EVENT_TYPE:
        return None
    state = metadata.get("event_payload")
    if not isinstance(state, dict):
        return None
    pending = state.get("pending")
    answers = state.get("answers")
    agui_thread_id = state.get("agui_thread_id")
    if not isinstance(pending, list) or not pending:
        return None
    if not isinstance(agui_thread_id, str) or not agui_thread_id:
        return None
    pending_ids = tuple(
        interrupt_id
        for interrupt_id in pending
        if isinstance(interrupt_id, str) and interrupt_id
    )
    if len(pending_ids) != len(pending):
        return None
    if not isinstance(answers, dict):
        return None
    span = state.get("agui_span")
    return CollectionState(
        pending=pending_ids,
        answers=_parsed_answers(answers),
        agui_thread_id=agui_thread_id,
        agui_messages=tuple(state.get("agui_messages", ())),
        agui_messages_key=state.get("agui_messages_key"),
        agui_answer_fields=state.get("agui_answer_fields", {}),
        agui_forms=state.get("agui_forms", {}),
        agui_span=None if span is None else ThreadSpan(**span),
    )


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
        source = answer.get("source")
        user = answer.get("user")
        if "value" not in answer or source not in ANSWER_SOURCES:
            continue
        if not isinstance(user, str):
            continue
        parsed[interrupt_id] = Answer(value=answer["value"], source=source, user=user)
    return parsed


def record_answer(
    state: CollectionState,
    *,
    interrupt_id: str,
    value: object,
    source: str,
    user_id: str,
) -> CollectionState | None:
    """
    Record one button press into a collection state.

    A repeated press for the same interrupt overwrites the earlier answer;
    near-simultaneous presses can still lose one update, which the presser
    recovers by pressing again (accepted, documented).

    Args:
        state (CollectionState): The current collection state.
        interrupt_id (str): The interrupt the pressed button belongs to.
        value (object): The answer the press submitted — the option's
            declared value, or the typed text.
        source (str): The widget the answer came from, one of
            `ANSWER_SOURCES`.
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


def _asked_form(state: CollectionState, interrupt_id: str) -> tuple[str, Form] | None:
    """Find the form a question was asked with, and its form_id."""
    if interrupt_id not in state.pending:
        return None
    form = _form(state.agui_forms.get(interrupt_id))
    if form is None:
        return None
    return _form_id(state.pending.index(interrupt_id)), form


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
        form_field.kind == "date_time" for form_field in asked[1].fields
    )


def read_form_answer(
    state: CollectionState,
    *,
    interrupt_id: str,
    press_state: object,
    time_zone: str | None,
) -> dict | list[str] | None:
    """
    Read the answer of a question asked as a form, when Send is pressed.

    Args:
        state (CollectionState): The collection state.
        interrupt_id (str): The question whose Send was pressed.
        press_state (object): The press's `state`, which holds every
            field's current value.
        time_zone (str | None): The presser's time zone, for date-times.

    Returns:
        dict | list[str] | None: The fields that were filled; the problems
            that keep the answer from being sent, one sentence each; or
            None when the question was not asked as a form.
    """
    asked = _asked_form(state, interrupt_id)
    if asked is None:
        return None
    form_id, form = asked
    return read_form(form, form_id=form_id, state=press_state, time_zone=time_zone)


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
    return press.source == "form" and form_needs_time_zone(state, press.interrupt_id)


@dataclass(frozen=True)
class AnswerTooLong:
    """An answer the metadata has no room for while other questions are open."""


ANSWER_TOO_LONG = AnswerTooLong()


def take_answer(
    press: Press,
    state: CollectionState,
    *,
    user_id: str,
    press_state: object,
    time_zone: str | None,
) -> CollectionState | list[str] | AnswerTooLong | str:
    """
    Take the answer a press gives to its question.

    Args:
        press (Press): The press.
        state (CollectionState): The collection state.
        user_id (str): The presser's Slack user ID.
        press_state (object): The press's `state`, which holds every form
            field's current value.
        time_zone (str | None): The presser's time zone, for a press that
            `needs_time_zone`.

    Returns:
        CollectionState | list[str] | AnswerTooLong | str: The state with the
            answer recorded; the problems that keep a form from being sent,
            one sentence each; `ANSWER_TOO_LONG`; or what the press is when
            it answers nothing asked here, to follow "Ignoring" in the log.
    """
    value = press.choice
    if press.source == "form":
        read = read_form_answer(
            state,
            interrupt_id=press.interrupt_id,
            press_state=press_state,
            time_zone=time_zone,
        )
        if read is None:
            return "a Send for a question not asked as a form"
        if isinstance(read, list):
            return read
        value = read
    updated = record_answer(
        state,
        interrupt_id=press.interrupt_id,
        value=value,
        source=press.source,
        user_id=user_id,
    )
    if updated is None:
        return "a button press for an unknown interrupt"
    # The last answer goes straight to the agent, so it needs no room.
    if not is_fully_answered(updated) and not has_room_for_answers(updated):
        return ANSWER_TOO_LONG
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
    form_id, form = asked
    name = _escape_mrkdwn(presser_name)
    if not isinstance(answer, dict):
        receipt = f"Cancelled by {name}"
    else:
        described = describe_answer(form, answer)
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
    press: Press, state: CollectionState, *, presser_name: str, answer: object
) -> list:
    """
    Show in a button message what its pressed question was answered with.

    Args:
        press (Press): The press, with the message's current blocks.
        state (CollectionState): The collection state.
        presser_name (str): The answerer's display name.
        answer (object): The answer: for Send, the fields that were filled.

    Returns:
        list: The blocks with the question's widgets replaced by its receipt,
            or as they are when they do not hold the pressed widget.
    """
    if press.source in ("form", "cancel"):
        return replace_answered_form(
            press.blocks,
            state,
            interrupt_id=press.interrupt_id,
            presser_name=presser_name,
            answer=answer,
        )
    replaced = replace_answered_blocks(
        press.blocks,
        action_id=press.action_id,
        presser_name=presser_name,
        answer=answer,
    )
    return press.blocks if replaced is None else replaced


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


def append_context_notice(blocks: Sequence, text: str) -> list:
    """
    Add a notice to the end of the receipt line a stop ends with.

    Used for the resume-failure notice once every question is answered, so
    the last block is the receipt line of the last question — the same
    understated visual language, plain text so nothing in it parses as a
    mention. Joining that line rather than adding a block of its own keeps
    the count where it was: a stop may fill all the blocks one message
    holds, and answering it leaves the count unchanged.

    Args:
        blocks (Sequence): The message's current blocks.
        text (str): The notice text.

    Returns:
        list: The blocks with the notice at the end of the last one.
    """
    *rest, last = blocks
    notice = {"type": "plain_text", "text": text}
    return [*rest, {**last, "elements": [*last["elements"], notice]}]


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
