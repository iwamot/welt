from __future__ import annotations

import pytest
from cobito import QueuedRequest

from app.queue_logic import (
    QueuedRecord,
    is_prompt_shown,
    read_queued_records,
    report_undelivered,
)


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (
            {
                "Records": [
                    {"eventSource": "aws:sqs", "messageId": "m-1", "body": "{}"},
                    {"eventSource": "aws:sqs", "messageId": "m-2", "body": "日本"},
                ]
            },
            [QueuedRecord("m-1", "{}"), QueuedRecord("m-2", "日本")],
        ),
        (
            {"Records": [{"eventSource": "aws:sqs", "messageId": "m-1", "body": ""}]},
            [QueuedRecord("m-1", "")],
        ),
        # A Slack request through the Function URL, and Bolt's lazy run.
        ({"requestContext": {}, "body": "{}"}, None),
        ({"type": "event_callback", "lazy_function_name": "respond"}, None),
        # The trigger of another service.
        ({"Records": [{"eventSource": "aws:s3"}]}, None),
        ({"Records": [{"EventSource": "aws:sns"}]}, None),
        # What says nothing of its source, or not in a batch.
        ({}, None),
        ({"eventSource": "aws:sqs"}, None),
        ({"Records": []}, None),
        ({"Records": [{}]}, None),
        ({"Records": [None]}, None),
        ({"Records": ["aws:sqs"]}, None),
        ({"Records": [{"eventSource": ["aws:sqs"]}]}, None),
        ({"Records": {}}, None),
        ({"Records": "aws:sqs"}, None),
        ({"Records": None}, None),
    ],
)
def test_read_queued_records(
    event: dict[str, object], expected: list[QueuedRecord] | None
):
    assert read_queued_records(event) == expected


@pytest.mark.parametrize(
    "event",
    [
        {"Records": [{"eventSource": "aws:sqs", "body": "{}"}]},
        {"Records": [{"eventSource": "aws:sqs", "messageId": 7, "body": "{}"}]},
        {"Records": [{"eventSource": "aws:sqs", "messageId": "m-1"}]},
        {"Records": [{"eventSource": "aws:sqs", "messageId": "m-1", "body": None}]},
        {"Records": [{"eventSource": "aws:sqs", "messageId": "m-1", "body": {}}]},
        # One message that cannot be read, after one that can.
        {
            "Records": [
                {"eventSource": "aws:sqs", "messageId": "m-1", "body": "{}"},
                {"eventSource": "aws:sqs", "messageId": "m-2"},
            ]
        },
        {
            "Records": [
                {"eventSource": "aws:sqs", "messageId": "m-1", "body": "{}"},
                None,
            ]
        },
    ],
)
def test_read_queued_records_refuses_what_it_cannot_read(event: dict[str, object]):
    refused = read_queued_records(event)

    assert isinstance(refused, ValueError)
    assert str(refused) == "The queue's trigger sent a message without its content"


@pytest.mark.parametrize(
    ("records", "opened", "expected"),
    [
        ([], 0, {"batchItemFailures": []}),
        (
            [QueuedRecord("m-1", "{}"), QueuedRecord("m-2", "{}")],
            0,
            {
                "batchItemFailures": [
                    {"itemIdentifier": "m-1"},
                    {"itemIdentifier": "m-2"},
                ]
            },
        ),
        (
            [QueuedRecord("m-1", "{}"), QueuedRecord("m-2", "{}")],
            1,
            {"batchItemFailures": [{"itemIdentifier": "m-2"}]},
        ),
        (
            [QueuedRecord("m-1", "{}"), QueuedRecord("m-2", "{}")],
            2,
            {"batchItemFailures": []},
        ),
    ],
)
def test_report_undelivered(records: list[QueuedRecord], opened: int, expected: dict):
    assert report_undelivered(records, opened=opened) == expected


@pytest.mark.parametrize(
    ("queued", "expected"),
    [
        (QueuedRequest(channel="C1", prompt="p"), True),
        (QueuedRequest(channel="C1", prompt="p", slack_message=""), True),
        # Another text opened the thread.
        (QueuedRequest(channel="C1", prompt="p", slack_message="Good morning"), False),
        (QueuedRequest(channel="C1", prompt="p", slack_message=" "), False),
    ],
)
def test_is_prompt_shown(queued: QueuedRequest, expected: bool):
    assert is_prompt_shown(queued) is expected
