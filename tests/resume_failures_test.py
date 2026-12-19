"""What answering the agent's question leaves when one call fails.

`respond_to_interrupt_action` runs here as it runs for a press of the
question's Approve button: it marks the question, records the answer under
it, reads the thread, resumes the agent on AgentCore Runtime, and streams the
rest of the reply. Slack and the agent are the fakes of
`reply_failures_test`, and each run fails exactly one of the calls, at every
position and in every way that call can fail.

Whatever fails, the press must not raise, no streamed message may be left
open, the reaction that went on must come off unless taking it off is what
failed, and every response from the agent must be closed by the time the
handler returns. The thread must end with either the whole reply or one
note. A resume that fails before its reply started puts its note under the
question and opens no reply; the note says why, as a reply's does, and is
the resume-failure notice when the reason is not the agent's silence or
refusal. A failure after the reply started leaves the part that arrived
followed by the note.
"""

from __future__ import annotations

import pytest
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT, DisplayNames
from cobito._stream import _open_streams
from footfault import Boundary, Failure, cases
from slack_bolt.context.base_context import BaseContext
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import agent_service, bolt_listeners
from app.agui_logic import parse_agui_event
from app.bolt_listeners import (
    AGENT_BUSY_TEXT,
    AGENT_UNREACHABLE_TEXT,
    RESUME_FAILURE_TEXT,
    respond_to_interrupt_action,
)
from app.env import load_env
from app.interrupt_logic import (
    build_collection_metadata,
    build_fallback_text,
    build_interrupt_blocks,
    initial_collection_state,
)
from app.stream_logic import Interrupt
from tests.reply_failures_test import (
    AGENT_ARN,
    ANY_SLACK_CALL,
    BUSY,
    CHANNEL,
    FORBIDDEN,
    MISSING,
    PERSON,
    POST,
    QUESTION,
    QUIET,
    RUN,
    TEAM,
    Agent,
    FakeS3,
    FakeSlack,
    boundaries,
    response,
    sse,
    text_message,
)

ASKED = "1700000000.000200"
NOTES = (
    REPLY_FAILURE_TEXT,
    TIMEOUT_TEXT,
    AGENT_BUSY_TEXT,
    AGENT_UNREACHABLE_TEXT,
    RESUME_FAILURE_TEXT,
)
# The agent's silence and refusals say why, before the reply or during it.
# Any other failure before the reply is the resume failing.
REASONS: dict[Failure, str] = {
    QUIET: TIMEOUT_TEXT,
    BUSY: AGENT_BUSY_TEXT,
    FORBIDDEN: AGENT_UNREACHABLE_TEXT,
    MISSING: AGENT_UNREACHABLE_TEXT,
}
# The calls of the resume itself: reading the thread, then the agent.
RESUMING = ("conversations_replies", "invoke_agent_runtime", "_iterate_in_thread")


class AskingSlack(FakeSlack):
    """The thread with the agent's question in it, as Slack keeps it."""

    def __init__(self, question: str) -> None:
        super().__init__()
        self.question = question

    def reset(self) -> None:
        super().reset()
        self.messages[ASKED] = self.question

    async def chat_update(self, **kwargs: object) -> AsyncSlackResponse:
        ts = kwargs.get("ts")
        assert isinstance(ts, str)
        self.messages[ts] = str(kwargs.get("text"))
        return response({"ok": True, "ts": ts})


def asked() -> tuple[Interrupt, dict, dict]:
    """The question, the message that asks it, and its Approve button."""
    [question] = parse_agui_event(
        {
            "type": "RUN_FINISHED",
            **RUN,
            "outcome": {"type": "interrupt", "interrupts": [QUESTION]},
        }
    )
    assert isinstance(question, Interrupt)
    blocks = build_interrupt_blocks([question])
    state = initial_collection_state([question], agui_thread_id="t", agui_messages=())
    message = {
        "ts": ASKED,
        "thread_ts": POST,
        "blocks": blocks,
        "metadata": build_collection_metadata(state),
    }
    approve = next(
        element
        for block in blocks
        if block.get("type") == "actions"
        for element in block["elements"]
        if element["text"]["text"] == "Approve"
    )
    return question, message, approve


