from __future__ import annotations

from copy import deepcopy
from itertools import product

from app.queue_logic import is_sqs_event


def test_only_a_batch_of_sqs_messages_is_one():
    sqs = {"eventSource": "aws:sqs", "body": "{}"}
    batches = {1: [sqs], 2: [sqs, sqs]}
    others = [
        None,
        [],
        {},
        "aws:sqs",
        [{"eventSource": "aws:s3"}],
        [{"EventSource": "aws:sns"}],
        [{}],
    ]
    # A Slack request through the Function URL, and Bolt's lazy run.
    rest = (
        {},
        {"requestContext": {}, "body": "{}"},
        {"type": "event_callback", "lazy_function_name": "respond"},
        {"eventSource": "aws:sqs"},
    )
    for around in rest:
        assert not is_sqs_event(around)
    for around, (records, expected) in product(
        rest,
        [
            *((batch, True) for batch in batches.values()),
            *((other, False) for other in others),
        ],
    ):
        event = {**around, "Records": records}
        before = deepcopy(event)
        assert is_sqs_event(event) is expected, event
        assert event == before
