"""What a post in a thread leaves when reading the thread's parent fails.

`respond_to_new_post` runs here for a post that does not mention the bot, as
people continue a thread: either one the bot started, or one among people.
Whether such a post is meant for the bot turns on the thread's parent post,
which Slack's conversations.history gives. Slack is the fake of
`reply_failures_test`, and each run fails that read in one of the ways it can
fail. The reply itself is `reply_failures_test`'s to check, so here it only
records what it was asked to answer.

A post the bot cannot tell is meant for it gets no answer and leaves nothing
in Slack: in a thread among people a note would be noise, and in the bot's
own thread a person can mention the bot to be answered.
"""

from __future__ import annotations

from collections.abc import Mapping

import pytest
from cobito import ParentMentions
from footfault import Patch, Result, check, run
from slack_bolt.context.async_context import AsyncBoltContext
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import bolt_listeners
from app.bolt_listeners import respond_to_new_post
from app.env import load_env
from tests.reply_failures_test import (
    ANY_SLACK_CALL,
    BOT,
    CHANNEL,
    PERSON,
    TEAM,
    FakeSlack,
    response,
)

PARENT = "1700000000.000100"
POST = "1700000000.000200"
# Who started the thread, and whether the bot answers what follows in it.
THREADS = {
    "the bot's": ({"user": BOT, "text": "It is half past nine."}, True),
    "among people": ({"user": PERSON, "text": "Lunch at noon?"}, False),
}


class ThreadSlack(FakeSlack):
    """Slack with the thread's parent post."""

    def __init__(self, parent: Mapping[str, str]) -> None:
        super().__init__()
        self.parent = parent

    async def conversations_history(self, **_: object) -> AsyncSlackResponse:
        post = {"type": "message", "ts": PARENT, **self.parent}
        return response({"ok": True, "messages": [post], "has_more": False})


@pytest.mark.parametrize("thread", THREADS)
def test_a_post_the_bot_cannot_tell_is_for_it_leaves_nothing(
    thread: str, monkeypatch: pytest.MonkeyPatch
):
    parent, bots = THREADS[thread]
    env = load_env({"SLACK_BOT_TOKEN": "xoxb-test"})
    slack = ThreadSlack(parent)
    context = AsyncBoltContext(
        {"channel_id": CHANNEL, "user_id": PERSON, "bot_user_id": BOT, "team_id": TEAM}
    )
    answered: list[tuple[object, ...]] = []

    async def answer(**kwargs: object) -> None:
        answered.append(
            (kwargs["reply_thread_ts"], kwargs["waiting_ts"], kwargs["runtime_user_id"])
        )

    def forget_the_thread() -> None:
        monkeypatch.setattr(bolt_listeners, "_parent_mentions", ParentMentions())

    payload = {
        "type": "message",
        "channel": CHANNEL,
        "user": PERSON,
        "text": "sounds good",
        "ts": POST,
        "thread_ts": PARENT,
    }
    runs = run(
        respond_to_new_post,
        kwargs={"env": env, "context": context, "payload": payload, "client": slack},
        patches=[
            Patch(slack.conversations_history, failures=ANY_SLACK_CALL),
            Patch(bolt_listeners.answer_in_thread, fake=answer),
        ],
        reset=[slack, answered, forget_the_thread],
    )
    next(runs)
    assert answered == ([(PARENT, POST, PERSON)] if bots else [])
    assert not slack.messages

    def it_is_not_answered(result: Result[None]) -> None:
        assert result.raised is None
        assert not answered

    def nothing_is_left_in_slack(result: Result[None]) -> None:
        assert not slack.messages
        assert not slack.reacted

    check(runs, it_is_not_answered, nothing_is_left_in_slack)
