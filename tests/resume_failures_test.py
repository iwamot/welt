"""What answering the agent's question leaves when a call fails.

`respond_to_interrupt_action` runs here as it runs for a press of the
question's Approve button, or of Send under a question asked as a form with a
date-time, which reads the presser's time zone first: it marks the question,
records the answer under it, reads the thread, resumes the agent on
AgentCore Runtime, and streams the rest of the reply. Slack and the agent are the fakes of
`reply_failures_test`, and each run fails one of the calls, at every
position and in each way that leads to an end of its own, and, once more, each call
that failure brought about, such as the post of a note.

Whatever fails, no streamed message may be left open unless closing it
failed twice, or it opened with no answer from Slack and the thread could
not be read to find it. The reaction that went on must come off unless
taking it off is what failed, and every response from the agent must be
closed by the time the handler returns. The press raises only when a note could not be
posted. Otherwise the thread must end with either the whole reply or one
note. A resume that fails before its reply started puts its note under the
question and opens no reply; the note says why, as a reply's does, and is
the resume-failure notice when the reason is not the agent's silence or
refusal. When the note cannot go under the question either, the reply's
failure note is posted in the thread instead. A failure after the reply
started leaves the part that arrived followed by the note.

An agent that stops the resumed run is said to have stopped: under the
question when it gave no reply, and at the end of its reply otherwise. A form
sent with an answer that does not fit it resumes nothing and shows what is
wrong, for the presser to send again. A press that answers nothing, because
its question was not asked here or its answer cannot be kept, resumes nothing
and leaves the question as it was.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from itertools import product

import pytest
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT
from footfault import Failure, Patch, Result, check, run
from slack_bolt.context.base_context import BaseContext
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import agent_service
from app.agui_logic import parse_agui_event
from app.bolt_listeners import (
    ANSWER_TOO_LONG_TEXT,
    respond_to_interrupt_action,
)
from app.env import load_env
from app.interrupt_logic import (
    build_collection_metadata,
    build_fallback_text,
    build_interrupt_blocks,
    initial_collection_state,
)
from app.reply_logic import (
    AGENT_BUSY_TEXT,
    AGENT_UNREACHABLE_TEXT,
    RESUME_FAILURE_TEXT,
    RUN_STOPPED_TEXT,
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
    just_started,
    notes_left,
    opened_unfound,
    patches,
    response,
    shutdown_finds_nothing_to_close,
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


class AskingSlack(FakeSlack):
    """The thread with the agent's question in it, as Slack keeps it."""

    def __init__(self, question: str, asked: dict | None = None) -> None:
        super().__init__()
        self.question = question
        self.asked = asked
        self.messages[ASKED] = question
        # What only a presser is told, and which presser.
        self.told: list[tuple[object, object]] = []

    async def chat_postEphemeral(self, **kwargs: object) -> AsyncSlackResponse:
        self.told.append((kwargs["user"], kwargs["text"]))
        return response({"ok": True})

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
    state = initial_collection_state([question], agui_thread_id="t")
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


def without_metadata(message: dict) -> dict:
    return {key: value for key, value in message.items() if key != "metadata"}


ENV = load_env(
    {
        "AGENT_ARN": AGENT_ARN,
        "SLACK_BOT_TOKEN": "xoxb-test",
        "SLACK_STREAM_BUFFER_SIZE": "1",
    }
)


def press_context() -> BaseContext:
    return BaseContext(
        channel_id=CHANNEL,
        team_id=TEAM,
        user_id=PERSON,
        bot_user_id="U0BOT0001",
        bot_token=None,
    )


def reply_text(slack: FakeSlack) -> str:
    """What the thread says after the question, whichever messages hold it."""
    return "".join(text for ts, text in slack.messages.items() if ts != ASKED)


Assertion = Callable[[Result], None]


