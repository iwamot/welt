"""What answering an SQS trigger's batches leaves when a call fails on Lambda.

The function takes a batch as Lambda hands it over: two requests that follow
one another with a body that is no request between them. What it reports as
failed is delivered again, as the queue does, and a batch it fails as a whole
is delivered again whole. Each run fails one call to Slack, or one answer, at
every position: once, or from then on. A call to Slack that fails here has done
nothing.

Whatever fails, no request is answered twice, none is answered before the one
sent ahead of it, and none is answered without its opening. A failure that
passes costs no request its answer, and one that stays leaves every request
without an answer on the queue. An answer that fails has told so in the
thread, so its request is not delivered again.
"""

from __future__ import annotations

import json

import aiohttp
from cobito import QueuedRequest
from footfault import Failure, Patch, Result, check, run
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import bolt_listeners
from app.env import load_env
from lambda_function import _answer_queued_records
from tests.reply_failures_test import AGENT_ARN, BOT, CHANNEL, TEAM, slack_error

FIRST, SECOND = "Sum up today's sales.", "Compare them with yesterday's."
BODIES = {
    "m-1": json.dumps({"channel": CHANNEL, "prompt": FIRST}),
    "m-2": "not a request",
    "m-3": json.dumps({"channel": CHANNEL, "prompt": SECOND}),
}
REQUESTS = {"m-1": FIRST, "m-3": SECOND}
# How many times the queue delivers a message before it gives up.
DELIVERIES = 3

# How a Slack call fails: Slack answers with an error, the connection drops
# again after the SDK's one retry, or the call times out.
ANY_SLACK_CALL = [
    Failure(slack_error("internal_error")),
    Failure(aiohttp.ServerDisconnectedError),
    Failure(TimeoutError),
]
ANSWER_FAILURE = Failure(RuntimeError("the reply failed"))


def ok(data: dict[str, object]) -> AsyncSlackResponse:
    return AsyncSlackResponse(
        client=None,
        http_verb="POST",
        api_url="https://slack.com/api/",
        req_args={},
        data={"ok": True, **data},
        headers={"x-oauth-scopes": "chat:write"},
        status_code=200,
    )


async def auth_test(*_: object, **__: object) -> AsyncSlackResponse:
    return ok({"team_id": TEAM, "user_id": BOT})


async def post(*_: object, **__: object) -> AsyncSlackResponse:
    return ok({"ts": "1700000001.000000"})


async def answer(**_: object) -> None:
    pass


def opened(result: Result) -> list[object]:
    return [
        call.kwargs["markdown_text"]
        for call in result.calls(to=AsyncWebClient.chat_postMessage)
        if call.failure is None
    ]


def asked(result: Result) -> list[str]:
    requests = [
        call.kwargs["request"]
        for call in result.calls(to=bolt_listeners.answer_queued_request)
    ]
    return [r.prompt for r in requests if isinstance(r, QueuedRequest)]


def each_request_is_answered_once_and_the_first_before_the_second(
    result: Result,
) -> None:
    answered = asked(result)
    assert answered == [FIRST, SECOND][: len(answered)]


def no_request_is_answered_without_its_opening(result: Result) -> None:
    assert opened(result) == asked(result)


def a_request_is_on_the_queue_still_or_it_was_answered(result: Result) -> None:
    left = result.return_value
    assert [REQUESTS[m] for m in left if m in REQUESTS] == [FIRST, SECOND][
        len(asked(result)) :
    ]


def requests_stay_on_the_queue_just_when_slack_stays_down(result: Result) -> None:
    left = result.return_value
    *_, last = (
        call
        for call in result.calls()
        if call.function in (AsyncWebClient.auth_test, AsyncWebClient.chat_postMessage)
    )
    assert bool(left) == (last.failure is not None)


def test_a_failed_call_answers_each_request_once_in_order_or_leaves_it_queued():
    env = load_env({"AGENT_ARN": AGENT_ARN, "SLACK_BOT_TOKEN": "xoxb-test"})

    async def deliver() -> list[str]:
        waiting = list(BODIES)
        for _ in range(DELIVERIES):
            records = [{"messageId": m, "body": BODIES[m]} for m in waiting]
            try:
                report = await _answer_queued_records(env, records)
            except (SlackApiError, aiohttp.ClientError, TimeoutError):
                # Lambda delivers a batch the function failed again, whole.
                continue
            failed = {f["itemIdentifier"] for f in report["batchItemFailures"]}
            waiting = [m for m in waiting if m in failed]
            if not waiting:
                break
        return waiting

    runs = run(
        deliver,
        [
            Patch(AsyncWebClient.auth_test, fake=auth_test, failures=ANY_SLACK_CALL),
            Patch(AsyncWebClient.chat_postMessage, fake=post, failures=ANY_SLACK_CALL),
            Patch(
                bolt_listeners.answer_queued_request,
                fake=answer,
                failures=[ANSWER_FAILURE],
            ),
        ],
    )
    check(
        runs,
        each_request_is_answered_once_and_the_first_before_the_second,
        no_request_is_answered_without_its_opening,
        a_request_is_on_the_queue_still_or_it_was_answered,
        requests_stay_on_the_queue_just_when_slack_stays_down,
    )
