"""What starting and stopping Welt leaves when one call fails.

Slack, its socket and the queue are fakes. A start that fails raises, so that
the container is started again. Once Welt is asked to stop, it ends without
raising whatever fails: the queue is read no more, and a half-streamed reply
is closed, unless Slack refused to.
"""

from __future__ import annotations

import asyncio
import logging
import signal
from collections.abc import Iterator

import aiohttp
import pytest
from cobito import SHUTDOWN_TEXT, RotatingChatStream
from footfault import Failure, Patch, Result, check, run
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler

import main
from tests.reply_failures_test import (
    ANY_SLACK_CALL,
    CHANNEL,
    PERSON,
    POST,
    TEAM,
    FakeSlack,
)

HALF = "It is half"
SOCKET_FAILURES = [
    Failure(aiohttp.ClientConnectionError("connection reset")),
    Failure(TimeoutError()),
]


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Welt's settings, with an agent on this machine."""
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    for name in ("AGENT_ARN", "AGENT_URL", "SQS_QUEUE_URL"):
        monkeypatch.delenv(name, raising=False)
    loggers = [logging.getLogger(name) for name in ("app", "cobito", "main")]
    levels = [logger.level for logger in loggers]
    yield
    for logger, level in zip(loggers, levels, strict=True):
        logger.setLevel(level)


@pytest.mark.usefixtures("configured")
@pytest.mark.parametrize("asked_by", [signal.SIGTERM, signal.SIGINT])
def test_a_failed_start_raises_and_a_stop_ends_what_is_in_flight(
    asked_by: signal.Signals,
):
    slack = FakeSlack()
    reading: list[asyncio.Task[None]] = []

    async def nothing(_: AsyncSocketModeHandler) -> None:
        pass

    async def read_the_queue(*_: object) -> asyncio.Task[None]:
        """The signal comes with the queue being read and a reply half-streamed."""

        async def read() -> None:
            await asyncio.Event().wait()

        reading.append(asyncio.create_task(read()))
        streamer = RotatingChatStream(
            slack,
            channel=CHANNEL,
            thread_ts=POST,
            recipient_team_id=TEAM,
            recipient_user_id=PERSON,
            buffer_size=1,
        )
        await streamer.append(markdown_text=HALF)
        signal.raise_signal(asked_by)
        return reading[0]

    starting = [
        Patch(
            AsyncSocketModeHandler.connect_async,
            fake=nothing,
            failures=SOCKET_FAILURES,
        ),
        Patch(main.start_polling, fake=read_the_queue, failures=ANY_SLACK_CALL),
    ]
    runs = run(
        main.main,
        patches=[
            *starting,
            Patch(
                AsyncSocketModeHandler.close_async,
                fake=nothing,
                failures=SOCKET_FAILURES,
            ),
            Patch(slack.chat_stopStream, failures=ANY_SLACK_CALL),
        ],
        reset=[slack, reading.clear],
    )

    def started(result: Result) -> bool:
        return not any(result.failed_calls(to=patch) for patch in starting)

    def a_failed_start_raises_why(result: Result) -> None:
        if not started(result):
            assert result.raised is result.failures()[0].effect

    def a_stop_raises_nothing(result: Result) -> None:
        if started(result):
            assert result.raised is None

    def a_stop_ends_the_reading_of_the_queue(result: Result) -> None:
        if started(result):
            assert [task.cancelled() for task in reading] == [True]

    def a_stop_closes_the_reply_with_a_note_unless_slack_refused(
        result: Result,
    ) -> None:
        if started(result) and not result.failed_calls(to=slack.chat_stopStream):
            assert not slack.open
            assert slack.text() == f"{HALF}\n\n{SHUTDOWN_TEXT}"

    happy = next(runs)
    a_stop_raises_nothing(happy)
    a_stop_ends_the_reading_of_the_queue(happy)
    a_stop_closes_the_reply_with_a_note_unless_slack_refused(happy)
    check(
        runs,
        a_failed_start_raises_why,
        a_stop_raises_nothing,
        a_stop_ends_the_reading_of_the_queue,
        a_stop_closes_the_reply_with_a_note_unless_slack_refused,
    )


def test_an_event_is_acknowledged_or_the_failure_comes_out():
    class Bolt:
        async def ack(self) -> None:
            pass

    bolt = Bolt()
    runs = run(
        main.just_ack,
        args=lambda: [bolt.ack],
        patches=[Patch(bolt.ack, failures=SOCKET_FAILURES)],
    )
    assert len(next(runs).calls()) == 1

    def the_failure_comes_out(result: Result) -> None:
        assert [result.raised] == [failure.effect for failure in result.failures()]

    check(runs, the_failure_comes_out)
