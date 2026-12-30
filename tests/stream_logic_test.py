from __future__ import annotations

import pytest
from cobito import FileOutput

from app.stream_logic import (
    UnreadableLineError,
    _is_tool_call,
    is_message,
    parse_file_output,
    read_sse_line,
    split_lines,
)

CALL = {"id": "c-1", "function": {"name": "search", "arguments": "{"}}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"id": "m-1", "role": "user"}, True),
        ({"id": "", "role": ""}, True),
        # What Welt does not read is the agent's own.
        ({"id": "m-1", "role": "user", "content": [1], "name": None}, True),
        ({"role": "user"}, False),
        ({"id": None, "role": "user"}, False),
        ({"id": 7, "role": "user"}, False),
        ({"id": "m-1"}, False),
        ({"id": "m-1", "role": None}, False),
        ({"id": "m-1", "role": 7}, False),
        # The call a tool message answers.
        ({"id": "m-1", "role": "tool", "toolCallId": "c-1"}, True),
        ({"id": "m-1", "role": "tool", "toolCallId": None}, False),
        ({"id": "m-1", "role": "tool", "toolCallId": 7}, False),
        # The calls of an assistant message.
        ({"id": "m-1", "role": "assistant", "toolCalls": None}, True),
        ({"id": "m-1", "role": "assistant", "toolCalls": []}, True),
        ({"id": "m-1", "role": "assistant", "toolCalls": [CALL, CALL]}, True),
        ({"id": "m-1", "role": "assistant", "toolCalls": [CALL, {}]}, False),
        ({"id": "m-1", "role": "assistant", "toolCalls": [None]}, False),
        ({"id": "m-1", "role": "assistant", "toolCalls": CALL}, False),
        ({"id": "m-1", "role": "assistant", "toolCalls": "c-1"}, False),
        ({}, False),
        ([], False),
        ("m-1", False),
        (None, False),
    ],
)
def test_is_message(value: object, expected: bool):
    assert is_message(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (CALL, True),
        (
            {
                "id": "c-1",
                "type": "function",
                "function": {"name": "", "arguments": "", "strict": True},
            },
            True,
        ),
        ({"function": {"name": "search", "arguments": "{}"}}, False),
        ({"id": 7, "function": {"name": "search", "arguments": "{}"}}, False),
        ({"id": "c-1"}, False),
        ({"id": "c-1", "function": None}, False),
        ({"id": "c-1", "function": "search"}, False),
        ({"id": "c-1", "function": {"arguments": "{}"}}, False),
        ({"id": "c-1", "function": {"name": None, "arguments": "{}"}}, False),
        ({"id": "c-1", "function": {"name": "search"}}, False),
        # Arguments that are not the text the model wrote.
        ({"id": "c-1", "function": {"name": "search", "arguments": {}}}, False),
        ({}, False),
        ([], False),
        ("c-1", False),
        (None, False),
    ],
)
def test_is_tool_call(value: object, expected: bool):
    assert _is_tool_call(value) is expected


@pytest.mark.parametrize(
    ("chunks", "expected"),
    [
        ([], []),
        ([b""], []),
        ([b"a\nb\n"], [b"a", b"b"]),
        # What follows the last newline is a line too.
        ([b"a\nb"], [b"a", b"b"]),
        ([b"a"], [b"a"]),
        ([b"\n"], [b""]),
        ([b"\nab\n\n"], [b"", b"ab", b""]),
        # A read ends mid-line, on a newline, or before one.
        ([b"a", b"b\nc", b"d\n"], [b"ab", b"cd"]),
        ([b"a\n", b"b\n"], [b"a", b"b"]),
        ([b"a", b"\n", b"b", b"\n"], [b"a", b"b"]),
        ([b"a", b"\nb"], [b"a", b"b"]),
        # A read gives nothing.
        ([b"", b"a", b"", b"b\n", b""], [b"ab"]),
        # A read ends in the middle of a character.
        (
            [b"data: \xe6", b"\x97\xa5\n\n"],
            [b"data: \xe6\x97\xa5", b""],
        ),
        # A carriage return is left on its line.
        ([b"data: {}\r", b"\n\r\n"], [b"data: {}\r", b"\r"]),
    ],
)
def test_split_lines(chunks: list[bytes], expected: list[bytes]):
    assert list(split_lines(chunks)) == expected


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (b'data: {"type": "X"}', {"type": "X"}),
        (b'data:{"type": "X"}', {"type": "X"}),
        (b'data:   {"type": "X"}\n', {"type": "X"}),
        (b'data: {"type": "X"}\r\n', {"type": "X"}),
        (b"data: {}\r", {}),
        (
            'data: {"a": "data: 日本", "n": [1, null]}'.encode(),
            {"a": "data: 日本", "n": [1, None]},
        ),
        (b'data: {"a": "\\u65e5\\u672c"}', {"a": "日本"}),
        # A character that is not in UTF-8.
        (b'data: {"a": "\xff"}', {"a": "\N{REPLACEMENT CHARACTER}"}),
        # A blank line says nothing.
        (b"", None),
        (b" \t", None),
        (b"\n", None),
        (b"\r\n", None),
        ("\N{IDEOGRAPHIC SPACE}\n".encode(), None),
    ],
)
def test_read_sse_line(line: bytes, expected: dict | None):
    assert read_sse_line(line) == expected


