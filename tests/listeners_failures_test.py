"""What the steps of a reply give and leave when a call they make fails.

Each is one function of `bolt_listeners`, run alone. Slack, the bucket, and
the agent are the fakes of `reply_failures_test`. A step that fails raises:
what the thread is told of it is for the function that answers.
"""

from __future__ import annotations

import asyncio
import json

import aiohttp
import pytest
from cobito import FileOutput, FileToFetch, RotatingChatStream, TextDelta
from footfault import Failure, Patch, Result, check, run
from slack_bolt.context.base_context import BaseContext
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import agent_service, paused_run_service
from app.bolt_listeners import (
    FORM_TOO_LARGE_TEXT,
    PAUSED_RUN_TOO_LARGE_TEXT,
    _with_first,
    fetch_button_message,
    fetch_display_name,
    fetch_file_blocks_for_selections,
    gather_conversation,
    read_interrupted_conversation,
    resume_run,
    stream_agent_reply_to_slack,
    stream_reply_with_interrupt_prompt,
)
from app.converse_logic import ThreadSpan
from app.env import Env, load_env
from app.interrupt_logic import Answer, CollectionState, parse_collection_state
from app.reply_logic import AgentReplyError, FinalReplyError, RunStoppedError
from app.stream_logic import (
    FinalStreamError,
    HeldMessages,
    Interrupt,
    RenderEvent,
    RunStopped,
    StreamError,
)
from tests.reply_failures_test import (
    AGENT_ARN,
    ANY_SLACK_CALL,
    BOT,
    BUSY,
    CHANNEL,
    DOWNLOAD_LASTING,
    DOWNLOAD_PASSING,
    FINISHED,
    IMAGE,
    IMAGE_FILE,
    IMAGE_URL,
    LARGE_SCHEMA,
    PERSON,
    POST,
    QUIET,
    RUN,
    S3_FAILURES,
    TEAM,
    Agent,
    FakeS3,
    FakeSlack,
    download,
    just_started,
    no_wait,
    read_lines,
    response,
    sse,
    text_message,
)

ASKED = "1700000000.000200"


def a_failure_is_raised(result: Result) -> None:
    """For a function that has no way around the one call that failed."""
    assert [result.raised] == [failure.effect for failure in result.failures()]


def env_with(**settings: str) -> Env:
    return load_env(
        {
            "AGENT_ARN": AGENT_ARN,
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_STREAM_BUFFER_SIZE": "1",
            "FILE_INPUT_MODALITIES": "image",
            **settings,
        }
    )


class ThreadSlack(FakeSlack):
    """A thread with the person's post, the question, and what came after."""

    async def conversations_replies(self, **_: object) -> AsyncSlackResponse:
        messages = [
            {"user": PERSON, "ts": POST, "text": "delete it", "files": self.files},
            {"user": BOT, "ts": ASKED, "text": "Sure?"},
            {"user": PERSON, "ts": "1700000000.000300", "text": "wait"},
        ]
        return response({"ok": True, "messages": messages, "has_more": False})


@pytest.mark.parametrize("ts, found", [(ASKED, True), ("1700000000.000201", False)])
def test_fetch_button_message_gives_that_message_and_raises_what_failed(
    ts: str, found: bool
):
    slack = ThreadSlack()

    runs = run(
        fetch_button_message,
        kwargs={"client": slack, "channel_id": CHANNEL, "message_ts": ts},
        patches=[Patch(slack.conversations_replies, failures=ANY_SLACK_CALL)],
    )
    message = next(runs).return_value
    assert (message and message["ts"]) == (ts if found else None)

    # Not finding the message and not being able to look are told apart.
    check(runs, a_failure_is_raised)


def test_fetch_display_name_gives_the_name_or_the_id():
    slack = FakeSlack()

    for result in run(
        fetch_display_name,
        kwargs={"client": slack, "user_id": PERSON},
        patches=[Patch(slack.users_info, failures=ANY_SLACK_CALL)],
        reset=[just_started],
    ):
        assert result.raised is None
        assert result.return_value == (PERSON if result.failures() else "alice")


# How a download that did not succeed is raised.
DOWNLOAD_ERRORS = (SlackApiError, aiohttp.ClientError, TimeoutError)
DOWNLOADING = [
    Patch(
        aiohttp.ClientSession.get,
        fake=download,
        failures=[*DOWNLOAD_PASSING, *DOWNLOAD_LASTING],
    ),
    Patch(asyncio.sleep, fake=no_wait),
]


