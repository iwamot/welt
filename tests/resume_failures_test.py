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
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT
from cobito._stream import _open_streams
from footfault import Boundary, Case, Failure, cases, check, only_when
from slack_bolt.context.base_context import BaseContext
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import agent_service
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
    starts_over,
    text_message,
)

ASKED = "1700000000.000200"


def lost_note(case: Case) -> bool:
    """Whether a note went out with its answer lost, so is in the thread
    though posting it failed."""
    return any(call.failure is LOST for call in case.failed("chat_postMessage"))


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
        self.messages[ASKED] = question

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

    update = Boundary(slack, "chat_update", failures=ANY_SLACK_CALL)
    # The thread has no files, so the bucket is never asked.
    runs = cases(
        press,
        [*boundaries(slack, agent, FakeS3()), update],
        before=starts_over(slack, agent),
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

    def raised(case: Case) -> Exception | None:
        _, error = case.result
        return error

    def notes_in_thread() -> list[str]:
        text = slack.text()
        return [note for note in NOTES if note in text]

    def the_note() -> str:
        """The note of a run that left one. A run that left another number
        is left out here; it breaks the promise of one note."""
        notes = notes_in_thread()
        only_when(len(notes) == 1)
        return notes[0]

    def reasons(case: Case):
        # The last failure with a reason of its own says why.
        return [
            call.failure
            for call in reversed(case.failed_calls)
            if call.failure in REASONS
        ]

    def ending(case: Case) -> str:
        """How the press ended, which says what it must have left."""
        assert case.failed_call is not None
        failed = case.failed_call.boundary.name
        if raised(case) is not None:
            return "raised"
        if not notes_in_thread():
            return "whole"
        if (
            failed == "conversations_replies"
            and case.failed_call.kwargs.get("latest") == ASKED
        ):
            return "question not read"
        if not (failed in RESUMING and (case.failed_at or 0) < opened):
            return "reply failed"
        if case.then_call is not None and case.then_call.boundary.name == "chat_update":
            return "note not under the question"
        return "resume failed"

    def every_updated_message_says_what_it_shows(case: Case) -> None:
        assert slack.previews_say_the_same()

    def no_message_is_left_open_unless_slack_refused_to_close_it_twice(
        case: Case,
    ) -> None:
        # A message whose closing Slack refused twice has nothing left to
        # close it.
        only_when(len(case.failed("chat_stopStream")) < 2)
        assert not slack.open

    def no_stream_is_kept_as_open(case: Case) -> None:
        assert not _open_streams

    def the_reaction_comes_off_unless_taking_it_off_failed(case: Case) -> None:
        only_when(not case.failed("reactions_remove"))
        assert not slack.reacted

    def every_response_from_the_agent_is_closed(case: Case) -> None:
        open_bodies, _ = case.result
        assert open_bodies == 0

    def the_press_raises_only_when_a_note_could_not_be_posted(case: Case) -> None:
        only_when(ending(case) == "raised")
        assert case.then_call is not None
        assert case.then_call.boundary.name in ("chat_postMessage", "chat_update")

    def a_note_that_could_not_be_posted_is_there_just_when_its_answer_was_lost(
        case: Case,
    ) -> None:
        only_when(ending(case) == "raised")
        assert len(notes_in_thread()) == lost_note(case), slack.text()

    def a_press_that_leaves_no_note_leaves_the_answer_and_the_whole_reply(
        case: Case,
    ) -> None:
        only_when(ending(case) == "whole")
        # The presser's name only decorates the answer under the
        # question, so one that cannot be read shows as their ID.
        shown = slack.messages[ASKED].replace(PERSON, "alice")
        assert (shown, reply_text(slack)) == (question, reply)

    def a_press_that_failed_without_raising_leaves_one_note(case: Case) -> None:
        only_when(ending(case) not in ("raised", "whole"))
        assert len(notes_in_thread()) == 1, slack.text()

    def the_note_is_there_once_or_twice_when_two_closes_got_no_answer(
        case: Case,
    ) -> None:
        only_when(ending(case) not in ("raised", "whole"))
        text = slack.text()
        assert text.count(the_note()) in notes_left(case), text

    def a_question_that_could_not_be_read_again_is_left_for_another_press(
        case: Case,
    ) -> None:
        # Reading the question's metadata again failed before anything
        # was recorded: the question is left for another press, and the
        # reply's failure note says so in the thread.
        only_when(ending(case) == "question not read")
        note, text = the_note(), slack.text()
        assert note == REPLY_FAILURE_TEXT, text
        assert slack.messages[ASKED] == slack.question, text
        assert reply_text(slack) == note, text

    def a_note_that_cannot_go_under_the_question_is_posted_as_the_replys(
        case: Case,
    ) -> None:
        # The note could not go under the question, so the reply's
        # failure note says the resume failed, in a post of its own.
        only_when(ending(case) == "note not under the question")
        note, text = the_note(), slack.text()
        assert note == REPLY_FAILURE_TEXT, text
        assert note not in slack.messages[ASKED], text

    def a_resume_that_failed_puts_its_note_under_the_question_and_opens_no_reply(
        case: Case,
    ) -> None:
        only_when(ending(case) == "resume failed")
        assert the_note() in slack.messages[ASKED], slack.text()
        assert len(slack.messages) == 1, slack.messages

    def the_note_under_the_question_says_why_the_resume_failed(case: Case) -> None:
        only_when(ending(case) == "resume failed")
        why = reasons(case)
        expected = REASONS[why[0]] if why else RESUME_FAILURE_TEXT
        assert the_note() == expected, slack.text()

    def a_failure_after_the_reply_started_leaves_its_note_in_the_reply(
        case: Case,
    ) -> None:
        only_when(ending(case) == "reply failed")
        assert the_note() not in slack.messages[ASKED], slack.text()

    def the_note_in_the_reply_follows_the_part_that_arrived(case: Case) -> None:
        only_when(ending(case) == "reply failed")
        note = the_note()
        arrived = reply_text(slack).replace(f"\n\n{note}", "").replace(note, "")
        assert reply.startswith(arrived), slack.messages

    def the_note_in_the_reply_says_why_when_the_agent_gave_a_reason(
        case: Case,
    ) -> None:
        only_when(ending(case) == "reply failed")
        note = the_note()
        arrived = reply_text(slack).replace(f"\n\n{note}", "").replace(note, "")
        why = reasons(case)
        only_when(why and arrived)
        assert note == REASONS[why[0]], slack.text()

    check(
        runs,
        every_updated_message_says_what_it_shows,
        no_message_is_left_open_unless_slack_refused_to_close_it_twice,
        no_stream_is_kept_as_open,
        the_reaction_comes_off_unless_taking_it_off_failed,
        every_response_from_the_agent_is_closed,
        the_press_raises_only_when_a_note_could_not_be_posted,
        a_note_that_could_not_be_posted_is_there_just_when_its_answer_was_lost,
        a_press_that_leaves_no_note_leaves_the_answer_and_the_whole_reply,
        a_press_that_failed_without_raising_leaves_one_note,
        the_note_is_there_once_or_twice_when_two_closes_got_no_answer,
        # A press that carries the metadata has nothing to read again.
        *(
            [a_question_that_could_not_be_read_again_is_left_for_another_press]
            if metadata == "fetched"
            else []
        ),
        a_note_that_cannot_go_under_the_question_is_posted_as_the_replys,
        a_resume_that_failed_puts_its_note_under_the_question_and_opens_no_reply,
        the_note_under_the_question_says_why_the_resume_failed,
        a_failure_after_the_reply_started_leaves_its_note_in_the_reply,
        the_note_in_the_reply_follows_the_part_that_arrived,
        the_note_in_the_reply_says_why_when_the_agent_gave_a_reason,
    )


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

    update = Boundary(slack, "chat_update", failures=ANY_SLACK_CALL)
    runs = cases(
        press,
        [*boundaries(slack, agent, FakeS3()), update],
        before=starts_over(slack, agent),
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

    def raised(case: Case) -> Exception | None:
        _, error = case.result
        return error

    def notes_in_thread() -> list[str]:
        text = slack.text()
        return [note for note in notices if note in text]

    def every_updated_message_says_what_it_shows(case: Case) -> None:
        assert slack.previews_say_the_same()

    def nothing_is_left_open_but_what_slack_would_not_close(case: Case) -> None:
        closes = 2 if when == "at once" else 1
        only_when(len(case.failed("chat_stopStream")) < closes)
        assert not slack.open

    def no_stream_is_kept_as_open(case: Case) -> None:
        assert not _open_streams

    def the_reaction_comes_off_unless_taking_it_off_failed(case: Case) -> None:
        only_when(not case.failed("reactions_remove"))
        assert not slack.reacted

    def every_response_from_the_agent_is_closed(case: Case) -> None:
        open_bodies, _ = case.result
        assert open_bodies == 0

    def the_reply_that_arrived_is_part_of_the_reply_the_agent_gave(
        case: Case,
    ) -> None:
        arrived = reply_text(slack)
        for note in notes_in_thread():
            arrived = arrived.replace(f"\n\n{note}", "").replace(note, "")
        assert reply.startswith(arrived), slack.text()

    def the_press_raises_only_when_a_note_could_not_be_posted(case: Case) -> None:
        only_when(raised(case) is not None)
        assert case.then_call is not None
        assert case.then_call.boundary.name in ("chat_postMessage", "chat_update")

    def a_note_that_could_not_be_posted_is_there_just_when_its_answer_was_lost(
        case: Case,
    ) -> None:
        only_when(raised(case) is not None)
        assert len(notes_in_thread()) == lost_note(case), slack.text()

    def a_press_that_does_not_raise_leaves_one_note(case: Case) -> None:
        only_when(raised(case) is None)
        assert len(notes_in_thread()) == 1, slack.text()

    def the_note_is_there_once_or_twice_when_two_closes_got_no_answer(
        case: Case,
    ) -> None:
        only_when(raised(case) is None)
        notes = notes_in_thread()
        only_when(len(notes) == 1)
        [note] = notes
        text = slack.text()
        left = notes_left(case, note_closes_first=when == "midway")
        assert text.count(note) in left, text

    check(
        runs,
        every_updated_message_says_what_it_shows,
        nothing_is_left_open_but_what_slack_would_not_close,
        no_stream_is_kept_as_open,
        the_reaction_comes_off_unless_taking_it_off_failed,
        every_response_from_the_agent_is_closed,
        the_reply_that_arrived_is_part_of_the_reply_the_agent_gave,
        the_press_raises_only_when_a_note_could_not_be_posted,
        a_note_that_could_not_be_posted_is_there_just_when_its_answer_was_lost,
        a_press_that_does_not_raise_leaves_one_note,
        the_note_is_there_once_or_twice_when_two_closes_got_no_answer,
    )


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

    update = Boundary(slack, "chat_update", failures=ANY_SLACK_CALL)
    runs = cases(
        press,
        [*boundaries(slack, agent, FakeS3()), update],
        before=starts_over(slack, agent),
        second_failures=True,
    )
    happy = next(runs)
    shown = dict(slack.messages)
    assert happy.result is None
    assert list(shown) == [ASKED]
    assert shown[ASKED] != slack.question
    assert not any(note in shown[ASKED] for note in NOTES)

    def notes_in_thread() -> list[str]:
        text = slack.text()
        return [note for note in NOTES if note in text]

    def every_updated_message_says_what_it_shows(case: Case) -> None:
        assert slack.previews_say_the_same()

    def nothing_is_resumed(case: Case) -> None:
        assert not case.calls_to("invoke_agent_runtime")

    def the_reaction_comes_off_unless_taking_it_off_failed(case: Case) -> None:
        only_when(not case.failed("reactions_remove"))
        assert not slack.reacted

    def the_press_raises_only_when_a_note_could_not_be_posted(case: Case) -> None:
        only_when(case.result is not None)
        assert case.failed("chat_postMessage")

    def a_note_that_could_not_be_posted_is_there_just_when_its_answer_was_lost(
        case: Case,
    ) -> None:
        only_when(case.result is not None)
        assert len(notes_in_thread()) == lost_note(case), slack.text()

    def a_press_that_leaves_no_note_shows_what_is_wrong(case: Case) -> None:
        only_when(case.result is None)
        only_when(not notes_in_thread())
        assert slack.messages == shown

    def when_it_cannot_be_shown_the_failure_note_says_so_and_the_question_is_left(
        case: Case,
    ) -> None:
        only_when(case.result is None)
        notes = notes_in_thread()
        only_when(notes)
        assert notes == [REPLY_FAILURE_TEXT], slack.text()
        assert slack.messages[ASKED] == slack.question

    def the_note_is_there_once_or_twice_when_two_closes_got_no_answer(
        case: Case,
    ) -> None:
        only_when(case.result is None)
        only_when(notes_in_thread())
        text = slack.text()
        assert text.count(REPLY_FAILURE_TEXT) in notes_left(case), text

    check(
        runs,
        every_updated_message_says_what_it_shows,
        nothing_is_resumed,
        the_reaction_comes_off_unless_taking_it_off_failed,
        the_press_raises_only_when_a_note_could_not_be_posted,
        a_note_that_could_not_be_posted_is_there_just_when_its_answer_was_lost,
        a_press_that_leaves_no_note_shows_what_is_wrong,
        when_it_cannot_be_shown_the_failure_note_says_so_and_the_question_is_left,
        the_note_is_there_once_or_twice_when_two_closes_got_no_answer,
    )