@dataclass
class Press:
    """A press of a button under the question, and what comes of it."""

    slack: AskingSlack
    agent: Agent
    # The question's message as the press carries it, the button pressed,
    # and what the form's fields hold.
    message: dict
    button: dict
    state: dict = field(default_factory=dict)

    def notes(self) -> list[str]:
        """The notes the thread holds."""
        text = self.slack.text()
        return [note for note in (*NOTES, RUN_STOPPED_TEXT) if note in text]

    def the_note(self) -> str:
        """The note of a run that left one."""
        notes = self.notes()
        assert len(notes) == 1, self.slack.text()
        return notes[0]

    def arrived(self) -> str:
        """The part of the reply the thread holds, without its note."""
        text = reply_text(self.slack)
        for note in self.notes():
            text = text.replace(f"\n\n{note}", "").replace(note, "")
        return text


def resumed(lines: int, answer: str, metadata: str) -> Press:
    """A press that answers the question, and an agent that goes on."""
    _, message, button = asked(answer)
    slack = AskingSlack(build_fallback_text(message["blocks"], default=""), message)
    agent = Agent()
    agent.lines = sse(
        {"type": "RUN_STARTED", **RUN},
        *text_message("m1", *[f"Part {n}. " for n in range(lines)]),
        {"type": "RUN_FINISHED", **RUN},
    )
    return Press(
        slack,
        agent,
        # Some surfaces leave the metadata out of the press, and the
        # question's message is read again for it.
        message if metadata == "carried" else without_metadata(message),
        button,
        filled("2") if answer == "form" else {},
    )


def resumed_promises(press: Press, happy: Result) -> list[Assertion]:
    slack, agent = press.slack, press.agent
    whole = dict(slack.messages)
    question, reply = whole[ASKED], reply_text(slack)
    invoke = agent_service._get_client().invoke_agent_runtime
    for function in (slack.chat_update, slack.chat_startStream, invoke):
        assert happy.calls(to=function)
    # The calls of the resume itself: reading the thread, then the agent.
    resuming = (slack.conversations_replies, invoke, agent_service._iterate_in_thread)
    assert question != slack.question
    assert len(whole) == 2
    assert not press.notes()
    if press.state:
        # The date-time is read in the presser's time zone.
        [request] = agent.requests
        assert "2023-11-15T07:13:20+09:00" in request
    # Up to here the resume has not started its reply: reading the thread
    # and the agent's first event come before the reply is opened.
    opened = next(
        position
        for position, call in enumerate(happy.calls())
        if call.function == slack.chat_startStream
    )

    def reasons(result: Result):
        # The last failure with a reason of its own says why.
        return [
            call.failure
            for call in reversed(result.failed_calls())
            if call.failure in REASONS
        ]

    def ending(result: Result) -> str:
        """How the press ended, which says what it must have left."""
        first = result.failed_calls()[0]
        if result.raised is not None:
            return "raised"
        if not press.notes():
            return "whole"
        if (
            first.function == slack.conversations_replies
            and first.kwargs.get("latest") == ASKED
        ):
            return "question not read"
        if first.function not in resuming or result.calls().index(first) >= opened:
            return "reply failed"
        if result.failed_calls(to=slack.chat_update):
            return "note not under the question"
        return "resume failed"

    def a_press_that_leaves_no_note_leaves_the_answer_and_the_whole_reply(
        result: Result,
    ) -> None:
        if ending(result) == "whole":
            # The presser's name only decorates the answer under the
            # question, so one that cannot be read shows as their ID.
            shown = slack.messages[ASKED].replace(PERSON, "alice")
            assert (shown, reply_text(slack)) == (question, reply)

    def the_agent_is_told_who_pressed(result: Result) -> None:
        for asker in agent.askers:
            assert asker == f"slack:{TEAM}:{PERSON}"

    def a_question_that_could_not_be_read_again_is_left_for_another_press(
        result: Result,
    ) -> None:
        # Reading the question's metadata again failed before anything
        # was recorded: the question is left for another press, and the
        # reply's failure note says so in the thread.
        if ending(result) == "question not read":
            note, text = press.the_note(), slack.text()
            assert note == REPLY_FAILURE_TEXT, text
            assert slack.messages[ASKED] == slack.question, text
            assert reply_text(slack) == note, text

    def a_note_that_cannot_go_under_the_question_is_posted_as_the_replys(
        result: Result,
    ) -> None:
        # The note could not go under the question, so the reply's
        # failure note says the resume failed, in a post of its own.
        if ending(result) == "note not under the question":
            note, text = press.the_note(), slack.text()
            assert note == REPLY_FAILURE_TEXT, text
            assert note not in slack.messages[ASKED], text

    def a_resume_that_failed_puts_its_note_under_the_question_and_opens_no_reply(
        result: Result,
    ) -> None:
        if ending(result) == "resume failed":
            assert press.the_note() in slack.messages[ASKED], slack.text()
            assert len(slack.messages) == 1, slack.messages

    def the_note_under_the_question_says_why_the_resume_failed(result: Result) -> None:
        if ending(result) == "resume failed":
            why = reasons(result)
            expected = REASONS[why[0]] if why else RESUME_FAILURE_TEXT
            assert press.the_note() == expected, slack.text()

    def a_failure_after_the_reply_started_leaves_its_note_in_the_reply(
        result: Result,
    ) -> None:
        if ending(result) == "reply failed":
            assert press.the_note() not in slack.messages[ASKED], slack.text()

    def the_note_in_the_reply_follows_the_part_that_arrived(result: Result) -> None:
        if ending(result) == "reply failed":
            assert reply.startswith(press.arrived()), slack.messages

    def the_note_in_the_reply_says_why_when_the_agent_gave_a_reason(
        result: Result,
    ) -> None:
        if ending(result) == "reply failed":
            why = reasons(result)
            if why and press.arrived():
                assert press.the_note() == REASONS[why[0]], slack.text()

    return [
        a_press_that_leaves_no_note_leaves_the_answer_and_the_whole_reply,
        the_agent_is_told_who_pressed,
        # A press that carries the metadata has nothing to read again.
        *(
            []
            if "metadata" in press.message
            else [a_question_that_could_not_be_read_again_is_left_for_another_press]
        ),
        a_note_that_cannot_go_under_the_question_is_posted_as_the_replys,
        a_resume_that_failed_puts_its_note_under_the_question_and_opens_no_reply,
        the_note_under_the_question_says_why_the_resume_failed,
        a_failure_after_the_reply_started_leaves_its_note_in_the_reply,
        the_note_in_the_reply_follows_the_part_that_arrived,
        the_note_in_the_reply_says_why_when_the_agent_gave_a_reason,
    ]


