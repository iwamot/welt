"""I/O for the paused runs that do not fit a Slack message's metadata.

Welt keeps no state of its own, so what an AG-UI run stopped on travels in the
metadata of its question's message (see `interrupt_logic`). Slack keeps little
there, and a long email or a source file to approve is more. With
PAUSED_RUN_BUCKET set, such a run goes to that S3 bucket and the metadata says
where. Welt deletes nothing: the bucket's lifecycle rule does, which is what
removes the runs nobody answers too.
"""

from __future__ import annotations

import asyncio
import json
from functools import cache
from uuid import uuid4

import boto3

# The one prefix Welt reads and writes, for its permissions to name.
KEY_PREFIX = "paused-runs/"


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
    key = f"{KEY_PREFIX}{uuid4()}.json"
    await asyncio.to_thread(
        _client().put_object,
        Bucket=bucket,
        Key=key,
        Body=json.dumps(messages).encode("utf-8"),
        ContentType="application/json",
    )
    return key


async def load_messages(bucket: str, key: str) -> tuple[dict, ...]:
    """
    Read back the messages held from a paused run.

    Args:
        bucket (str): The bucket.
        key (str): The key `store_messages` gave.

    Returns:
        tuple[dict, ...]: The messages.
    """

    def get() -> bytes:
        return _client().get_object(Bucket=bucket, Key=key)["Body"].read()

    return tuple(json.loads(await asyncio.to_thread(get)))
