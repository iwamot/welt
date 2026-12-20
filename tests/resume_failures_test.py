"""What answering the agent's question leaves when a call fails.

`respond_to_interrupt_action` runs here as it runs for a press of the
question's Approve button, or of Send under a question asked as a form with a
date-time, which reads the presser's time zone first: it marks the question,
records the answer under it, reads the thread, resumes the agent on
AgentCore Runtime, and streams the rest of the reply. Slack and the agent are the fakes of
`reply_failures_test`, and each run fails one of the calls, at every
position and in every way that call can fail, and, once more, each call
that failure brought about, such as the post of a note.

Whatever fails, no streamed message may be left open unless Slack refused
to close it twice, the reaction that went on must come off unless taking it
off is what failed, and every response from the agent must be closed by the
time the handler returns. The press raises only when a note could not be
posted. Otherwise the thread must end with either the whole reply or one
note. A resume that fails before its reply started puts its note under the
question and opens no reply; the note says why, as a reply's does, and is
the resume-failure notice when the reason is not the agent's silence or
refusal. When the note cannot go under the question either, the reply's
failure note is posted in the thread instead. A failure after the reply
started leaves the part that arrived followed by the note.
"""

from __future__ import annotations

import aiohttp
import pytest
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT, DisplayNames
from cobito._stream import _open_streams
from footfault import Boundary, Case, Failure, cases
from slack_bolt.context.base_context import BaseContext
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import agent_service, bolt_listeners
from app.agui_logic import parse_agui_event
from app.bolt_listeners import (
    AGENT_BUSY_TEXT,
    AGENT_UNREACHABLE_TEXT,
    RESUME_FAILURE_TEXT,
    RUN_STOPPED_TEXT,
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
    LOST,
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
    notes_left,
    response,
    sse,
    text_message,
)

ASKED = "1700000000.000200"


def lost_note(case: Case) -> bool:
    """Whether a note went out with its answer lost, so is in the thread
    though posting it failed."""
    return any(
        call.boundary.name == "chat_postMessage" and call.failure is LOST
        for call in case.calls
    )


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

    def __init__(self, question: str, asked: dict | None = None) -> None:
        super().__init__()
        self.question = question
        self.asked = asked

    def reset(self) -> None:
        super().reset()
        self.messages[ASKED] = self.question

    async def users_info(self, **kwargs: object) -> AsyncSlackResponse:
        # A time zone away from UTC, so that a date-time read without it
        # shows otherwise.
        user = {"id": kwargs.get("user"), "name": "alice", "tz": "Asia/Tokyo"}
        return response({"ok": True, "user": {**user, "profile": {}}})

    async def conversations_replies(self, **kwargs: object) -> AsyncSlackResponse:
        # The question's message alone, for a press whose payload left the
        # metadata out. As Slack does, it carries its metadata only when
        # asked for it.
        if kwargs.get("latest") != ASKED or self.asked is None:
            return await super().conversations_replies(**kwargs)
        asked = self.asked
        if not kwargs.get("include_all_metadata"):
            asked = {key: value for key, value in asked.items() if key != "metadata"}
        return response({"ok": True, "messages": [asked], "has_more": False})

    async def chat_update(self, **kwargs: object) -> AsyncSlackResponse:
        ts = kwargs.get("ts")
        assert isinstance(ts, str)
        self.messages[ts] = str(kwargs.get("text"))
        return response({"ok": True, "ts": ts})


# A question asked as a form: when something happens, and how often.
FORM = Interrupt(
    id="i-2",
    name="schedule",
    reason={"message": "When should it run?"},
    form_schema={
        "type": "object",
        "properties": {
            "at": {"type": "string", "format": "date-time", "title": "At"},
            "times": {"type": "number", "title": "Times"},
        },
        "required": ["at"],
    },
)


def filled(times: str) -> dict:
    """The `state` of a press of Send, with the form's fields entered."""
    return {
        "values": {
            "welt_interrupt_f_0.0": {
                "welt_form_field": {
                    "type": "datetimepicker",
                    "selected_date_time": 1700000000,
                }
            },
            "welt_interrupt_f_0.1": {
                "welt_form_field": {"type": "plain_text_input", "value": times}
            },
        }
    }


