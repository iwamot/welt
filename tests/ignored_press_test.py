"""A press that cannot answer its question leaves the question to be answered.

The agent is not asked, the question shows as it did, and the reaction that
marked it comes off. Slack is the fake of `resume_failures_test`.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy

import pytest
from slack_bolt.context.base_context import BaseContext
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import bolt_listeners
from app.bolt_listeners import ANSWER_TOO_LONG_TEXT, respond_to_interrupt_action
from app.env import load_env
from app.interrupt_logic import (
    build_collection_metadata,
    build_interrupt_blocks,
    initial_collection_state,
)
from app.stream_logic import Interrupt
from tests.reply_failures_test import AGENT_ARN, CHANNEL, PERSON, POST, TEAM, response
from tests.resume_failures_test import ASKED, AskingSlack, asked

QUESTION = "Go on?"


class Slack(AskingSlack):
    """The thread, and what only the presser is told."""

    def __init__(self, asked: dict | None) -> None:
        super().__init__(QUESTION, asked)
        self.told: list[tuple[object, object]] = []

    async def chat_postEphemeral(self, **kwargs: object) -> AsyncSlackResponse:
        self.told.append((kwargs["user"], kwargs["text"]))
        return response({"ok": True})


def press(
    monkeypatch: pytest.MonkeyPatch, slack: Slack, message: object, action: dict
) -> None:
    """Handle a press, failing if it reaches the agent."""

    def resume_run(**_: object) -> None:
        raise AssertionError("the agent was asked")

    monkeypatch.setattr(bolt_listeners, "resume_run", resume_run)
    env = load_env({"AGENT_ARN": AGENT_ARN, "SLACK_BOT_TOKEN": "xoxb-test"})
    context = BaseContext(channel_id=CHANNEL, team_id=TEAM, user_id=PERSON)
    body = {"message": message, "state": {}}
    asyncio.run(
        respond_to_interrupt_action(
            env=env, context=context, body=body, payload=action, client=slack
        )
    )


def without(source: dict, key: str) -> dict:
    return {k: v for k, v in source.items() if k != key}


_, MESSAGE, APPROVE = asked()
_, _, SEND = asked("form")

PRESSES: dict[str, tuple[object, dict]] = {
    "no message": (None, APPROVE),
    "no timestamp": (without(MESSAGE, "ts"), APPROVE),
    "no thread": (without(MESSAGE, "thread_ts"), APPROVE),
    "no action id": (MESSAGE, without(APPROVE, "action_id")),
    "a value that is not an answer": (MESSAGE, {**APPROVE, "value": "?"}),
    "no blocks": (without(MESSAGE, "blocks"), APPROVE),
    # Neither the press nor the message read again carries the metadata.
    "no metadata": (without(MESSAGE, "metadata"), APPROVE),
    # Send of a question this message does not ask as a form.
    "a form not asked here": (MESSAGE, SEND),
}


@pytest.mark.parametrize("name", PRESSES)
def test_a_press_that_is_no_answer_leaves_the_question(
    name: str, monkeypatch: pytest.MonkeyPatch
):
    message, action = deepcopy(PRESSES[name])
    slack = Slack(without(MESSAGE, "metadata"))

    press(monkeypatch, slack, message, action)

    assert slack.messages == {ASKED: QUESTION}
    assert slack.told == []
    assert not slack.reacted


def test_an_answer_to_a_question_not_asked_here_leaves_it(
    monkeypatch: pytest.MonkeyPatch,
):
    elsewhere = Interrupt(id="i-9", name="q", reason="Another?")
    [button, *_] = next(
        block["elements"]
        for block in build_interrupt_blocks([elsewhere])
        if block["type"] == "actions"
    )
    slack = Slack(None)

    press(monkeypatch, slack, deepcopy(MESSAGE), button)

    assert slack.messages == {ASKED: QUESTION}
    assert not slack.reacted


def test_an_answer_too_long_to_keep_is_told_to_the_presser_alone(
    monkeypatch: pytest.MonkeyPatch,
):
    # Kept until the other question is answered too, in the message's metadata.
    questions = [
        Interrupt(id="i-1", name="q", reason={"message": "Why?", "input": {}}),
        Interrupt(id="i-2", name="q", reason="Go?"),
    ]
    state = initial_collection_state(questions, agui_thread_id="t", agui_messages=())
    blocks = build_interrupt_blocks(questions)
    field = next(block["element"] for block in blocks if block["type"] == "input")
    message = {
        "ts": ASKED,
        "thread_ts": POST,
        "blocks": blocks,
        "metadata": build_collection_metadata(state),
    }
    slack = Slack(message)

    press(monkeypatch, slack, message, {**field, "value": "x" * 20_000})

    assert slack.told == [(PERSON, ANSWER_TOO_LONG_TEXT)]
    assert slack.messages == {ASKED: QUESTION}
    assert not slack.reacted
