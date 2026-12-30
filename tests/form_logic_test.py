from __future__ import annotations

import pytest
from cobito import Form, FormChoice, FormField

from app.form_logic import (
    QuestionForm,
    _checks_choices,
    _without_null,
    build_form_payload,
    parse_form_schema,
    read_question_form,
)

NULL = {"type": "null"}
SIZES = (FormChoice(value="S", label="S"), FormChoice(value="L", label="L"))


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        # An object has a field for each property.
        (
            {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "title": "Name"},
                    "size": {"type": "number"},
                    "ok": {"type": "boolean", "title": "OK"},
                },
                "required": ["name", "size"],
            },
            Form(
                (
                    FormField(name="name", title="Name", kind="text", required=True),
                    FormField(name="size", title="size", kind="number", required=True),
                    FormField(name="ok", title="OK", kind="boolean", required=False),
                )
            ),
        ),
        (
            {
                "type": "object",
                "properties": {"at": {"type": "string", "format": "date-time"}},
            },
            Form((FormField(name="at", title="at", kind="date_time", required=False),)),
        ),
        # What may be null may be left empty, though it is required.
        (
            {
                "type": "object",
                "properties": {
                    "a": {"anyOf": [{"type": "integer"}, NULL], "title": "A"},
                    "b": {"type": ["null", "string"]},
                },
                "required": ["a", "b"],
            },
            Form(
                (
                    FormField(name="a", title="A", kind="integer", required=False),
                    FormField(name="b", title="b", kind="text", required=False),
                )
            ),
        ),
        # Any other schema is asked as the only field.
        (
            {"type": "string"},
            Form(
                (FormField(name="Answer", title="Answer", kind="text", required=True),)
            ),
        ),
        (
            {"type": "string", "maxLength": 5, "title": "Code"},
            Form(
                (
                    FormField(
                        name="Answer",
                        title="Code",
                        kind="text",
                        required=True,
                        max_length=5,
                    ),
                )
            ),
        ),
        (
            {"type": "string", "format": "date"},
            Form(
                (FormField(name="Answer", title="Answer", kind="date", required=True),)
            ),
        ),
        (
            {"type": "string", "enum": ["S", "L"]},
            Form(
                (
                    FormField(
                        name="Answer",
                        title="Answer",
                        kind="choice",
                        required=True,
                        choices=SIZES,
                    ),
                )
            ),
        ),
        (
            {"type": "integer", "minimum": 1},
            Form(
                (
                    FormField(
                        name="Answer",
                        title="Answer",
                        kind="integer",
                        required=True,
                        minimum=1,
                    ),
                )
            ),
        ),
        (
            {"type": "number"},
            Form(
                (
                    FormField(
                        name="Answer", title="Answer", kind="number", required=True
                    ),
                )
            ),
        ),
        (
            {"type": "boolean"},
            Form(
                (
                    FormField(
                        name="Answer", title="Answer", kind="boolean", required=True
                    ),
                )
            ),
        ),
        (
            {"type": "array", "items": {"enum": ["S", "L"]}},
            Form(
                (
                    FormField(
                        name="Answer",
                        title="Answer",
                        kind="choices",
                        required=True,
                        choices=SIZES,
                    ),
                )
            ),
        ),
        (
            {"anyOf": [NULL, {"type": "number"}], "title": "Size"},
            Form(
                (FormField(name="Answer", title="Size", kind="number", required=False),)
            ),
        ),
        (
            {"type": ["boolean", "null"]},
            Form(
                (
                    FormField(
                        name="Answer", title="Answer", kind="boolean", required=False
                    ),
                )
            ),
        ),
        # Names that are no text, or no list of names, require nothing.
        (
            {
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "required": [None, 7, []],
            },
            Form((FormField(name="a", title="a", kind="text", required=False),)),
        ),
        (
            {
                "type": "object",
                "properties": {"a": {"type": "string"}},
                "required": "a",
            },
            Form((FormField(name="a", title="a", kind="text", required=False),)),
        ),
    ],
)
def test_parse_form_schema(schema: dict, expected: Form):
    assert parse_form_schema(schema) == expected


