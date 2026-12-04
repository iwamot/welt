from __future__ import annotations

import base64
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


# --- parse_sse_data_line -----------------------------------------------------


def test_sse_line_ignores_non_data_lines():
    assert parse_sse_data_line(": keep-alive comment") is None
    assert parse_sse_data_line("") is None
    assert parse_sse_data_line("event: message") is None


def test_sse_line_ignores_empty_data_payload():
    assert parse_sse_data_line("data:") is None
    assert parse_sse_data_line("data:   ") is None


def test_sse_line_ignores_malformed_json():
    assert parse_sse_data_line("data: {not json") is None


def test_sse_line_ignores_non_object_json():
    assert parse_sse_data_line("data: 123") is None
    assert parse_sse_data_line('data: ["a", "b"]') is None


# --- parse_file_output -------------------------------------------------------


def test_file_event_with_missing_name_is_ignored():
    encoded = base64.b64encode(b"data").decode("ascii")

    assert parse_file_output({"bytes": encoded}) is None
    assert parse_file_output({"name": "", "bytes": encoded}) is None
    assert parse_file_output({"name": 1, "bytes": encoded}) is None


def test_file_event_with_missing_or_malformed_bytes_is_ignored():
    assert parse_file_output({"name": "image.png"}) is None
    assert parse_file_output({"name": "image.png", "bytes": b"raw"}) is None
    assert parse_file_output({"name": "image.png", "bytes": "not base64!"}) is None


def test_file_event_carrying_no_bytes_reaches_the_renderer_empty():
    # cobito's ReplyRenderer skips it with a warning, since Slack refuses an
    # empty upload.
    assert parse_file_output({"name": "empty.txt", "bytes": ""}) == FileOutput(
        name="empty.txt", data=b""
    )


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