def stopped(parts: list[dict[str, object]]) -> Press:
    """A press that answers the question, and an agent that stops the
    resumed run after so much of its reply."""
    _, message, button = asked("approve")
    agent = Agent()
    agent.lines = sse(
        {"type": "RUN_STARTED", **RUN},
        *parts,
        {"type": "RUN_FINISHED", **RUN, "outcome": {"type": "cancelled"}},
    )
    slack = AskingSlack(build_fallback_text(message["blocks"], default=""))
    return Press(slack, agent, message, button)


def stopped_promises(press: Press, _happy: Result) -> list[Assertion]:
    slack = press.slack
    assert press.notes() == [RUN_STOPPED_TEXT]
    reply = press.arrived()
    midway = len(press.agent.lines) > 2
    # Stopped at once, there is no reply: the question says the agent
    # stopped. Stopped midway, the reply ends with the note.
    assert reply == ("Part 0. " if midway else "")
    assert (RUN_STOPPED_TEXT in slack.messages[ASKED]) == (not midway)

    def the_reply_that_arrived_is_part_of_the_reply_the_agent_gave(
        result: Result,
    ) -> None:
        assert reply.startswith(press.arrived()), slack.text()

    def a_press_that_does_not_raise_leaves_one_note(result: Result) -> None:
        if result.raised is None:
            assert len(press.notes()) == 1, slack.text()

    return [
        the_reply_that_arrived_is_part_of_the_reply_the_agent_gave,
        a_press_that_does_not_raise_leaves_one_note,
    ]


def sent_with_problems() -> Press:
    """Send under a form whose answer does not fit it: a number that is not
    one."""
    _, message, send = asked("form")
    slack = AskingSlack(build_fallback_text(message["blocks"], default=""))
    return Press(slack, Agent(), message, send, filled("x"))


