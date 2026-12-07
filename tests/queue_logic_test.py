from __future__ import annotations

import pytest

from app.queue_logic import is_sqs_event


@pytest.mark.parametrize(
    "event, expected",
    [
        ({"Records": [{"eventSource": "aws:sqs", "body": "{}"}]}, True),
        # A Slack request through the Function URL, and Bolt's lazy run.
        ({"requestContext": {}, "body": "{}"}, False),
        ({"type": "event_callback", "lazy_function_name": "respond"}, False),
        # Records from another source, and no records at all.
        ({"Records": [{"eventSource": "aws:s3"}]}, False),
        ({"Records": []}, False),
    ],
)
def test_an_sqs_batch_is_told_from_slack_requests(event, expected):
    assert is_sqs_event(event) is expected
