"""What the modules that use a bucket give when no client for S3 can be made."""

from __future__ import annotations

from collections.abc import Callable

import boto3
import pytest
from botocore.exceptions import ProfileNotFound
from cobito import S3FileCache
from footfault import Failure, Patch, run

from app import file_cache_service, paused_run_service
from app.file_cache_service import open_file_cache
from tests.reply_failures_test import FakeS3

WRONG = Failure(ProfileNotFound(profile="welt"))


def client(service: str) -> FakeS3:
    assert service == "s3"
    return FakeS3()


MAKE_A_CLIENT = Patch(boto3.client, fake=client, failures=[WRONG])


@pytest.fixture(autouse=True)
def no_client_is_kept():
    yield
    file_cache_service._client.cache_clear()
    paused_run_service._client.cache_clear()


@pytest.mark.parametrize(
    "make, forget",
    [
        (file_cache_service._client, file_cache_service._client.cache_clear),
        (paused_run_service._client, paused_run_service._client.cache_clear),
    ],
    ids=["files", "paused runs"],
)
def test_client_is_for_s3_or_raises(
    make: Callable[[], object], forget: Callable[[], None]
):
    for result in run(make, patches=[MAKE_A_CLIENT], reset=[forget]):
        if result.failures():
            assert result.raised is WRONG.effect
        else:
            assert isinstance(result.return_value, FakeS3)


def test_open_file_cache_gives_a_cache_or_raises():
    for result in run(
        open_file_cache,
        args=["files", "T1"],
        patches=[MAKE_A_CLIENT],
        reset=[file_cache_service._client.cache_clear],
    ):
        if result.failures():
            assert result.raised is WRONG.effect
        else:
            assert isinstance(result.return_value, S3FileCache)


def test_there_is_no_file_cache_without_a_bucket_and_a_workspace():
    for bucket, team_id in ((None, "T1"), ("files", None), (None, None)):
        assert open_file_cache(bucket, team_id) is None