def asked(answer: str = "approve") -> tuple[Interrupt, dict, dict]:
    """The question, the message that asks it, and the button that answers
    it: Approve, or the form's Send."""
    if answer == "form":
        question: object = FORM
    else:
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
        if element["text"]["text"] == ("Send" if answer == "form" else "Approve")
    )
    return question, message, approve


@pytest.mark.parametrize("metadata", ["carried", "fetched"])
@pytest.mark.parametrize("answer", ["approve", "form"])
@pytest.mark.parametrize("lines", [1, 3])
def test_one_failed_call_leaves_the_reply_or_one_note_and_nothing_open(
    lines: int, answer: str, metadata: str
):
    env = load_env(
        {
            "AGENT_ARN": AGENT_ARN,
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_STREAM_BUFFER_SIZE": "1",
        }
    )
    agent_service.init_client(region_name="us-west-2")
    _, message, button = asked(answer)
    press_state = filled("2") if answer == "form" else {}
    slack = AskingSlack(build_fallback_text(message["blocks"], default=""), message)
    if metadata == "fetched":
        # Some surfaces leave the metadata out of the press, and the
        # question's message is read again for it.
        message = {key: value for key, value in message.items() if key != "metadata"}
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

    async def press() -> tuple[int, Exception | None]:
        raised = None
        try:
            await respond_to_interrupt_action(
                env=env,
                context=context,
                body={"message": message, "state": press_state},
                payload=button,
                client=slack,
            )
        except (SlackApiError, aiohttp.ClientError, TimeoutError) as error:
            raised = error
        # Counted while the loop still runs: once it ends, it closes what
        # was left open.
        return sum(not body.closed for body in agent.bodies), raised

    def before() -> None:
        slack.reset()
        agent.bodies.clear()
        _open_streams.clear()
        bolt_listeners._names = DisplayNames()

    update = Boundary(slack, "chat_update", failures=ANY_SLACK_CALL)
    # The thread has no files, so the bucket is never asked.
    runs = cases(
        press,
        [*boundaries(slack, agent, FakeS3()), update],
        before=before,
        second_failures=True,
    )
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
    assert happy.result == (0, None)
    if answer == "form":
        # The date-time is read in the presser's time zone.
        [request] = agent.requests
        assert "2023-11-15T07:13:20+09:00" in request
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
        failures = [
            (call.boundary.name, call.failure)
            for call in case.calls
            if call.failure is not None
        ]
        names = [name for name, _ in failures]
        # A message whose closing Slack refused twice has nothing left to
        # close it.
        if names.count("chat_stopStream") < 2:
            assert not slack.open, case
        assert not _open_streams, case
        if "reactions_remove" not in names:
            assert not slack.reacted, case
        assert isinstance(case.result, tuple), case
        open_bodies, raised = case.result
        assert open_bodies == 0, case
        text = slack.text()
        notes = [note for note in NOTES if note in text]
        if raised is not None:
            # Only a note that could not be posted fails the resume itself.
            assert case.then_call is not None, case
            assert case.then_call.boundary.name in (
                "chat_postMessage",
                "chat_update",
            ), case
            assert len(notes) == lost_note(case), (case, text)
            continue
        if not notes:
            # The presser's name only decorates the answer under the
            # question, so one that cannot be read shows as their ID.
            shown = slack.messages[ASKED].replace(PERSON, "alice")
            assert (shown, reply_text(slack)) == (question, reply), case
            continue
        assert len(notes) == 1, (case, text)
        [note] = notes
        assert text.count(note) in notes_left(case), (case, text)
        if (
            failed == "conversations_replies"
            and case.failed_call.kwargs.get("latest") == ASKED
        ):
            # Reading the question's metadata again failed before anything
            # was recorded: the question is left for another press, and the
            # reply's failure note says so in the thread.
            assert note == REPLY_FAILURE_TEXT, (case, text)
            assert slack.messages[ASKED] == slack.question, (case, text)
            assert reply_text(slack) == note, (case, text)
            continue
        resuming = failed in RESUMING and (case.failed_at or 0) < opened
        if (
            resuming
            and case.then_call is not None
            and case.then_call.boundary.name == "chat_update"
        ):
            # The note could not go under the question, so the reply's
            # failure note says the resume failed, in a post of its own.
            assert note == REPLY_FAILURE_TEXT, (case, text)
            assert note not in slack.messages[ASKED], (case, text)
            continue
        assert (note in slack.messages[ASKED]) == resuming, (case, text)
        if resuming:
            # The resume failed before its reply: the note is under the
            # question, says why, and no reply was opened.
            assert len(slack.messages) == 1, (case, slack.messages)
            # The failure that ended the resume says why.
            reasons = [f for _, f in reversed(failures) if f in REASONS]
            expected = REASONS[reasons[0]] if reasons else RESUME_FAILURE_TEXT
            assert note == expected, (case, text)
            continue
        arrived = reply_text(slack).replace(f"\n\n{note}", "").replace(note, "")
        assert reply.startswith(arrived), (case, slack.messages)
        reasons = [f for _, f in reversed(failures) if f in REASONS]
        if reasons and arrived:
            assert note == REASONS[reasons[0]], (case, text)
    assert checked >= len(happy.calls)


