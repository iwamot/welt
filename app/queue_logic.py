"""Pure logic for the requests Welt takes from an Amazon SQS queue."""

from __future__ import annotations

import re
from collections.abc import Mapping

# A queue URL names its region in the host:
# https://sqs.<region>.amazonaws.com/<account>/<queue>.
_QUEUE_URL = re.compile(r"https://sqs\.([a-z0-9-]+)\.amazonaws\.com(?:\.cn)?/")


def queue_region(queue_url: str) -> str:
    """
    Read the region an SQS queue URL is in.

    Args:
        queue_url (str): The queue's URL, as SQS gives it.

    Returns:
        str: The region, such as `ap-northeast-1`.

    Raises:
        ValueError: If the URL is not an SQS queue URL.
    """
    match = _QUEUE_URL.match(queue_url)
    if match is None:
        raise ValueError(
            f"SQS_QUEUE_URL must be an SQS queue URL "
            f"(https://sqs.<region>.amazonaws.com/...), got {queue_url!r}"
        )
    return match[1]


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


def scopes_from_header(header: str) -> list[str]:
    """
    Read the scopes Slack lists in a response's `x-oauth-scopes` header.

    Args:
        header (str): The header's value, comma-separated.

    Returns:
        list[str]: The scopes.
    """
    return [scope.strip() for scope in header.split(",") if scope.strip()]
