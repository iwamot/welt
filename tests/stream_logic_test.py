from __future__ import annotations

import base64
import json
from copy import deepcopy
from itertools import pairwise, product

from cobito import FileOutput

from app.stream_logic import (
    parse_file_output,
    parse_sse_data_line,
    split_lines,
)


def test_file_events_restore_the_original_name_and_every_byte():
    payloads = (
        b"\x89PNG\r\n\x1a\n",
        bytes(range(256)),
        b"\x00",
        b"\xff",
        b"abcde" * 101,
    )
    for name, data in product(
        ("image.png", "日本語.txt", "space and [brackets].bin"), payloads
    ):
        file = {"name": name, "bytes": base64.b64encode(data).decode("ascii")}
        before = deepcopy(file)
        assert parse_file_output(file) == FileOutput(name=name, data=data)
        assert file == before


def test_only_a_data_line_with_a_json_object_is_an_event():
    objects = ({}, {"type": "X"}, {"data": "data: 日本", "n": [1, None]})
    others = (123, "data", ["a", {"b": 1}], None, True)
    for value, spacing, ending in product(
        (*objects, *others), ("", " ", "   "), ("", "\n", "\r\n")
    ):
        for text in (json.dumps(value), json.dumps(value, ensure_ascii=False)):
            expected = value if isinstance(value, dict) else None
            assert parse_sse_data_line(f"data:{spacing}{text}{ending}") == expected
            # Neither a comment, another field, nor JSON alone is an event.
            for start in (":", ": ", "event: ", "id: ", "", "x data: "):
                assert parse_sse_data_line(f"{start}{text}{ending}") is None
        for broken in ("", "   ", "{not json", "{", "{'a': 1}", "{} {}"):
            assert parse_sse_data_line(f"data:{spacing}{broken}{ending}") is None


def test_a_file_event_without_a_name_or_base64_is_ignored():
    names = ("image.png", "日本語.txt", "", 1, None)
    contents = ("ZGF0YQ==", "", "not base64!", "ZGF0YQ", "ZGF0\nYQ==", b"raw", 1, None)
    decoded = {"ZGF0YQ==": b"data", "": b""}
    for name, content in product(names, contents):
        for file in (
            {"name": name, "bytes": content},
            # What is missing is as good as what is null.
            {
                key: value
                for key, value in (("name", name), ("bytes", content))
                if value is not None
            },
        ):
            result = parse_file_output(file)
            if isinstance(name, str) and name and content in decoded:
                # A file of no bytes is left to the renderer, which skips it.
                assert result == FileOutput(name=name, data=decoded[content])
            else:
                assert result is None


def _cut(data: bytes, points: tuple[int, ...]) -> list[bytes]:
    bounds = (0, *points, len(data))
    return [data[a:b] for a, b in pairwise(bounds)]


def _chunkings(data: bytes) -> list[list[bytes]]:
    """
    Ways to cut `data` into chunks, each also with empty reads around them.

    Every way for a short stream; for a longer one, every chunk size and
    every cut at one or two points.
    """
    inner = range(1, len(data))
    if len(data) <= 8:
        cut_sets: list[tuple[int, ...]] = [
            tuple(i for i, cut in zip(inner, cuts, strict=True) if cut)
            for cuts in product((False, True), repeat=len(inner))
        ]
    else:
        cut_sets = [
            *((point,) for point in inner),
            *((a, b) for a in inner for b in inner if a < b),
            *(tuple(range(size, len(data), size)) for size in inner),
        ]
    chunkings = []
    for points in cut_sets:
        chunks = _cut(data, points)
        chunkings.append(chunks)
        chunkings.append([b"", *[part for chunk in chunks for part in (chunk, b"")]])
    return chunkings


def test_lines_are_the_same_wherever_the_reads_cut_the_stream():
    streams = (
        b"",
        b"\n",
        b"\n\n",
        b"a",
        b"a\n",
        b"a\nb",
        b"\nab\n\n",
        'data: {"data":"日本"}\n\n'.encode(),
        b"data: {}\r\n\r\n",
    )
    for data in streams:
        expected = data.split(b"\n")
        if expected[-1] == b"":
            expected.pop()
        for chunks in _chunkings(data):
            original = list(chunks)
            assert list(split_lines(chunks)) == expected, (data, chunks)
            assert chunks == original
