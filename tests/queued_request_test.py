"""What a request from outside Slack is answered with.

A request reaches Welt from a queue, and nobody Slack verified sent it, so
its answer runs as nobody: the agent is told no one's identity, though a
person wrote in the thread before. The same thread answered for that person
names them, so the request is what keeps them out.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from cobito import DisplayNames, QueuedRequest
from cobito._stream import _open_streams

from app import agent_service, bolt_listeners
from app.agent_logic import build_runtime_user_id
from app.bolt_listeners import answer_in_thread, answer_queued_request
from app.env import load_env
from tests.reply_failures_test import (
    AGENT_ARN,
    BOT,
    FINISHED,
    PERSON,
    POST,
    RUN,
    TEAM,
    Agent,
    FakeSlack,
    sse,
    text_message,
)

CHANNEL = "C0AAA0001"
PROMPT = "Summarize today's alerts."


@pytest.mark.parametrize("asker", ["the person", "a request"])
def test_a_request_is_answered_as_no_one(asker: str, monkeypatch: pytest.MonkeyPatch):
    env = load_env({"AGENT_ARN": AGENT_ARN, "SLACK_BOT_TOKEN": "xoxb-test"})
    agent_service.init_client(region_name="us-west-2")
    monkeypatch.setattr(bolt_listeners, "_names", DisplayNames())
    slack = FakeSlack()
    agent = Agent()
    agent.lines = sse(
        {"type": "RUN_STARTED", **RUN},
        *text_message("m1", "Two alerts fired."),
        FINISHED,
    )
    asked: list[dict[str, object]] = []

    def invoke(**kwargs: object) -> dict[str, object]:
        asked.append(kwargs)
        return agent.invoke(**kwargs)

    monkeypatch.setattr(agent_service._get_client(), "invoke_agent_runtime", invoke)

    async def read_replies() -> list[dict]:
        response = await slack.conversations_replies(channel=CHANNEL, ts=POST)
        messages = response["messages"]
        assert isinstance(messages, list)
        return messages

    async def answer() -> None:
        if asker == "the person":
            await answer_in_thread(
                env=env,
                client=slack,
                channel_id=CHANNEL,
                team_id=TEAM,
                bot_user_id=BOT,
                bot_token=env.slack_bot_token,
                bot_scopes=[],
                recipient_user_id=PERSON,
                runtime_user_id=PERSON,
                reply_thread_ts=POST,
                waiting_ts=POST,
                read_replies=read_replies,
            )
        else:
            await answer_queued_request(
                env=env,
                client=slack,
                request=QueuedRequest(channel=CHANNEL, prompt=PROMPT, thread_ts=POST),
                thread_ts=POST,
                team_id=TEAM,
                bot_user_id=BOT,
                bot_scopes=[],
            )

    asyncio.run(answer())
    assert not _open_streams
    assert slack.text() == "Two alerts fired."
    [kwargs] = asked
    if asker == "the person":
        named = build_runtime_user_id(team_id=TEAM, user_id=PERSON)
        assert kwargs.get("runtimeUserId") == named
        return
    assert "runtimeUserId" not in kwargs
    payload = kwargs.get("payload")
    assert isinstance(payload, bytes)
    # The request is the turn's last words, and nobody's.
    last = json.loads(payload)["messages"][-1]
    assert (last["role"], last["content"]) == ("user", PROMPT)