def problems_promises(press: Press, _happy: Result) -> list[Assertion]:
    slack = press.slack
    shown = dict(slack.messages)
    assert list(shown) == [ASKED]
    assert shown[ASKED] != slack.question
    assert not press.notes()

    def nothing_is_resumed(result: Result) -> None:
        assert not press.agent.requests

    def a_press_that_leaves_no_note_shows_what_is_wrong(result: Result) -> None:
        if result.raised is None and not press.notes():
            assert slack.messages == shown

    def when_it_cannot_be_shown_the_failure_note_says_so_and_the_question_is_left(
        result: Result,
    ) -> None:
        if result.raised is None and press.notes():
            assert press.notes() == [REPLY_FAILURE_TEXT], slack.text()
            assert slack.messages[ASKED] == slack.question

    return [
        nothing_is_resumed,
        a_press_that_leaves_no_note_shows_what_is_wrong,
        when_it_cannot_be_shown_the_failure_note_says_so_and_the_question_is_left,
    ]


def unanswering(why: str) -> Press:
    """A press that answers nothing, for the reason given. None carries the
    question's metadata, so its message is read again for it."""
    _, message, button = asked("approve")
    if why == "no metadata":
        message = without_metadata(message)
    elif why == "a form not asked here":
        _, _, button = asked("form")
    elif why == "a question not asked here":
        button = {**button, "value": button["value"].replace("i-1", "i-9")}
    else:
        # Kept until the other question is answered too, in the message's
        # metadata, which has no room for it.
        questions = [
            Interrupt(id="i-1", name="q", reason={"message": "Why?", "input": {}}),
            Interrupt(id="i-2", name="q", reason="Go?"),
        ]
        blocks = build_interrupt_blocks(questions)
        typed_into = next(b["element"] for b in blocks if b["type"] == "input")
        button = {**typed_into, "value": "x" * 20_000}
        state = initial_collection_state(questions, agui_thread_id="t")
        metadata = build_collection_metadata(state)
        message.update(blocks=blocks, metadata=metadata)
    slack = AskingSlack(build_fallback_text(message["blocks"], default=""), message)
    return Press(slack, Agent(), without_metadata(message), button)


def unanswering_promises(press: Press, _happy: Result) -> list[Assertion]:
    slack = press.slack
    # Only an answer there is no room for is worth telling, and only to the
    # presser.
    too_long = press.button["type"] == "plain_text_input"
    told = [(PERSON, ANSWER_TOO_LONG_TEXT)] if too_long else []
    assert slack.told == told
    assert slack.messages == {ASKED: slack.question}

    def nothing_is_resumed(result: Result) -> None:
        assert not press.agent.requests

    def the_question_is_left_as_it_was(result: Result) -> None:
        assert slack.messages[ASKED] == slack.question

    def the_presser_is_told_or_the_thread_says_it_failed(result: Result) -> None:
        if result.raised is None:
            if len(slack.messages) == 1:
                assert slack.told == told
            else:
                assert reply_text(slack) == REPLY_FAILURE_TEXT

    return [
        nothing_is_resumed,
        the_question_is_left_as_it_was,
        the_presser_is_told_or_the_thread_says_it_failed,
    ]


Promises = Callable[[Press, Result], list[Assertion]]
PRESSES: dict[str, tuple[Callable[[], Press], Promises]] = {
    **{
        f"{answer}, {metadata} metadata, {lines} lines": (
            partial(resumed, lines, answer, metadata),
            resumed_promises,
        )
        for lines, answer, metadata in product(
            (1, 3), ("approve", "form"), ("carried", "fetched")
        )
    },
    "stopped at once": (partial(stopped, []), stopped_promises),
    "stopped midway": (
        partial(stopped, text_message("m1", "Part 0. ")),
        stopped_promises,
    ),
    "a form with problems": (sent_with_problems, problems_promises),
    **{
        why: (partial(unanswering, why), unanswering_promises)
        for why in (
            "no metadata",
            "a form not asked here",
            "a question not asked here",
            "an answer too long to keep",
        )
    },
}


