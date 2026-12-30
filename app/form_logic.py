"""Pure logic for the form an AG-UI question's `responseSchema` is asked with.

cobito asks an object of fields as a form in a Slack message. This turns what
else an agent may ask for into one, and what the form was sent with back into
what the schema asks for.
"""

from __future__ import annotations

from dataclasses import dataclass

from cobito import Form, parse_form

from app.json_logic import entries_in, fields_in

# The field of a form that asks for one value rather than an object of them,
# which is also its label where the schema has no title.
_VALUE_FIELD = "Answer"


@dataclass(frozen=True)
class QuestionForm:
    """A question asked as a form: what the agent asked for, and the form."""

    # The question's `responseSchema`, which the answer is built for.
    schema: dict
    form: Form


def read_question_form(schema: object) -> QuestionForm | str:
    """
    Read a schema as a question to ask with a form.

    Args:
        schema (object): The question's `responseSchema`.

    Returns:
        QuestionForm | str: The question; or why it cannot be asked, to follow
            "since".
    """
    if not isinstance(schema, dict):
        return "it is not a schema"
    form = parse_form_schema(schema)
    return str(form) if isinstance(form, ValueError) else QuestionForm(schema, form)


def parse_form_schema(schema: dict) -> Form | ValueError:
    """
    Read a question's schema as the form it is asked with.

    A form is an object of fields and knows no null, so a value that is not an
    object is asked as the only field of one, and a value that may be null as
    a field that may be left empty. `build_form_payload` turns the fields back
    into what the schema asks for.

    Args:
        schema (dict): The question's `responseSchema`.

    Returns:
        Form | ValueError: The form; or why it cannot be asked in a message, as
            an error returned rather than raised.
    """
    if schema.get("type") != "object":
        if not _checks_choices(schema):
            return ValueError("its choices cannot be offered in a form")
        schema = {
            "type": "object",
            "properties": {_VALUE_FIELD: schema},
            "required": [_VALUE_FIELD],
        }
    properties = fields_in(schema, "properties")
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
                for name in entries_in(schema, "required")
                if isinstance(name, str) and fillable.get(name) is None
            ],
        }
    )


def _without_null(schema: object) -> dict | None:
    """
    Read the schema of a value that may be null as the value's own.

    Args:
        schema (object): The schema: `anyOf` it and null, as Pydantic writes
            `X | None`, or with `"null"` as a second type.

    Returns:
        dict | None: The value's schema; None when it may not be null, or a
            field could not hold the answer to it.
    """
    if not isinstance(schema, dict):
        return None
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
        for name, spec in fields_in(schema, "properties").items()
        if name not in fields and _without_null(spec) is not None
    }
    return {**fields, **empty}