def one_passing_failure_is_got_past_and_a_lasting_one_is_not(result: Result) -> None:
    """For a function that raises a file it could not download."""
    failures = result.failures(to=aiohttp.ClientSession.get)
    lasting = any(failure in DOWNLOAD_LASTING for failure in failures)
    if lasting or len(result.failures()) == len(failures) == 1:
        assert isinstance(result.raised, DOWNLOAD_ERRORS) == lasting


def test_fetch_file_blocks_gives_every_file_or_raises():
    selections = [
        FileToFetch(
            file_id=file_id,
            url=IMAGE_URL,
            modality="image",
            format="png",
            name=f"{file_id}.png",
            editable=False,
        )
        for file_id in ("F1", "F2")
    ]

    runs = run(
        fetch_file_blocks_for_selections,
        args=["xoxb", selections, None],
        patches=DOWNLOADING,
    )
    assert set(next(runs).return_value) == {"F1", "F2"}

    def what_is_given_is_every_file(result: Result) -> None:
        assert result.raised or set(result.return_value) == {"F1", "F2"}

    check(
        runs,
        what_is_given_is_every_file,
        one_passing_failure_is_got_past_and_a_lasting_one_is_not,
    )


def test_gather_conversation_gives_every_file_and_goes_on_without_a_name():
    slack = FakeSlack()
    post = {"user": PERSON, "ts": POST, "text": "what time is it?"}
    replies = [{**post, "files": [IMAGE_FILE]}]

    runs = run(
        gather_conversation,
        kwargs={
            "env": env_with(),
            "client": slack,
            "file_cache": None,
            "replies": replies,
            "bot_user_id": BOT,
            "bot_token": env_with().slack_bot_token,
            "bot_scopes": ["files:read"],
        },
        patches=[Patch(slack.users_info, failures=ANY_SLACK_CALL), *DOWNLOADING],
        reset=[just_started],
    )
    sent, blocks, names = next(runs).return_value
    assert (sent, {*blocks}, names) == (replies, {IMAGE_FILE["id"]}, {PERSON: "alice"})

    def the_conversation_comes_whole_with_the_names_that_were_read(
        result: Result,
    ) -> None:
        if result.raised is None:
            sent, blocks, names = result.return_value
            assert (sent, {*blocks}) == (replies, {IMAGE_FILE["id"]})
            unread = result.failed_calls(to=slack.users_info)
            assert names.get(PERSON, PERSON) == (PERSON if unread else "alice")

    check(
        runs,
        the_conversation_comes_whole_with_the_names_that_were_read,
        one_passing_failure_is_got_past_and_a_lasting_one_is_not,
    )


def press_context() -> BaseContext:
    return BaseContext(
        channel_id=CHANNEL,
        team_id=TEAM,
        user_id=PERSON,
        bot_user_id=BOT,
        bot_token=env_with().slack_bot_token,
    )


@pytest.mark.parametrize(
    "asked_at, span",
    [(ASKED, None), ("1700000000.000400", ThreadSpan(newest_ts=POST))],
    ids=["asked by an earlier version", "written in since the run started"],
)
def test_read_interrupted_conversation_gives_what_the_run_was_given_or_raises(
    asked_at: str, span: ThreadSpan | None
):
    slack = ThreadSlack()

    runs = run(
        read_interrupted_conversation,
        kwargs={
            "env": env_with(),
            "context": press_context(),
            "client": slack,
            "file_cache": None,
            "channel_id": CHANNEL,
            "thread_ts": POST,
            "message_ts": asked_at,
            "user_id": PERSON,
            "span": span,
        },
        patches=[
            Patch(slack.conversations_replies, failures=ANY_SLACK_CALL),
            Patch(slack.users_info, failures=ANY_SLACK_CALL),
        ],
        reset=[just_started],
    )
    assert "delete it" in json.dumps(next(runs).return_value)

    def a_thread_that_could_not_be_read_is_raised(result: Result) -> None:
        failed = bool(result.failed_calls(to=slack.conversations_replies))
        assert (result.raised is not None) == failed

    def what_came_after_what_the_run_was_given_is_left_out(result: Result) -> None:
        if result.raised is None:
            conversation = json.dumps(result.return_value)
            assert "delete it" in conversation
            assert "Sure?" not in conversation
            assert "wait" not in conversation

    check(
        runs,
        a_thread_that_could_not_be_read_is_raised,
        what_came_after_what_the_run_was_given_is_left_out,
    )


HELD = ({"id": "a-1", "role": "assistant", "toolCalls": [{"id": "c-1"}]},)


