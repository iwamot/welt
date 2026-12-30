from __future__ import annotations

import pytest

from app.json_logic import (
    _is_within_depth,
    entries_in,
    fields_in,
    read_json,
    text_in,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"a": {"b": ["c"]}, "": 1}', {"a": {"b": ["c"]}, "": 1}),
        ('[1, "a", null]', [1, "a", None]),
        ("{}", {}),
        ("[]", []),
        ('"日本"', "日本"),
        ('"\\u65e5\\u672c"', "日本"),
        # Half of a surrogate pair, which JSON may name.
        ('"\\ud800"', "\ud800"),
        ('""', ""),
        ("null", None),
        ("true", True),
        ("0", 0),
        ("-1.5", -1.5),
        ("1" + "0" * 400, 10**400),
        (' \r\n{\n  "a": 1\n}\n', {"a": 1}),
        (b'{"a": 1}', {"a": 1}),
        ('"日本"'.encode(), "日本"),
    ],
)
def test_read_json(text: str | bytes, expected: object):
    assert read_json(text) == expected


# As deep as it may be nested.
@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("[" * 200 + "1" + "]" * 200, list),
        ('{"a":' * 200 + "1" + "}" * 200, dict),
        ('[{"a":' * 100 + "1" + "}]" * 100, list),
    ],
)
def test_read_json_up_to_the_deepest(text: str, kind: type):
    assert type(read_json(text)) is kind


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "it is not JSON"),
        (" ", "it is not JSON"),
        ("{", "it is not JSON"),
        ("[1,]", "it is not JSON"),
        ("{'a': 1}", "it is not JSON"),
        ("nope", "it is not JSON"),
        # A byte order mark, and a number Python does not read.
        ("\ufeff{}", "it is not JSON"),
        ("9" * 5000, "it is not JSON"),
        (b"", "it is not JSON"),
        # Bytes that are no UTF-8, and those of half a character.
        (b"\xff\xfe\xff", "it is not JSON"),
        (b"\xe3\x81", "it is not JSON"),
        ("[" * 201 + "1" + "]" * 201, "its JSON is nested too deeply"),
        ('{"a":' * 201 + "1" + "}" * 201, "its JSON is nested too deeply"),
        ('[{"a":' * 101 + "1" + "}]" * 101, "its JSON is nested too deeply"),
    ],
)
def test_read_json_refuses(text: str | bytes, message: str):
    refused = read_json(text)

    assert isinstance(refused, ValueError)
    assert str(refused) == message


@pytest.mark.parametrize(
    "text",
    ["[" * 200_000 + "]" * 200_000, '{"a":' * 200_000 + "1" + "}" * 200_000],
)
def test_read_json_refuses_what_python_cannot_walk(text: str):
    assert isinstance(read_json(text), ValueError)


@pytest.mark.parametrize(
    ("value", "limit", "expected"),
    [
        (1, 0, True),
        ([], 0, True),
        ({}, 0, True),
        ([1], 0, False),
        ([1], 1, True),
        ({"a": 1}, 0, False),
        ({"a": 1}, 1, True),
        ([[]], 1, True),
        ([[1]], 1, False),
        ([[1]], 2, True),
        ({"a": [{"b": 1}]}, 2, False),
        ({"a": [{"b": 1}]}, 3, True),
        # The deepest of several counts.
        (["x", {"a": [1]}, {}], 2, False),
        (["x", {"a": [1]}, {}], 3, True),
        ({"a": 1, "b": {"c": 2}}, 1, False),
        # A text is one value.
        ("[[[]]]", 0, True),
    ],
)
def test_is_within_depth(value: object, limit: int, expected: bool):
    assert _is_within_depth(value, limit) is expected


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"key": "x", "other": 1}, "x"),
        ({"key": ""}, ""),
        ({"key": None}, None),
        ({"key": 7}, None),
        ({"key": True}, None),
        ({"key": ["x"]}, None),
        ({"key": {"key": "x"}}, None),
        ({"other": "x"}, None),
        ({}, None),
        (None, None),
        ("key", None),
        (["key"], None),
        (7, None),
    ],
)
def test_text_in(data: object, expected: str | None):
    assert text_in(data, "key") == expected


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"key": {"a": 1}, "other": {}}, {"a": 1}),
        ({"key": {}}, {}),
        ({"key": None}, {}),
        ({"key": "x"}, {}),
        ({"key": [{"a": 1}]}, {}),
        ({"other": {"a": 1}}, {}),
        ({}, {}),
        (None, {}),
        ("key", {}),
        (["key"], {}),
    ],
)
def test_fields_in(data: object, expected: dict):
    assert fields_in(data, "key") == expected


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        ({"key": [1, "a", None], "other": []}, [1, "a", None]),
        ({"key": []}, []),
        ({"key": None}, []),
        ({"key": "x"}, []),
        ({"key": {"a": 1}}, []),
        ({"other": [1]}, []),
        ({}, []),
        (None, []),
        ("key", []),
        (["key"], []),
    ],
)
def test_entries_in(data: object, expected: list):
    assert entries_in(data, "key") == expected
