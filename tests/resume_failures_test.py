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
from footfault import Failure, Patch, Result, check, run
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
    patches,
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

    update = Patch(slack.chat_update, failures=ANY_SLACK_CALL)
    # The thread has no files, so the bucket is never asked.
    runs = run(
        press,
        [*patches(slack, agent, FakeS3()), update],
        reset=[slack, agent, just_started],
    )
    happy = next(runs)
    whole = dict(slack.messages)
    question, reply = whole[ASKED], reply_text(slack)
    invoke = agent_service._get_client().invoke_agent_runtime
    for function in (slack.chat_update, slack.chat_startStream, invoke):
        assert happy.calls(to=function)
    # The calls of the resume itself: reading the thread, then the agent.
    resuming = (slack.conversations_replies, invoke, agent_service._iterate_in_thread)
    assert question != slack.question
    assert len(whole) == 2
    assert not any(note in "".join(whole.values()) for note in NOTES)
    assert happy.return_value == (0, None)
    if answer == "form":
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

    def raised(result: Result) -> Exception | None:
        _, error = result.return_value
        return error

    def notes_in_thread() -> list[str]:
        text = slack.text()
        return [note for note in NOTES if note in text]

    def the_note() -> str:
        """The note of a run that left one."""
        notes = notes_in_thread()
        assert len(notes) == 1, slack.text()
        return notes[0]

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
        if raised(result) is not None:
            return "raised"
        if not notes_in_thread():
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

    def every_updated_message_says_what_it_shows(result: Result) -> None:
        assert slack.previews_say_the_same()

    def no_message_is_left_open_unless_slack_refused_to_close_it_twice(
        result: Result,
    ) -> None:
        # A message whose closing Slack refused twice has nothing left to
        # close it.
        if len(result.failed_calls(to=slack.chat_stopStream)) < 2:
            assert not slack.open

    def no_stream_is_kept_as_open(result: Result) -> None:
        assert not _open_streams

    def the_reaction_comes_off_unless_taking_it_off_failed(result: Result) -> None:
        if not result.failed_calls(to=slack.reactions_remove):
            assert not slack.reacted

    def every_response_from_the_agent_is_closed(result: Result) -> None:
        open_bodies, _ = result.return_value
        assert open_bodies == 0

    def the_press_raises_only_when_a_note_could_not_be_posted(result: Result) -> None:
        if ending(result) == "raised":
            assert result.failed_calls()[-1] is not None
            assert result.failed_calls(
                to=slack.chat_postMessage
            ) or result.failed_calls(to=slack.chat_update)

    def a_press_that_raised_leaves_no_note(
        result: Result,
    ) -> None:
        if ending(result) == "raised":
            assert not notes_in_thread(), slack.text()

    def a_press_that_leaves_no_note_leaves_the_answer_and_the_whole_reply(
        result: Result,
    ) -> None:
        if ending(result) == "whole":
            # The presser's name only decorates the answer under the
            # question, so one that cannot be read shows as their ID.
            shown = slack.messages[ASKED].replace(PERSON, "alice")
            assert (shown, reply_text(slack)) == (question, reply)

    def a_press_that_failed_without_raising_leaves_one_note(result: Result) -> None:
        if ending(result) not in ("raised", "whole"):
            assert len(notes_in_thread()) == 1, slack.text()

    def the_note_is_left_once(
        result: Result,
    ) -> None:
        if ending(result) not in ("raised", "whole"):
            text = slack.text()
            assert text.count(the_note()) in notes_left(slack, result), text

    def a_question_that_could_not_be_read_again_is_left_for_another_press(
        result: Result,
    ) -> None:
        # Reading the question's metadata again failed before anything
        # was recorded: the question is left for another press, and the
        # reply's failure note says so in the thread.
        if ending(result) == "question not read":
            note, text = the_note(), slack.text()
            assert note == REPLY_FAILURE_TEXT, text
            assert slack.messages[ASKED] == slack.question, text
            assert reply_text(slack) == note, text

    def a_note_that_cannot_go_under_the_question_is_posted_as_the_replys(
        result: Result,
    ) -> None:
        # The note could not go under the question, so the reply's
        # failure note says the resume failed, in a post of its own.
        if ending(result) == "note not under the question":
            note, text = the_note(), slack.text()
            assert note == REPLY_FAILURE_TEXT, text
            assert note not in slack.messages[ASKED], text

    def a_resume_that_failed_puts_its_note_under_the_question_and_opens_no_reply(
        result: Result,
    ) -> None:
        if ending(result) == "resume failed":
            assert the_note() in slack.messages[ASKED], slack.text()
            assert len(slack.messages) == 1, slack.messages

    def the_note_under_the_question_says_why_the_resume_failed(result: Result) -> None:
        if ending(result) == "resume failed":
            why = reasons(result)
            expected = REASONS[why[0]] if why else RESUME_FAILURE_TEXT
            assert the_note() == expected, slack.text()

    def a_failure_after_the_reply_started_leaves_its_note_in_the_reply(
        result: Result,
    ) -> None:
        if ending(result) == "reply failed":
            assert the_note() not in slack.messages[ASKED], slack.text()

    def the_note_in_the_reply_follows_the_part_that_arrived(result: Result) -> None:
        if ending(result) == "reply failed":
            note = the_note()
            arrived = reply_text(slack).replace(f"\n\n{note}", "").replace(note, "")
            assert reply.startswith(arrived), slack.messages

    def the_note_in_the_reply_says_why_when_the_agent_gave_a_reason(
        result: Result,
    ) -> None:
        if ending(result) == "reply failed":
            note = the_note()
            arrived = reply_text(slack).replace(f"\n\n{note}", "").replace(note, "")
            why = reasons(result)
            if why and arrived:
                assert note == REASONS[why[0]], slack.text()

    check(
        runs,
        every_updated_message_says_what_it_shows,
        no_message_is_left_open_unless_slack_refused_to_close_it_twice,
        no_stream_is_kept_as_open,
        the_reaction_comes_off_unless_taking_it_off_failed,
        every_response_from_the_agent_is_closed,
        the_press_raises_only_when_a_note_could_not_be_posted,
        a_press_that_raised_leaves_no_note,
        a_press_that_leaves_no_note_leaves_the_answer_and_the_whole_reply,
        a_press_that_failed_without_raising_leaves_one_note,
        the_note_is_left_once,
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

    update = Patch(slack.chat_update, failures=ANY_SLACK_CALL)
    runs = run(
        press,
        [*patches(slack, agent, FakeS3()), update],
        reset=[slack, agent, just_started],
    )
    happy = next(runs)
    assert happy.return_value == (0, None)
    if when == "at once":
        assert RUN_STOPPED_TEXT in slack.messages[ASKED]
        assert reply_text(slack) == ""
        reply = ""
    else:
        assert RUN_STOPPED_TEXT not in slack.messages[ASKED]
        reply = reply_text(slack).removesuffix(f"\n\n{RUN_STOPPED_TEXT}")
        assert reply == "Part 0. "
    notices = (*NOTES, RUN_STOPPED_TEXT)

    def raised(result: Result) -> Exception | None:
        _, error = result.return_value
        return error

    def notes_in_thread() -> list[str]:
        text = slack.text()
        return [note for note in notices if note in text]

    def every_updated_message_says_what_it_shows(result: Result) -> None:
        assert slack.previews_say_the_same()

    def nothing_is_left_open_but_what_slack_would_not_close(result: Result) -> None:
        closes = 2 if when == "at once" else 1
        if len(result.failed_calls(to=slack.chat_stopStream)) < closes:
            assert not slack.open

    def no_stream_is_kept_as_open(result: Result) -> None:
        assert not _open_streams

    def the_reaction_comes_off_unless_taking_it_off_failed(result: Result) -> None:
        if not result.failed_calls(to=slack.reactions_remove):
            assert not slack.reacted

    def every_response_from_the_agent_is_closed(result: Result) -> None:
        open_bodies, _ = result.return_value
        assert open_bodies == 0

    def the_reply_that_arrived_is_part_of_the_reply_the_agent_gave(
        result: Result,
    ) -> None:
        arrived = reply_text(slack)
        for note in notes_in_thread():
            arrived = arrived.replace(f"\n\n{note}", "").replace(note, "")
        assert reply.startswith(arrived), slack.text()

    def the_press_raises_only_when_a_note_could_not_be_posted(result: Result) -> None:
        if raised(result) is not None:
            assert result.failed_calls()[-1] is not None
            assert result.failed_calls(
                to=slack.chat_postMessage
            ) or result.failed_calls(to=slack.chat_update)

    def a_press_that_raised_leaves_no_note(
        result: Result,
    ) -> None:
        if raised(result) is not None:
            assert not notes_in_thread(), slack.text()

    def a_press_that_does_not_raise_leaves_one_note(result: Result) -> None:
        if raised(result) is None:
            assert len(notes_in_thread()) == 1, slack.text()

    def the_note_is_left_once(
        result: Result,
    ) -> None:
        if raised(result) is None:
            notes = notes_in_thread()
            if len(notes) == 1:
                [note] = notes
                text = slack.text()
                left = notes_left(slack, result)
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
        a_press_that_raised_leaves_no_note,
        a_press_that_does_not_raise_leaves_one_note,
        the_note_is_left_once,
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

    update = Patch(slack.chat_update, failures=ANY_SLACK_CALL)
    runs = run(
        press,
        [*patches(slack, agent, FakeS3()), update],
        reset=[slack, agent, just_started],
    )
    happy = next(runs)
    shown = dict(slack.messages)
    assert happy.return_value is None
    assert list(shown) == [ASKED]
    assert shown[ASKED] != slack.question
    assert not any(note in shown[ASKED] for note in NOTES)

    def notes_in_thread() -> list[str]:
        text = slack.text()
        return [note for note in NOTES if note in text]

    def every_updated_message_says_what_it_shows(result: Result) -> None:
        assert slack.previews_say_the_same()

    def nothing_is_resumed(result: Result) -> None:
        assert not result.calls(to=agent_service._get_client().invoke_agent_runtime)

    def the_reaction_comes_off_unless_taking_it_off_failed(result: Result) -> None:
        if not result.failed_calls(to=slack.reactions_remove):
            assert not slack.reacted

    def the_press_raises_only_when_a_note_could_not_be_posted(result: Result) -> None:
        if result.return_value is not None:
            assert result.failed_calls(to=slack.chat_postMessage)

    def a_press_that_raised_leaves_no_note(
        result: Result,
    ) -> None:
        if result.return_value is not None:
            assert not notes_in_thread(), slack.text()

    def a_press_that_leaves_no_note_shows_what_is_wrong(result: Result) -> None:
        if result.return_value is None and not notes_in_thread():
            assert slack.messages == shown

    def when_it_cannot_be_shown_the_failure_note_says_so_and_the_question_is_left(
        result: Result,
    ) -> None:
        if result.return_value is None:
            notes = notes_in_thread()
            if notes:
                assert notes == [REPLY_FAILURE_TEXT], slack.text()
                assert slack.messages[ASKED] == slack.question

    def the_note_is_left_once(
        result: Result,
    ) -> None:
        if result.return_value is None and notes_in_thread():
            text = slack.text()
            assert text.count(REPLY_FAILURE_TEXT) == 1, text

    check(
        runs,
        every_updated_message_says_what_it_shows,
        nothing_is_resumed,
        the_reaction_comes_off_unless_taking_it_off_failed,
        the_press_raises_only_when_a_note_could_not_be_posted,
        a_press_that_raised_leaves_no_note,
        a_press_that_leaves_no_note_shows_what_is_wrong,
        when_it_cannot_be_shown_the_failure_note_says_so_and_the_question_is_left,
        the_note_is_left_once,
    )