def test_resume_run_asks_the_agent_only_with_all_the_run_had(
    monkeypatch: pytest.MonkeyPatch,
):
    agent_service.init_client(region_name="us-west-2")
    slack, agent, s3 = ThreadSlack(), Agent(), FakeS3()
    agent.lines = sse(
        {"type": "RUN_STARTED", **RUN}, *text_message("m", "Ok"), FINISHED
    )
    monkeypatch.setattr(paused_run_service, "_client", lambda: s3)
    s3.objects["paused"] = json.dumps(HELD).encode()
    state = CollectionState(
        pending=("i-1",),
        answers={"i-1": Answer(value="yes", source="option", user=PERSON)},
        agui_thread_id="t",
        agui_messages_key="paused",
        agui_span=ThreadSpan(newest_ts=POST),
    )

    invoked = agent_service._get_client().invoke_agent_runtime
    runs = run(
        resume_run,
        kwargs={
            "env": env_with(PAUSED_RUN_BUCKET="runs"),
            "context": press_context(),
            "client": slack,
            "file_cache": None,
            "channel_id": CHANNEL,
            "thread_ts": POST,
            "message_ts": "1700000000.000400",
            "user_id": PERSON,
            "state": state,
            "session_id": "s-1",
            "runtime_user_id": "slack:T1:U1",
        },
        patches=[
            Patch(s3.get_object, failures=S3_FAILURES),
            Patch(slack.conversations_replies, failures=ANY_SLACK_CALL),
            Patch(slack.users_info, failures=ANY_SLACK_CALL),
            Patch(invoked, fake=agent.invoke, failures=[BUSY]),
            Patch(agent_service._iterate_in_thread, fake=read_lines, failures=[QUIET]),
        ],
        reset=[agent, just_started],
    )
    assert next(runs).return_value == [TextDelta("Ok")]
    assert [body.closed for body in agent.bodies] == [True]
    [request] = agent.requests
    assert "delete it" in request
    assert "wait" not in request

    def a_failure_is_raised_unless_only_a_name_was_lost(result: Result) -> None:
        only_a_name = len(result.failed_calls(to=slack.users_info)) == len(
            result.failed_calls()
        )
        assert (result.raised is None) == only_a_name

    def the_agent_is_asked_once_at_most_with_what_was_held(result: Result) -> None:
        assert len(agent.requests) <= 1
        for request in agent.requests:
            assert json.dumps(HELD[0]["toolCalls"])[1:-1] in request
            assert "delete it" in request

    def no_response_is_left_open(result: Result) -> None:
        assert all(body.closed for body in agent.bodies)

    check(
        runs,
        a_failure_is_raised_unless_only_a_name_was_lost,
        the_agent_is_asked_once_at_most_with_what_was_held,
        no_response_is_left_open,
    )


class Events:
    """The render events of a reply, given one by one."""

    def __init__(self, *events: RenderEvent) -> None:
        self.events = events
        self.given = 0

    def __aiter__(self) -> Events:
        return self

    async def __anext__(self) -> RenderEvent:
        if self.given == len(self.events):
            raise StopAsyncIteration
        self.given += 1
        return self.events[self.given - 1]


def streamer_on(slack: FakeSlack) -> RotatingChatStream:
    return RotatingChatStream(
        slack,
        channel=CHANNEL,
        thread_ts=POST,
        recipient_team_id=TEAM,
        recipient_user_id=PERSON,
        buffer_size=1,
    )


def streaming(slack: FakeSlack) -> list[Patch]:
    return [
        Patch(slack.chat_startStream, failures=ANY_SLACK_CALL),
        Patch(slack.chat_appendStream, failures=ANY_SLACK_CALL),
        Patch(slack.chat_stopStream, failures=ANY_SLACK_CALL),
    ]


QUESTION = Interrupt(id="i-1", name="delete_file", reason="Delete it?")
FORM = Interrupt(
    id="i-2",
    name="details",
    reason={"message": "Fill in the details."},
    form_schema=LARGE_SCHEMA,
)
PARTS: list[RenderEvent] = [TextDelta("Part 0. "), TextDelta("Part 1. ")]


# What an agent ends its reply with when it fails, and how that is raised.
ENDED_WITH: dict[Failure, type[Exception]] = {
    Failure(StreamError("x"), label="an error"): AgentReplyError,
    Failure(FinalStreamError("x"), label="a final error"): FinalReplyError,
    Failure(RunStopped("x"), label="a stop"): RunStoppedError,
}


