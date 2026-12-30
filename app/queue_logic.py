"""Pure logic for the requests Welt takes from an Amazon SQS queue."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from cobito import QueuedRequest

from app.json_logic import entries_in, text_in


@dataclass(frozen=True)
class QueuedRecord:
    """A message of an SQS trigger's batch."""

    message_id: str
    body: str


def read_queued_records(
    event: Mapping[str, object],
) -> list[QueuedRecord] | ValueError | None:
    """
    Read a Lambda event as a batch of SQS messages.

    Args:
        event (Mapping[str, object]): The Lambda event.

    Returns:
        list[QueuedRecord] | ValueError | None: The messages, in order; an
            error, returned rather than raised, when one of them cannot be
            read; None for anything but an SQS trigger's event, such as a
            Slack request or Bolt's lazy-listener run.
    """
    records = entries_in(event, "Records")
    if not records or text_in(records[0], "eventSource") != "aws:sqs":
        return None
    read: list[QueuedRecord] = []
    for record in records:
        message_id, body = text_in(record, "messageId"), text_in(record, "body")
        if message_id is None or body is None:
            return ValueError("The queue's trigger sent a message without its content")
        read.append(QueuedRecord(message_id, body))
    return read


def report_undelivered(records: Sequence[QueuedRecord], *, opened: int) -> dict:
    """
    Tell an SQS trigger which messages of its batch to deliver again.

    Args:
        records (Sequence[QueuedRecord]): The batch's messages, in order.
        opened (int): How many of them, from the first, had their answers
            opened.

    Returns:
        dict: The `batchItemFailures` response.
    """
    return {
        "batchItemFailures": [
            {"itemIdentifier": record.message_id} for record in records[opened:]
        ]
    }


def is_prompt_shown(request: QueuedRequest) -> bool:
    """
    Tell whether a request's thread shows the prompt it is answered to.

    Args:
        request (QueuedRequest): The request.

    Returns:
        bool: True when the prompt itself opens the thread, False when the
            request gave another text to open it with.
    """
    return not request.slack_message
