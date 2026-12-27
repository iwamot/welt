"""What answering an SQS trigger's batch leaves when a call fails on Lambda.

The function takes a batch as Lambda hands it over: two requests that follow
one another with a body that is no request between them. What it reports as
failed is delivered again, and so is the whole batch when it raises. Each run
fails one call to Slack, or one answer, at every position: once, or from then
on. A call to Slack that fails here has done nothing.

Whatever fails, no request is answered twice, none is answered before the one
sent ahead of it, and none is answered without its opening. The queue keeps
every request without an answer, and no other. An answer that fails has told
so in the thread, so its request is not delivered again.
"""

from __future__ import annotations

import json
from collections.abc import Collection

import aiohttp
from cobito import QueuedRequest
from footfault import Failure, Patch, Result, check, run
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
FAILED = "batchItemFailures"
REQUESTS = {"m-1": FIRST, "m-3": SECOND}
RECORDS = [{"messageId": m, "body": body} for m, body in BODIES.items()]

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


def the_queue_keeps_the_requests_without_an_answer(result: Result) -> None:
    if result.raised is None:
        left = [each["itemIdentifier"] for each in result.return_value[FAILED]]
        # What follows the first in the batch stays with it, in order.
        assert left == list(BODIES)[len(BODIES) - len(left) :]
    else:
        left = list(BODIES)
    unanswered = [FIRST, SECOND][len(asked(result)) :]
    assert [REQUESTS[m] for m in left if m in REQUESTS] == unanswered


def it_raises_only_when_slack_does_not_say_whose_bot_it_is(result: Result) -> None:
    unknown = bool(result.failed_calls(to=AsyncWebClient.auth_test))
    assert (result.raised is not None) == unknown


def test_a_failed_call_answers_each_request_once_in_order_or_leaves_it_queued():
    env = load_env({"AGENT_ARN": AGENT_ARN, "SLACK_BOT_TOKEN": "xoxb-test"})
    runs = run(
        _answer_queued_records,
        args=[env, RECORDS],
        patches=[
            Patch(AsyncWebClient.auth_test, fake=auth_test, failures=ANY_SLACK_CALL),
            Patch(AsyncWebClient.chat_postMessage, fake=post, failures=ANY_SLACK_CALL),
            Patch(
                bolt_listeners.answer_queued_request,
                fake=answer,
                failures=[ANSWER_FAILURE],
            ),
        ],
    )
    happy = next(runs)
    assert happy.return_value == {FAILED: []}
    assert asked(happy) == [FIRST, SECOND]
    for call in happy.calls(to=bolt_listeners.answer_queued_request):
        assert (call.kwargs["team_id"], call.kwargs["bot_user_id"]) == (TEAM, BOT)
        scopes = call.kwargs["bot_scopes"]
        assert isinstance(scopes, Collection)
        assert set(scopes) == {"chat:write"}
    check(
        runs,
        each_request_is_answered_once_and_the_first_before_the_second,
        no_request_is_answered_without_its_opening,
        the_queue_keeps_the_requests_without_an_answer,
        it_raises_only_when_slack_does_not_say_whose_bot_it_is,
    )
