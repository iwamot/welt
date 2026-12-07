"""Pure logic for the requests Welt takes from an Amazon SQS queue."""

from __future__ import annotations

from collections.abc import Mapping


def is_sqs_event(event: Mapping[str, object]) -> bool:
    """
    Tell whether a Lambda event is a batch of SQS messages.

    Args:
        event (Mapping[str, object]): The Lambda event.

    Returns:
        bool: True for an SQS trigger's event; False for anything else, such
            as a Slack request or Bolt's lazy-listener run.
    """
    records = event.get("Records")
    return (
        isinstance(records, list)
        and bool(records)
        and records[0].get("eventSource") == "aws:sqs"
    )
