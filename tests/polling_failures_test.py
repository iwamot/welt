"""What starting to answer a queue gives when Slack does not say whose bot it is."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection

import boto3
from cobito import QueuedRequest, poll_queue
from footfault import Patch, Result, check, run
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import bolt_listeners
from app.env import load_env
from main import start_polling
from tests.reply_failures_test import ANY_SLACK_CALL, BOT, CHANNEL, TEAM, response

QUEUE_URL = "https://sqs.us-west-2.amazonaws.com/123456789012/welt.fifo"
REQUEST = QueuedRequest(channel=CHANNEL, prompt="Sum it up.")


def test_start_polling_raises_or_answers_as_the_bot_the_token_belongs_to():
    env = load_env({"SLACK_BOT_TOKEN": "xoxb-test"})
    queue = object()
    answered: list[dict[str, object]] = []

    def client(service: str, *, region_name: str) -> object:
        assert (service, region_name) == ("sqs", "us-west-2")
        return queue

    async def auth_test(_client: AsyncWebClient, **_: object) -> AsyncSlackResponse:
        said = response({"ok": True, "team_id": TEAM, "user_id": BOT})
        said.headers = {"x-oauth-scopes": "chat:write,files:read"}
        return said

    # The task runs up to its first wait before the event loop ends, so this
    # has its one request answered without waiting for anything.
    async def poll(
        sqs: object,
        url: str,
        _client: AsyncWebClient,
        answer: Callable[[QueuedRequest, str], Awaitable[None]],
    ) -> None:
        assert (sqs, url) == (queue, QUEUE_URL)
        await answer(REQUEST, "1700000001.000000")

    async def answer_queued_request(**kwargs: object) -> None:
        answered.append(kwargs)

    runs = run(
        start_polling,
        args=[env, AsyncWebClient("xoxb-test"), QUEUE_URL],
        patches=[
            Patch(boto3.client, fake=client),
            Patch(AsyncWebClient.auth_test, fake=auth_test, failures=ANY_SLACK_CALL),
            Patch(poll_queue, fake=poll),
            Patch(bolt_listeners.answer_queued_request, fake=answer_queued_request),
        ],
        reset=[answered],
    )
    assert next(runs).return_value is not None
    [given] = answered
    assert (given["request"], given["thread_ts"]) == (REQUEST, "1700000001.000000")
    assert (given["team_id"], given["bot_user_id"]) == (TEAM, BOT)
    scopes = given["bot_scopes"]
    assert isinstance(scopes, Collection)
    assert set(scopes) == {"chat:write", "files:read"}

    def a_failure_is_raised_and_nothing_is_polled(result: Result) -> None:
        assert [result.raised] == [failure.effect for failure in result.failures()]
        assert not result.calls(to=poll_queue)

    check(runs, a_failure_is_raised_and_nothing_is_polled)


async def test_nothing_is_polled_without_a_queue():
    env = load_env({"SLACK_BOT_TOKEN": "xoxb-test"})
    assert await start_polling(env, AsyncWebClient("xoxb-test"), None) is None
