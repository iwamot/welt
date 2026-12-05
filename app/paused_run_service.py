"""I/O for the paused runs that do not fit a Slack message's metadata.

Welt keeps no state of its own, so what an AG-UI run stopped on travels in the
metadata of its question's message (see `interrupt_logic`). Slack keeps little
there, and a long email or a source file to approve is more. With
PAUSED_RUN_BUCKET set, such a run goes to that S3 bucket through cobito's
`S3PausedRuns`, and the metadata says where.
"""

from __future__ import annotations

from functools import cache
from typing import cast

import boto3
from cobito import S3PausedRuns


@cache
def _client():
    return boto3.client("s3")


async def store_messages(bucket: str, messages: tuple[dict, ...]) -> str:
    """
    Keep the messages held from a paused run.

    Args:
        bucket (str): The bucket.
        messages (tuple[dict, ...]): The messages.

    Returns:
        str: The key they are kept under.
    """
    return await S3PausedRuns(_client(), bucket=bucket).store(list(messages))


async def load_messages(bucket: str, key: str) -> tuple[dict, ...]:
    """
    Read back the messages held from a paused run.

    Args:
        bucket (str): The bucket.
        key (str): The key `store_messages` gave.

    Returns:
        tuple[dict, ...]: The messages.
    """
    run = await S3PausedRuns(_client(), bucket=bucket).load(key)
    return tuple(cast("list[dict]", run))
