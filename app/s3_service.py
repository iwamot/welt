"""What is kept in Amazon S3: copies of Slack files, and paused runs.

Welt keeps no state of its own, so what an AG-UI run stopped on travels in the
metadata of its question's message (see `interrupt_logic`). Slack keeps little
there, and a long email or a source file to approve is more. With
PAUSED_RUN_BUCKET set, such a run goes to that bucket, and the metadata says
where.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from functools import cache

import boto3
from cobito import S3Client, S3FileCache, S3PausedRuns, s3_file_cache

from app.interrupt_logic import RunInBucket, read_held_messages
from app.s3_logic import file_cache_place
from app.stream_logic import AguiMessage


@cache
def _client() -> S3Client:
    """Get the S3 client, one for the whole process."""
    return boto3.client("s3")


def open_file_cache(
    bucket: str | None, team_id: str | None
) -> AbstractAsyncContextManager[S3FileCache | None]:
    """
    Use FILE_BUCKET for a reply's files, when it is set.

    Args:
        bucket (str | None): FILE_BUCKET.
        team_id (str | None): The workspace, which every key starts with;
            without one, files are downloaded each time.

    Returns:
        AbstractAsyncContextManager[S3FileCache | None]: Gives the cache, or
            None to download each time.
    """
    place = file_cache_place(bucket, team_id)
    if place is None:
        return nullcontext()
    return s3_file_cache(_client(), bucket=place.bucket, team_id=place.team_id)


async def store_messages(bucket: str, messages: Sequence[AguiMessage]) -> str:
    """
    Keep the messages held from a paused run.

    Args:
        bucket (str): The bucket.
        messages (Sequence[AguiMessage]): The messages.

    Returns:
        str: The key they are kept under.
    """
    return await S3PausedRuns(_client(), bucket=bucket).store(list(messages))


async def load_messages(run: RunInBucket) -> tuple[AguiMessage, ...]:
    """
    Read back the messages held from a paused run.

    Args:
        run (RunInBucket): Where they are.

    Returns:
        tuple[AguiMessage, ...]: The messages.

    Raises:
        ValueError: If what is kept there cannot be read as messages.
    """
    messages = read_held_messages(
        await S3PausedRuns(_client(), bucket=run.bucket).load(run.key)
    )
    if isinstance(messages, ValueError):
        raise messages
    return messages