@pytest.mark.parametrize("when", ["at once", "midway"])
def test_a_resume_the_agent_stops_says_so_or_leaves_one_note(when: str):
    """The agent stops the resumed run, at once or after part of its reply.
    Stopped at once, there is no reply: the question says the agent
    stopped. Stopped midway, the reply ends with a note that says so. Each
    run fails one of the calls, and once more each call that failure
    brought about. Whatever fails, nothing is left open but what Slack
    would not close, and one note is left: the agent stopping, or the
    failure that came first; the reply that arrived is part of the reply
    the agent gave."""
    env = load_env(
        {
            "AGENT_ARN": AGENT_ARN,
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_STREAM_BUFFER_SIZE": "1",
        }
    )
    agent_service.init_client(region_name="us-west-2")
    _, message, button = asked("approve")
    slack = AskingSlack(build_fallback_text(message["blocks"], default=""))
    agent = Agent()
    parts = [] if when == "at once" else text_message("m1", "Part 0. ")
    agent.lines = sse(
        {"type": "RUN_STARTED", **RUN},
        *parts,
        {"type": "RUN_FINISHED", **RUN, "outcome": {"type": "cancelled"}},
    )
    context = BaseContext(
        channel_id=CHANNEL,
        team_id=TEAM,
        user_id=PERSON,
        bot_user_id="U0BOT0001",
        bot_token=None,
    )

    async def press() -> tuple[int, Exception | None]:
        raised = None
        try:
            await respond_to_interrupt_action(
                env=env,
                context=context,
                body={"message": message, "state": {}},
                payload=button,
                client=slack,
            )
        except (SlackApiError, aiohttp.ClientError, TimeoutError) as error:
            raised = error
        return sum(not body.closed for body in agent.bodies), raised

    def before() -> None:
        slack.reset()
        agent.bodies.clear()
        _open_streams.clear()
        bolt_listeners._names = DisplayNames()

    update = Boundary(slack, "chat_update", failures=ANY_SLACK_CALL)
    runs = cases(
        press,
        [*boundaries(slack, agent, FakeS3()), update],
        before=before,
        second_failures=True,
    )
    happy = next(runs)
    assert happy.result == (0, None)
    if when == "at once":
        assert RUN_STOPPED_TEXT in slack.messages[ASKED]
        assert reply_text(slack) == ""
        reply = ""
    else:
        assert RUN_STOPPED_TEXT not in slack.messages[ASKED]
        reply = reply_text(slack).removesuffix(f"\n\n{RUN_STOPPED_TEXT}")
        assert reply == "Part 0. "
    notices = (*NOTES, RUN_STOPPED_TEXT)
    checked = 0
    for case in runs:
        checked += 1
        names = [call.boundary.name for call in case.calls if call.failure]
        if names.count("chat_stopStream") < (2 if when == "at once" else 1):
            assert not slack.open, case
        assert not _open_streams, case
        if "reactions_remove" not in names:
            assert not slack.reacted, case
        assert isinstance(case.result, tuple), case
        open_bodies, raised = case.result
        assert open_bodies == 0, case
        text = slack.text()
        notes = [note for note in notices if note in text]
        arrived = reply_text(slack)
        for note in notes:
            arrived = arrived.replace(f"\n\n{note}", "").replace(note, "")
        assert reply.startswith(arrived), (case, text)
        if raised is not None:
            # Only a note that could not be posted fails the press itself.
            assert case.then_call is not None, case
            assert case.then_call.boundary.name in (
                "chat_postMessage",
                "chat_update",
            ), case
            assert len(notes) == lost_note(case), (case, text)
            continue
        assert len(notes) == 1, (case, text)
        [note] = notes
        left = notes_left(case, note_closes_first=when == "midway")
        assert text.count(note) in left, (case, text)
    assert checked >= len(happy.calls)