@pytest.mark.parametrize("name", PRESSES)
def test_one_failed_call_leaves_what_the_press_brings_or_one_note_and_nothing_open(
    name: str,
):
    make, promises = PRESSES[name]
    agent_service.init_client(region_name="us-west-2")
    press = make()
    slack, agent = press.slack, press.agent
    # The thread has no files, so the bucket is never asked.
    runs = run(
        respond_to_interrupt_action,
        kwargs={
            "env": ENV,
            "context": press_context(),
            "body": {"message": press.message, "state": press.state},
            "payload": press.button,
            "client": slack,
        },
        patches=[
            *patches(slack, agent, FakeS3()),
            Patch(slack.chat_update, failures=ANY_SLACK_CALL),
            Patch(slack.chat_postEphemeral, failures=ANY_SLACK_CALL),
        ],
        reset=[slack, agent, just_started],
    )
    happy = next(runs)
    assert all(body.closed for body in agent.bodies)
    of_this_press = promises(press, happy)
    # A message whose closing Slack refused twice has nothing left to close
    # it. A stopped run's reply is closed only once, with its note.
    closes = 1 if name == "stopped midway" else 2
    # Only a resume puts its note under the question.
    resumes = promises in (resumed_promises, stopped_promises)

    def every_updated_message_says_what_it_shows(result: Result) -> None:
        assert slack.previews_say_the_same()

    def no_message_is_left_open_unless_it_could_not_be_closed(
        result: Result,
    ) -> None:
        failed = len(result.failed_calls(to=slack.chat_stopStream))
        if failed < closes and not opened_unfound(slack, result):
            assert not slack.open

    def no_stream_is_kept_as_open(result: Result) -> None:
        assert shutdown_finds_nothing_to_close(slack)

    def the_reaction_comes_off_unless_taking_it_off_failed(result: Result) -> None:
        if not result.failed_calls(to=slack.reactions_remove):
            assert not slack.reacted

    def every_response_from_the_agent_is_closed(result: Result) -> None:
        assert all(body.closed for body in agent.bodies)

    def the_press_raises_only_when_a_note_could_not_be_posted(result: Result) -> None:
        if result.raised is not None:
            assert result.failed_calls(to=slack.chat_postMessage) or (
                resumes and result.failed_calls(to=slack.chat_update)
            )

    def a_press_that_raised_leaves_no_note(result: Result) -> None:
        if result.raised is not None:
            assert not press.notes(), slack.text()

    def a_press_that_failed_without_raising_leaves_one_note_once(
        result: Result,
    ) -> None:
        if result.raised is None and press.notes():
            text = slack.text()
            assert text.count(press.the_note()) in notes_left(slack, result), text

    check(
        runs,
        every_updated_message_says_what_it_shows,
        no_message_is_left_open_unless_it_could_not_be_closed,
        no_stream_is_kept_as_open,
        the_reaction_comes_off_unless_taking_it_off_failed,
        every_response_from_the_agent_is_closed,
        the_press_raises_only_when_a_note_could_not_be_posted,
        a_press_that_raised_leaves_no_note,
        a_press_that_failed_without_raising_leaves_one_note_once,
        *of_this_press,
    )


def test_a_press_that_is_no_answer_changes_nothing_in_slack():
    _, message, approve = asked()
    unreadable: list[tuple[object, dict]] = [
        (None, approve),
        *(
            ({key: value for key, value in message.items() if key != missing}, approve)
            for missing in ("ts", "thread_ts", "blocks")
        ),
        (message, {k: value for k, value in approve.items() if k != "action_id"}),
        (message, {**approve, "value": "?"}),
    ]
    for carried, button in unreadable:
        slack = AskingSlack("Go on?", message)
        asyncio.run(
            respond_to_interrupt_action(
                env=ENV,
                context=press_context(),
                body={"message": carried},
                payload=button,
                client=slack,
            )
        )
        assert slack.messages == {ASKED: "Go on?"}
        assert not slack.told
        assert not slack.reacted
