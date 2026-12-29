"""What answering a request from outside Slack leaves when a call fails.

`answer_queued_request` runs as it does once a request's opening is in the
thread, in which a person wrote before. Slack and the agent are the fakes of
`reply_failures_test`, and each run fails one of their calls, and then each
call that failure brings about.

Nobody Slack verified sent the request, so whatever fails, the agent is told
no one's identity, and hears the request as the last words of the
conversation. When the agent stops on a question, the request is held with it
only if its opening said something else, since the thread shows it otherwise.
The request is not delivered again once its opening is posted,
so an answer that returns has left the whole reply, or a note, in the thread.
"""

from __future__ import annotations

import json

import pytest
from cobito import QueuedRequest
from footfault import Result, check, run
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import agent_service
from app.bolt_listeners import answer_queued_request
from app.converse_logic import ThreadSpan
from app.env import load_env
from app.interrupt_logic import parse_collection_state
from tests.reply_failures_test import (
    AGENT_ARN,
    BOT,
    CHANNEL,
    FINISHED,
    NOTES,
    POST,
    QUESTION,
    RUN,
    TEAM,
    Agent,
    FakeS3,
    FakeSlack,
    just_started,
    patches,
    sse,
    text_message,
)

PROMPT = "Summarize today's alerts."
REPLY = "Two alerts fired."
CALLED = {
    "id": "a-1",
    "role": "assistant",
    "toolCalls": [
        {
            "id": "c-1",
            "type": "function",
            "function": {"name": "delete_file", "arguments": "{}"},
        }
    ],
}


class RequestAgent(Agent):
    """The agent, keeping the last message of each conversation it is sent."""

    def __init__(self) -> None:
        super().__init__()
        self.last: list[tuple[str, str]] = []

    def invoke(self, **kwargs: object) -> dict[str, object]:
        payload = kwargs["payload"]
        assert isinstance(payload, bytes)
        message = json.loads(payload)["messages"][-1]
        self.last.append((message["role"], message["content"]))
        self.lines = sse(
            {"type": "RUN_STARTED", **RUN},
            *text_message("m1", REPLY),
            {
                "type": "MESSAGES_SNAPSHOT",
                "messages": [*json.loads(payload)["messages"], CALLED],
            },
            {**FINISHED, "outcome": {"type": "interrupt", "interrupts": [QUESTION]}},
        )
        return super().invoke(**kwargs)


class AskedSlack(FakeSlack):
    """The thread, keeping what the questions posted in it carry."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: list[dict[str, object]] = []

    async def chat_postMessage(self, **kwargs: object) -> AsyncSlackResponse:
        if "metadata" in kwargs:
            self.asked.append(kwargs)
        return await super().chat_postMessage(**kwargs)


@pytest.mark.parametrize("slack_message", [None, "Today's alerts"])
def test_a_request_is_answered_as_no_one_or_leaves_a_note(slack_message: str | None):
    env = load_env({"AGENT_ARN": AGENT_ARN, "SLACK_BOT_TOKEN": "xoxb-test"})
    agent_service.init_client(region_name="us-west-2")
    slack = AskedSlack()
    agent = RequestAgent()

    runs = run(
        answer_queued_request,
        kwargs={
            "env": env,
            "client": slack,
            "request": QueuedRequest(
                channel=CHANNEL,
                prompt=PROMPT,
                slack_message=slack_message,
                thread_ts=POST,
            ),
            "thread_ts": POST,
            "team_id": TEAM,
            "bot_user_id": BOT,
            "bot_scopes": [],
        },
        patches=patches(slack, agent, FakeS3()),
        reset=[slack, agent, just_started],
    )
    next(runs)
    whole = slack.text()
    assert whole.startswith(REPLY)
    assert len(agent.requests) == 1
    state = parse_collection_state(slack.asked[0])
    assert state is not None
    assert state.agui_span == ThreadSpan(newest_ts=POST)
    held = [message.get("content") for message in state.agui_messages]
    assert held == ([None] if slack_message is None else [PROMPT, None])

    def the_agent_is_told_of_no_user(result: Result) -> None:
        for asker in agent.askers:
            assert asker is None

    def the_request_is_the_last_thing_the_agent_hears(result: Result) -> None:
        for last in agent.last:
            assert last == ("user", PROMPT)

    def an_answer_that_returns_leaves_the_whole_reply_or_a_note(
        result: Result,
    ) -> None:
        if result.raised is None:
            text = slack.text()
            assert text == whole or any(note in text for note in NOTES), text

    def an_answer_raises_only_when_its_note_could_not_be_posted(
        result: Result,
    ) -> None:
        if result.raised is not None:
            assert result.failed_calls(to=slack.chat_postMessage)

    check(
        runs,
        the_agent_is_told_of_no_user,
        the_request_is_the_last_thing_the_agent_hears,
        an_answer_that_returns_leaves_the_whole_reply_or_a_note,
        an_answer_raises_only_when_its_note_could_not_be_posted,
    )
