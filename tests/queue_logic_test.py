from __future__ import annotations

import pytest

from app.queue_logic import is_sqs_event, queue_region, scopes_from_header


@pytest.mark.parametrize(
    "url, region",
    [
        (
            "https://sqs.ap-northeast-1.amazonaws.com/123456789012/requests.fifo",
            "ap-northeast-1",
        ),
        ("https://sqs.us-east-1.amazonaws.com/123456789012/q", "us-east-1"),
        ("https://sqs.cn-north-1.amazonaws.com.cn/123456789012/q.fifo", "cn-north-1"),
    ],
)
def test_the_region_is_read_from_the_queue_url(url, region):
    assert queue_region(url) == region


@pytest.mark.parametrize(
    "url",
    [
        "requests.fifo",
        "arn:aws:sqs:ap-northeast-1:123456789012:requests.fifo",
        "https://example.com/123456789012/requests.fifo",
    ],
)
def test_what_is_not_a_queue_url_is_refused(url):
    with pytest.raises(ValueError, match="SQS_QUEUE_URL"):
        queue_region(url)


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


@pytest.mark.parametrize(
    "header, scopes",
    [
        ("chat:write,files:read", ["chat:write", "files:read"]),
        ("chat:write, files:read", ["chat:write", "files:read"]),
        ("", []),
    ],
)
def test_scopes_are_read_from_the_header(header, scopes):
    assert scopes_from_header(header) == scopes