def reply_text(slack: FakeSlack) -> str:
    """What the thread says after the question, whichever messages hold it."""
    return "".join(text for ts, text in slack.messages.items() if ts != ASKED)


def test_a_form_sent_with_problems_shows_them_or_a_note_and_resumes_nothing():
    """Send under a form whose answer does not fit it, here a number that is
    not one, resumes nothing: the question shows what is wrong, for the
    presser to send again. When it cannot be shown, the reply's failure note
    says so in the thread instead, and the question is left as it was."""
    env = load_env({"AGENT_ARN": AGENT_ARN, "SLACK_BOT_TOKEN": "xoxb-test"})
    agent_service.init_client(region_name="us-west-2")
    _, message, send = asked("form")
    slack = AskingSlack(build_fallback_text(message["blocks"], default=""))
    agent = Agent()
    context = BaseContext(
        channel_id=CHANNEL,
        team_id=TEAM,
        user_id=PERSON,
        bot_user_id="U0BOT0001",
        bot_token=None,
    )

    async def press() -> Exception | None:
        try:
            await respond_to_interrupt_action(
                env=env,
                context=context,
                body={"message": message, "state": filled("x")},
                payload=send,
                client=slack,
            )
        except (SlackApiError, aiohttp.ClientError, TimeoutError) as error:
            return error
        return None

    def before() -> None:
        slack.reset()
        bolt_listeners._names = DisplayNames()

    update = Boundary(slack, "chat_update", failures=ANY_SLACK_CALL)
    runs = cases(
        press,
        [*boundaries(slack, agent, FakeS3()), update],
        before=before,
        second_failures=True,
    )
    happy = next(runs)
    shown = dict(slack.messages)
    assert happy.result is None
    assert list(shown) == [ASKED]
    assert shown[ASKED] != slack.question
    assert not any(note in shown[ASKED] for note in NOTES)

    checked = 0
    for case in runs:
        checked += 1
        names = [call.boundary.name for call in case.calls if call.failure]
        assert not any(
            call.boundary.name == "invoke_agent_runtime" for call in case.calls
        ), case
        if "reactions_remove" not in names:
            assert not slack.reacted, case
        text = slack.text()
        notes = [note for note in NOTES if note in text]
        if case.result is not None:
            # Only a note that could not be posted fails the press itself.
            assert "chat_postMessage" in names, case
            assert len(notes) == lost_note(case), (case, text)
            continue
        if not notes:
            assert slack.messages == shown, case
            continue
        assert notes == [REPLY_FAILURE_TEXT], (case, text)
        assert slack.messages[ASKED] == slack.question, case
        assert text.count(REPLY_FAILURE_TEXT) in notes_left(case), (case, text)
    assert checked >= len(happy.calls)
