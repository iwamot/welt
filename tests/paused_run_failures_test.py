"""What a paused run too large for its question leaves when its bucket fails.

The agent stops on a question after a tool call whose arguments are too large
for the question's metadata, so Welt keeps the run in PAUSED_RUN_BUCKET, and
the metadata says where. `answer_in_thread` asks the question, and
`respond_to_interrupt_action` then runs for a press of its Approve button,
reading the run back to resume the agent. The bucket is the fake of
`reply_failures_test`, as is Slack, and each run fails one call to the
bucket, in every way it can fail.

Keeping the run failing does not stop the question: it is asked all the same,
saying it is too large to keep, and the agent resumes without the run.
Reading it back failing stops the resume: the question says the resume
failed, and the agent is not asked again.
"""

from __future__ import annotations

import asyncio

import pytest
from footfault import Boundary, Case, cases, check, only_when
from slack_bolt.context.base_context import BaseContext
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import agent_service, paused_run_service
from app.bolt_listeners import (
    PAUSED_RUN_TOO_LARGE_TEXT,
    RESUME_FAILURE_TEXT,
    answer_in_thread,
    respond_to_interrupt_action,
)
from app.env import load_env
from tests.reply_failures_test import (
    AGENT_ARN,
    BOT,
    CHANNEL,
    PERSON,
    POST,
    QUESTION,
    RUN,
    S3_FAILURES,
    TEAM,
    Agent,
    FakeS3,
    FakeSlack,
    read_lines,
    sse,
    starts_over,
    text_message,
)

# The tool call's arguments: more than a message's metadata holds.
LARGE = "x" * 20_000
ASKING = sse(
    {"type": "RUN_STARTED", **RUN},
    *text_message("m1", "I need your approval."),
    {
        "type": "MESSAGES_SNAPSHOT",
        "messages": [
            {
                "id": "m2",
                "role": "assistant",
                "toolCalls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "write_file", "arguments": LARGE},
                    }
                ],
            }
        ],
    },
    {
        "type": "RUN_FINISHED",
        **RUN,
        "outcome": {"type": "interrupt", "interrupts": [QUESTION]},
    },
)
RESUMED = sse(
    {"type": "RUN_STARTED", **RUN},
    *text_message("m3", "Written."),
    {"type": "RUN_FINISHED", **RUN},
)


class AskingSlack(FakeSlack):
    """Slack keeping the question's message as the bot posted it."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: dict[str, object] = {}

    async def chat_postMessage(self, **kwargs: object) -> AsyncSlackResponse:
        posted = await super().chat_postMessage(**kwargs)
        if kwargs.get("blocks"):
            self.asked = {**kwargs, "ts": posted["ts"], "thread_ts": POST}
        return posted


def approve(blocks: object) -> dict:
    """The Approve button among a question's blocks."""
    assert isinstance(blocks, list)
    return next(
        element
        for block in blocks
        if block.get("type") == "actions"
        for element in block["elements"]
        if element["text"]["text"] == "Approve"
    )


def test_a_failed_bucket_call_leaves_the_question_asked_and_a_resume_or_a_note(
    monkeypatch: pytest.MonkeyPatch,
):
    env = load_env(
        {
            "AGENT_ARN": AGENT_ARN,
            "SLACK_BOT_TOKEN": "xoxb-test",
            "PAUSED_RUN_BUCKET": "runs",
        }
    )
    agent_service.init_client(region_name="us-west-2")
    slack = AskingSlack()
    agent = Agent()
    s3 = FakeS3()
    monkeypatch.setattr(paused_run_service, "_client", lambda: s3)
    context = BaseContext(
        channel_id=CHANNEL,
        team_id=TEAM,
        user_id=PERSON,
        bot_user_id=BOT,
        bot_token=None,
    )

    async def read_replies() -> list[dict]:
        response = await slack.conversations_replies(channel=CHANNEL, ts=POST)
        messages = response["messages"]
        assert isinstance(messages, list)
        return messages

    async def ask_then_approve() -> None:
        agent.lines = ASKING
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
        agent.lines = RESUMED
        await respond_to_interrupt_action(
            env=env,
            context=context,
            body={"message": slack.asked, "state": {"values": {}}},
            payload=approve(slack.asked["blocks"]),
            client=slack,
        )

    boundaries = [
        Boundary(s3, "put_object", failures=S3_FAILURES),
        Boundary(s3, "get_object", failures=S3_FAILURES),
        Boundary(
            agent_service._get_client(), "invoke_agent_runtime", answer=agent.invoke
        ),
        Boundary(agent_service, "_iterate_in_thread", answer=read_lines),
    ]
    runs = cases(
        lambda: asyncio.run(ask_then_approve()),
        boundaries,
        before=starts_over(slack, agent, s3),
    )
    happy = next(runs)
    assert happy.result is None
    asked = slack.messages[str(slack.asked["ts"])]
    assert PAUSED_RUN_TOO_LARGE_TEXT not in asked
    assert RESUME_FAILURE_TEXT not in asked
    # The run is in the bucket, and the metadata says only where.
    metadata = slack.asked["metadata"]
    assert isinstance(metadata, dict)
    assert set(metadata["event_payload"]) >= {"agui_messages_key"}
    assert "agui_messages" not in metadata["event_payload"]
    assert len(s3.objects) == 1
    # The agent is asked again with the run it stopped on, and goes on.
    [_, resumed] = agent.requests
    assert LARGE in resumed
    assert "Written." in slack.text()

    def failed(case: Case[None]) -> str:
        [name] = [call.boundary.name for call in case.failed_calls]
        return name

    def the_question() -> str:
        return slack.messages[str(slack.asked["ts"])]

    def every_preview_says_what_its_message_shows(case: Case[None]):
        assert slack.previews_say_the_same()

    def asking_and_approving_raise_nothing(case: Case[None]):
        assert case.result is None

    def the_question_is_asked_all_the_same(case: Case[None]):
        assert slack.asked

    # Asked all the same, saying so; the agent goes on without it.
    def a_run_that_could_not_be_kept_is_said_so_and_resumed_without(case: Case[None]):
        only_when(failed(case) == "put_object")
        assert PAUSED_RUN_TOO_LARGE_TEXT in the_question()
        [_, resumed] = agent.requests
        assert LARGE not in resumed
        assert "Written." in slack.text()

    # The run could not be read back: the resume stops there.
    def a_run_that_could_not_be_read_back_stops_the_resume(case: Case[None]):
        only_when(failed(case) != "put_object")
        assert PAUSED_RUN_TOO_LARGE_TEXT not in the_question()
        assert RESUME_FAILURE_TEXT in the_question()
        assert len(agent.requests) == 1
        assert "Written." not in slack.text()

    checked = check(
        runs,
        every_preview_says_what_its_message_shows,
        asking_and_approving_raise_nothing,
        the_question_is_asked_all_the_same,
        a_run_that_could_not_be_kept_is_said_so_and_resumed_without,
        a_run_that_could_not_be_read_back_stops_the_resume,
    )
    assert checked == 2 * len(S3_FAILURES)
