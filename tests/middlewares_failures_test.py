"""What the middlewares give when the ones after them fail."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence

from footfault import Failure, Patch, run
from slack_bolt.request import BoltRequest
from slack_bolt.request.async_request import AsyncBoltRequest

from app.bolt_middlewares import before_authorize, before_authorize_http

EVENT = {"type": "message", "text": "hi"}
POST = {"type": "event_callback", "event": EVENT}
RETRIED: dict[str, Sequence[str]] = {"x-slack-retry-num": ["1"]}
FAILED = Failure(RuntimeError("the next middleware failed"))


class After:
    """What comes after the middleware, over each way in."""

    def __init__(self) -> None:
        self.reached = 0

    async def socket(self) -> None:
        self.reached += 1

    def http(self) -> None:
        self.reached += 1


def http_request(headers: dict[str, Sequence[str]]) -> BoltRequest:
    return BoltRequest(body=json.dumps(POST), headers=headers)


def socket_request(headers: dict[str, Sequence[str]]) -> AsyncBoltRequest:
    return AsyncBoltRequest(body=POST, headers=headers, mode="socket_mode")


def test_before_authorize_lets_a_post_through_once_and_raises_what_failed():
    after = After()
    for result in run(
        before_authorize,
        args=lambda: [socket_request({}), POST, EVENT, after.socket],
        patches=[Patch(after.socket, failures=[FAILED])],
        reset=[after],
    ):
        assert [result.raised] == ([f.effect for f in result.failures()] or [None])
        assert result.return_value is None
        assert len(result.calls()) == 1


def test_before_authorize_http_lets_a_post_through_once_and_raises_what_failed():
    after = After()
    for result in run(
        before_authorize_http,
        args=lambda: [http_request({}), POST, EVENT, after.http],
        patches=[Patch(after.http, failures=[FAILED])],
        reset=[after],
    ):
        assert [result.raised] == ([f.effect for f in result.failures()] or [None])
        assert result.return_value is None
        assert len(result.calls()) == 1


def test_a_post_delivered_again_is_answered_here():
    after = After()
    for answer in (
        asyncio.run(
            before_authorize(socket_request(RETRIED), POST, EVENT, after.socket)
        ),
        before_authorize_http(http_request(RETRIED), POST, EVENT, after.http),
    ):
        assert answer is not None
        assert (answer.status, answer.body) == (200, "")
    assert not after.reached