@pytest.mark.parametrize(
    ("line", "message"),
    [
        # What the Runtime SDK could not keep as JSON comes as a string.
        (b'data: "Event(1)"\n', 'data: "Event(1)"'),
        (b'data: ["a"]', 'data: ["a"]'),
        (b"data: 123", "data: 123"),
        (b"data: null", "data: null"),
        (b"data: true", "data: true"),
        (b"data:", "data:"),
        (b"data: {not json\r\n", "data: {not json"),
        (b"data: {'a': 1}", "data: {'a': 1}"),
        (b"data: {} {}", "data: {} {}"),
        (b'data: {"a": \xff}', 'data: {"a": \N{REPLACEMENT CHARACTER}}'),
        (b"\xff\xfe", "\N{REPLACEMENT CHARACTER}\N{REPLACEMENT CHARACTER}"),
        # Neither a comment, another field, nor JSON alone is an event.
        (b": ping", ": ping"),
        (b":{}", ":{}"),
        (b"event: {}", "event: {}"),
        (b"id: {}", "id: {}"),
        (b"{}", "{}"),
        (b"x data: {}", "x data: {}"),
        (
            b"data: " + b'{"a":' * 201 + b"1" + b"}" * 201,
            "data: " + '{"a":' * 201 + "1" + "}" * 201,
        ),
    ],
)
def test_read_sse_line_that_holds_no_event(line: bytes, message: str):
    read = read_sse_line(line)

    assert isinstance(read, UnreadableLineError)
    assert str(read) == message


@pytest.mark.parametrize(
    ("file", "expected"),
    [
        (
            {"name": "image.png", "bytes": "iVBORw0KGgo="},
            FileOutput(name="image.png", data=b"\x89PNG\r\n\x1a\n"),
        ),
        (
            {"name": "日本語 [1].bin", "bytes": "AP8="},
            FileOutput(name="日本語 [1].bin", data=b"\x00\xff"),
        ),
        # A file of no bytes is left to the renderer, which skips it.
        ({"name": "a.txt", "bytes": ""}, FileOutput(name="a.txt", data=b"")),
        ({"bytes": "ZGF0YQ=="}, None),
        ({"name": None, "bytes": "ZGF0YQ=="}, None),
        ({"name": "", "bytes": "ZGF0YQ=="}, None),
        ({"name": 1, "bytes": "ZGF0YQ=="}, None),
        ({"name": "a.txt"}, None),
        ({"name": "a.txt", "bytes": None}, None),
        ({"name": "a.txt", "bytes": 1}, None),
        ({"name": "a.txt", "bytes": b"ZGF0YQ=="}, None),
        # What is no base64: no padding, a line break, and other characters.
        ({"name": "a.txt", "bytes": "ZGF0YQ"}, None),
        ({"name": "a.txt", "bytes": "ZGF0\nYQ=="}, None),
        ({"name": "a.txt", "bytes": "not base64!"}, None),
        ({"name": "a.txt", "bytes": "日本"}, None),
        ({"name": "a.txt", "bytes": "\ud800"}, None),
        ({}, None),
    ],
)
def test_parse_file_output(file: dict, expected: FileOutput | None):
    assert parse_file_output(file) == expected
