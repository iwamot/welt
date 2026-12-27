"""What keeping a paused run in PAUSED_RUN_BUCKET, and reading it back, give
when the bucket fails. The bucket is the fake of `reply_failures_test`."""

from __future__ import annotations

import json

import pytest
from footfault import Patch, Result, check, run

from app import paused_run_service
from app.paused_run_service import load_messages, store_messages
from tests.reply_failures_test import S3_FAILURES, FakeS3

BUCKET = "runs"
MESSAGES = (
    {"id": "a-1", "role": "assistant", "toolCalls": [{"id": "c-1"}]},
    {"id": "r-1", "role": "tool", "toolCallId": "c-0", "content": "日本"},
)


@pytest.fixture
def s3(monkeypatch: pytest.MonkeyPatch) -> FakeS3:
    s3 = FakeS3()
    monkeypatch.setattr(paused_run_service, "_client", lambda: s3)
    return s3


def a_failure_is_raised(result: Result) -> None:
    assert [result.raised] == [failure.effect for failure in result.failures()]


def test_store_messages_gives_a_key_only_for_messages_that_are_kept(s3: FakeS3):
    runs = run(
        store_messages,
        args=[BUCKET, MESSAGES],
        patches=[Patch(s3.put_object, failures=S3_FAILURES)],
        reset=[s3],
    )
    key = next(runs).return_value
    assert json.loads(s3.objects[key]) == [*MESSAGES]
    check(runs, a_failure_is_raised)


def test_load_messages_gives_every_message_or_raises(s3: FakeS3):
    s3.objects["paused"] = json.dumps(MESSAGES).encode()
    runs = run(
        load_messages,
        args=[BUCKET, "paused"],
        patches=[Patch(s3.get_object, failures=S3_FAILURES)],
    )
    assert next(runs).return_value == MESSAGES
    check(runs, a_failure_is_raised)
