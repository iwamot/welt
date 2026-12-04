"""I/O for the copies of Slack files kept in FILE_BUCKET.

The cache itself is cobito's `S3FileCache`; this module gives it Welt's S3
client and the turn's workspace.
"""

from __future__ import annotations

from functools import cache

import boto3
from cobito import S3FileCache


@cache
def _client():
    return boto3.client("s3")


def open_file_cache(bucket: str | None, team_id: str | None) -> S3FileCache | None:
    """
    Use FILE_BUCKET for a turn's files, when it is set.

    Args:
        bucket (str | None): FILE_BUCKET.
        team_id (str | None): The workspace, which every key starts with;
            without one, files are downloaded each time.

    Returns:
        S3FileCache | None: The cache, or None to download each time.
    """
    if bucket is None or team_id is None:
        return None
    return S3FileCache(_client(), bucket=bucket, team_id=team_id)