def test_stream_agent_reply_gives_the_questions_or_raises_what_ended_the_reply():
    slack = FakeSlack()
    streamer = streamer_on(slack)
    chart = FileOutput(name="chart.png", data=IMAGE)
    events = Events(PARTS[0], chart, PARTS[1], QUESTION, HeldMessages(HELD))
    runs = run(
        stream_agent_reply_to_slack,
        kwargs={"streamer": streamer, "events": events},
        patches=[
            *streaming(slack),
            Patch(slack.files_upload_v2, failures=ANY_SLACK_CALL),
            Patch(Events.__anext__, failures=[*ENDED_WITH]),
        ],
        reset=[slack, streamer, events, just_started],
    )
    assert next(runs).return_value == ([QUESTION], HELD)
    assert slack.text() == "Part 0. Part 1. "
    assert slack.uploaded == [(chart.name, chart.data)]
    assert not slack.open

    def a_slack_call_that_failed_is_raised(result: Result) -> None:
        if not result.failed_calls(to=Events.__anext__):
            assert result.raised in [failure.effect for failure in result.failures()]

    def an_agents_error_is_raised_as_its_kind(result: Result) -> None:
        for failure in result.failures(to=Events.__anext__):
            assert type(result.raised) is ENDED_WITH[failure]

    def what_the_thread_shows_is_the_start_of_the_reply(result: Result) -> None:
        assert "Part 0. Part 1. ".startswith(slack.text())

    check(
        runs,
        a_slack_call_that_failed_is_raised,
        an_agents_error_is_raised_as_its_kind,
        what_the_thread_shows_is_the_start_of_the_reply,
    )


# More than a question's metadata can keep, so it goes to the bucket.
LARGE_HELD = ({"id": "a-1", "role": "assistant", "content": "x" * 20_000},)


@pytest.mark.parametrize(
    "asked, held, says",
    [(QUESTION, LARGE_HELD, "Delete it?"), (FORM, (), FORM_TOO_LARGE_TEXT)],
    ids=["a question", "a form too large to keep"],
)
def test_stream_reply_asks_after_the_reply_and_says_when_its_run_is_not_kept(
    asked: Interrupt,
    held: tuple[dict, ...],
    says: str,
    monkeypatch: pytest.MonkeyPatch,
):
    slack, s3 = FakeSlack(), FakeS3()
    monkeypatch.setattr(paused_run_service, "_client", lambda: s3)
    asking: list[dict[str, object]] = []

    async def post(**kwargs: object) -> AsyncSlackResponse:
        asking.append(kwargs)
        return await FakeSlack.chat_postMessage(slack, **kwargs)

    streamer, events = streamer_on(slack), Events(*PARTS, asked, HeldMessages(held))
    runs = run(
        stream_reply_with_interrupt_prompt,
        kwargs={
            "env": env_with(PAUSED_RUN_BUCKET="runs"),
            "client": slack,
            "channel_id": CHANNEL,
            "thread_ts": POST,
            "streamer": streamer,
            "events": events,
            "session_id": "s-1",
            "agui_thread_id": "t",
            "span": ThreadSpan(newest_ts=POST),
        },
        patches=[
            *streaming(slack),
            Patch(slack.chat_postMessage, fake=post, failures=ANY_SLACK_CALL),
            Patch(s3.put_object, failures=S3_FAILURES),
        ],
        reset=[slack, s3, asking, streamer, events, just_started],
    )
    next(runs)
    assert says in slack.text()
    assert PAUSED_RUN_TOO_LARGE_TEXT not in json.dumps(asking)
    if asked is QUESTION:
        state = parse_collection_state(asking[0])
        assert state is not None
        assert state.agui_span == ThreadSpan(newest_ts=POST)

    def a_failed_slack_call_is_raised_and_a_failed_store_is_not(result: Result) -> None:
        stored = len(result.failed_calls(to=s3.put_object))
        assert (result.raised is None) == (stored == len(result.failed_calls()))

    def nothing_is_asked_before_the_reply_is_whole(result: Result) -> None:
        if asking:
            assert slack.text().startswith("Part 0. Part 1. ")
            assert not slack.open

    def a_question_whose_run_was_not_stored_says_so(result: Result) -> None:
        if result.failed_calls(to=s3.put_object) and asking:
            assert PAUSED_RUN_TOO_LARGE_TEXT in json.dumps(asking)

    check(
        runs,
        a_failed_slack_call_is_raised_and_a_failed_store_is_not,
        # Without a run to store, any failure ends the reply unasked.
        *(
            [
                nothing_is_asked_before_the_reply_is_whole,
                a_question_whose_run_was_not_stored_says_so,
            ]
            if held
            else []
        ),
    )


def test_with_first_gives_the_first_event_then_the_rest_up_to_what_failed():
    rest = Events(*PARTS)
    broken = Failure(TimeoutError())
    for result in run(
        _with_first,
        args=[QUESTION, rest],
        patches=[Patch(Events.__anext__, failures=[broken])],
        reset=[rest],
    ):
        assert [result.raised] == ([f.effect for f in result.failures()] or [None])
        assert result.return_value == [QUESTION, *PARTS[: rest.given]]