@pytest.mark.parametrize("lines", [1, 3])
def test_one_failed_call_leaves_the_reply_or_one_note_and_nothing_open(lines: int):
    env = load_env(
        {
            "AGENT_ARN": AGENT_ARN,
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_STREAM_BUFFER_SIZE": "1",
        }
    )
    agent_service.init_client(region_name="us-west-2")
    _, message, approve = asked()
    slack = AskingSlack(build_fallback_text(message["blocks"], default=""))
    agent = Agent()
    agent.lines = sse(
        {"type": "RUN_STARTED", **RUN},
        *text_message("m1", *[f"Part {n}. " for n in range(lines)]),
        {"type": "RUN_FINISHED", **RUN},
    )
    context = BaseContext(
        channel_id=CHANNEL,
        team_id=TEAM,
        user_id=PERSON,
        bot_user_id="U0BOT0001",
        bot_token=None,
    )

    async def press() -> int:
        await respond_to_interrupt_action(
            env=env,
            context=context,
            body={"message": message, "state": {"values": {}}},
            payload=approve,
            client=slack,
        )
        # Counted while the loop still runs: once it ends, it closes what
        # was left open.
        return sum(not body.closed for body in agent.bodies)

    def before() -> None:
        slack.reset()
        agent.bodies.clear()
        _open_streams.clear()
        bolt_listeners._names = DisplayNames()

    update = Boundary(
        slack, "chat_update", answer=slack.chat_update, failures=ANY_SLACK_CALL
    )
    # The thread has no files, so the bucket is never asked.
    runs = cases(press, [*boundaries(slack, agent, FakeS3()), update], before=before)
    happy = next(runs)
    whole = dict(slack.messages)
    question, reply = whole[ASKED], reply_text(slack)
    assert {call.boundary.name for call in happy.calls} >= {
        "chat_update",
        "chat_startStream",
        "invoke_agent_runtime",
    }
    assert question != slack.question
    assert len(whole) == 2
    assert not any(note in "".join(whole.values()) for note in NOTES)
    assert happy.result == 0
    # Up to here the resume has not started its reply: reading the thread
    # and the agent's first event come before the reply is opened.
    opened = next(
        position
        for position, call in enumerate(happy.calls)
        if call.boundary.name == "chat_startStream"
    )

    checked = 0
    for case in runs:
        checked += 1
        assert case.failed_call is not None
        failed = case.failed_call.boundary.name
        assert not slack.open, str(case)
        assert not _open_streams, str(case)
        if failed != "reactions_remove":
            assert not slack.reacted, str(case)
        assert case.result == 0, str(case)
        text = slack.text()
        notes = [note for note in NOTES if note in text]
        if not notes:
            # The presser's name only decorates the answer under the
            # question, so one that cannot be read shows as their ID.
            shown = slack.messages[ASKED].replace(PERSON, "alice")
            assert (shown, reply_text(slack)) == (question, reply), str(case)
            continue
        assert len(notes) == 1, (str(case), text)
        [note] = notes
        assert text.count(note) == 1, (str(case), text)
        resuming = failed in RESUMING and (case.failed_at or 0) < opened
        assert (note in slack.messages[ASKED]) == resuming, (str(case), text)
        if resuming:
            # The resume failed before its reply: the note is under the
            # question, says why, and no reply was opened.
            assert len(slack.messages) == 1, (str(case), slack.messages)
            expected = REASONS.get(case.failure, RESUME_FAILURE_TEXT)
            assert note == expected, (str(case), text)
            continue
        arrived = reply_text(slack).replace(f"\n\n{note}", "").replace(note, "")
        assert reply.startswith(arrived), (str(case), slack.messages)
        if case.failure in REASONS and arrived:
            assert note == REASONS[case.failure], (str(case), text)
    assert checked >= len(happy.calls)


def reply_text(slack: FakeSlack) -> str:
    """What the thread says after the question, whichever messages hold it."""
    return "".join(text for ts, text in slack.messages.items() if ts != ASKED)