@pytest.mark.parametrize(
    ("schema", "message"),
    [
        # A form offers only strings to choose from.
        (
            {"type": "integer", "enum": [1, 2]},
            "its choices cannot be offered in a form",
        ),
        (
            {"type": "number", "const": 1.5},
            "its choices cannot be offered in a form",
        ),
        ({"enum": [1, "a"]}, "its choices cannot be offered in a form"),
        (
            {"type": ["integer", "null"], "enum": [1, None]},
            "its choices cannot be offered in a form",
        ),
        ({}, "field 'Answer': its type None cannot be asked"),
        ({"type": "array"}, "field 'Answer': its items are not a schema"),
        ({"type": "object"}, "it asks for no fields"),
        ({"type": "object", "properties": {}}, "it asks for no fields"),
        ({"type": "object", "properties": []}, "it asks for no fields"),
        ({"type": "object", "properties": "name"}, "it asks for no fields"),
        (
            {"type": "object", "properties": {"name": None}},
            "field 'name': it is not a schema",
        ),
        (
            {"type": "object", "properties": {"name": []}},
            "field 'name': it is not a schema",
        ),
    ],
)
def test_parse_form_schema_refuses(schema: dict, message: str):
    refused = parse_form_schema(schema)

    assert isinstance(refused, ValueError)
    assert str(refused) == message


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        (
            {"type": "boolean"},
            QuestionForm(
                schema={"type": "boolean"},
                form=Form(
                    (
                        FormField(
                            name="Answer", title="Answer", kind="boolean", required=True
                        ),
                    )
                ),
            ),
        ),
        ({"type": "object"}, "it asks for no fields"),
        (None, "it is not a schema"),
        ("string", "it is not a schema"),
        ([], "it is not a schema"),
        (7, "it is not a schema"),
    ],
)
def test_read_question_form(schema: object, expected: QuestionForm | str):
    assert read_question_form(schema) == expected


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"anyOf": [{"type": "integer"}, NULL]}, {"type": "integer"}),
        ({"anyOf": [NULL, {"type": "integer"}]}, {"type": "integer"}),
        ({"type": ["integer", "null"]}, {"type": "integer"}),
        ({"type": ["null", "integer"]}, {"type": "integer"}),
        (
            {"anyOf": [{"type": "string", "enum": ["S", "L"]}, NULL]},
            {"type": "string", "enum": ["S", "L"]},
        ),
        # What is said beside the types is said of the value.
        (
            {"anyOf": [{"type": "string"}, NULL], "title": "Size", "default": None},
            {"type": "string", "title": "Size", "default": None},
        ),
        (
            {"type": ["string", "null"], "maxLength": 5, "title": "Size"},
            {"type": "string", "maxLength": 5, "title": "Size"},
        ),
        # It may not be null.
        ({"type": "integer"}, None),
        ({"anyOf": [{"type": "integer"}]}, None),
        ({"anyOf": [{"type": "string"}, {"type": "number"}]}, None),
        ({"type": ["string", "number"]}, None),
        ({}, None),
        # It may be more than one thing besides.
        ({"anyOf": [{"type": "string"}, {"type": "number"}, NULL]}, None),
        ({"type": ["string", "number", "null"]}, None),
        # A field would not hold the answer.
        ({"anyOf": [{"type": "integer", "enum": [1, 2]}, NULL]}, None),
        ({"anyOf": [{"enum": [1, "a"]}, NULL]}, None),
        ({"type": ["integer", "null"], "enum": [1, None]}, None),
        # What is no schema.
        ({"anyOf": [None, NULL]}, None),
        ({"anyOf": "null"}, None),
        (None, None),
        ([], None),
        ("null", None),
    ],
)
def test_without_null(schema: object, expected: dict | None):
    assert _without_null(schema) == expected


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "string", "enum": ["S", "L"]}, True),
        ({"type": "string", "const": "S"}, True),
        ({"type": "string"}, True),
        ({"type": "integer"}, True),
        # Its choices are not its own but its items'.
        ({"type": "array", "items": {"enum": ["a", "b"]}}, True),
        ({"type": "integer", "enum": [1, 2]}, False),
        ({"type": "number", "const": 1.5}, False),
        ({"enum": [1, "a"]}, False),
        ({}, True),
    ],
)
def test_checks_choices(schema: dict, expected: bool):
    assert _checks_choices(schema) is expected


OBJECT = {
    "type": "object",
    "properties": {
        "a": {"anyOf": [{"type": "integer"}, NULL]},
        "b": {"type": ["string", "null"]},
        "c": {"type": "boolean"},
    },
}


@pytest.mark.parametrize(
    ("schema", "fields", "expected"),
    [
        (
            OBJECT,
            {"a": 1, "b": "x", "c": False},
            {"a": 1, "b": "x", "c": False},
        ),
        # A field left empty is null where it may be, and left out elsewhere.
        (OBJECT, {}, {"a": None, "b": None}),
        (OBJECT, {"b": ""}, {"a": None, "b": ""}),
        (OBJECT, {"c": True}, {"a": None, "b": None, "c": True}),
        # The value of a schema that is not an object is sent as itself.
        ({"type": "integer"}, {"Answer": 0}, 0),
        ({"type": "string"}, {"Answer": "x"}, "x"),
        ({"type": ["integer", "null"]}, {}, None),
        # Properties that are no schemas.
        ({"type": "object"}, {"a": 1}, {"a": 1}),
        ({"type": "object", "properties": []}, {"a": 1}, {"a": 1}),
        ({"type": "object", "properties": {"b": None}}, {"a": 1}, {"a": 1}),
    ],
)
def test_build_form_payload(schema: dict, fields: dict, expected: object):
    assert build_form_payload(schema, fields) == expected
