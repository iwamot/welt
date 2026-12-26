"""What a reply leaves in its thread when a call it makes fails.

`answer_in_thread` runs here as it runs for a post: it reads the thread and
the names in it from Slack, invokes the agent on AgentCore Runtime, and
streams the reply back. Slack is a fake that keeps the thread's state, the
agent's reply is a fixed stream of AG-UI events. When the thread has an
image, it is downloaded from a fake of Slack's file host and kept in a fake
bucket. Each run fails one of the calls, at every position and in every way
that call can fail, and, once more, each call that failure brought about,
such as a resend to the agent or the post of the failure note.

Whatever fails, no streamed message may be left open unless Slack refused
to close it twice, the reaction that went on must come off unless taking it
off is what failed, and every response from the agent must be closed by the
time the handler returns, not left for the event loop to close once nothing
refers to it. The reply raises only when its failure note could not be
posted, and then the thread holds the part that arrived. Otherwise the
thread must end with either the whole reply or the part that arrived
followed by one note, and the note says what ended the reply: the agent
went quiet, was busy, or could not be reached, or the reply failed. One
failure before anything arrived is sent again unless no other try can avoid
it, so it leaves the whole reply; a thread of one post has nothing to cut
for a third try. The agent is never asked without the image: a download
that fails for good fails the reply before it starts, and the bucket keeps
only the image as downloaded.
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Self

import aiohttp
import pytest
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    ReadTimeoutError,
    ResponseStreamingError,
)
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT, DisplayNames, S3FileCache, _files
from cobito._file_cache import GetObjectResponse
from cobito._stream import _open_streams
from footfault import (
    Boundary,
    Case,
    Failure,
    cases,
    check,
    only_when,
    raises,
    restores,
    returns,
)
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import agent_service, bolt_listeners
from app.bolt_listeners import (
    AGENT_BUSY_TEXT,
    AGENT_UNREACHABLE_TEXT,
    FORM_TOO_LARGE_TEXT,
    RUN_STOPPED_TEXT,
    answer_in_thread,
)
from app.env import load_env
from app.interrupt_logic import build_fallback_text

TEAM = "T0AAA0001"
CHANNEL = "C0AAA0001"
PERSON = "U0AAA0001"
BOT = "U0BOT0001"
POST = "1700000000.000100"
AGENT_ARN = (
    "arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/my_agent-abcdefghij"
)
NOTES = (REPLY_FAILURE_TEXT, TIMEOUT_TEXT, AGENT_BUSY_TEXT, AGENT_UNREACHABLE_TEXT)
BUCKET = "files"
IMAGE_URL = "https://files.slack.com/files-pri/T0AAA0001-F0IMAGE01/clock.png"
IMAGE = b"\x89PNG\r\n\x1a\n a clock"
# The image as the thread shows it, fixed so that it may be kept.
IMAGE_FILE = {
    "id": "F0IMAGE01",
    "name": "clock.png",
    "mimetype": "image/png",
    "size": len(IMAGE),
    "url_private": IMAGE_URL,
    "editable": False,
}


def response(data: dict[str, object]) -> AsyncSlackResponse:
    return AsyncSlackResponse(
        client=None,
        http_verb="POST",
        api_url="https://slack.com/api/",
        req_args={},
        data=data,
        headers={},
        status_code=200,
    )


def slack_error(reason: str) -> SlackApiError:
    return SlackApiError(reason, response({"ok": False, "error": reason}))


class FakeSlack(AsyncWebClient):
    """The thread as Slack keeps it, changed only by calls that succeed.

    The SDK's own `chat_stream` helper runs on it unchanged.
    """

    def __init__(self) -> None:
        super().__init__()
        self.messages: dict[str, str] = {}
        self.previews: dict[str, str] = {}
        self.open: set[str] = set()
        self.reacted = False
        self.files: list[dict[str, object]] = []

    def text(self) -> str:
        """What the bot's messages in the thread say, oldest first."""
        return "".join(self.messages.values())

    async def conversations_replies(self, **_: object) -> AsyncSlackResponse:
        post = {
            "type": "message",
            "user": PERSON,
            "ts": POST,
            "text": f"<@{BOT}> what time is it?",
            "files": self.files,
        }
        return response({"ok": True, "messages": [post], "has_more": False})

    async def users_info(self, **kwargs: object) -> AsyncSlackResponse:
        user = {"id": kwargs.get("user"), "name": "alice", "profile": {}}
        return response({"ok": True, "user": user})

    async def chat_startStream(self, **kwargs: object) -> AsyncSlackResponse:
        ts = self._next_ts()
        self.messages[ts] = markdown(kwargs.get("chunks"))
        self.open.add(ts)
        return response({"ok": True, "ts": ts})

    async def chat_appendStream(self, **kwargs: object) -> AsyncSlackResponse:
        ts = self._open(kwargs.get("ts"))
        self.messages[ts] += markdown(kwargs.get("chunks"))
        return response({"ok": True, "ts": ts})

    async def chat_stopStream(self, **kwargs: object) -> AsyncSlackResponse:
        ts = self._open(kwargs.get("ts"))
        self.messages[ts] += markdown(kwargs.get("chunks"))
        self.open.discard(ts)
        return response({"ok": True, "ts": ts})

    async def chat_postMessage(self, **kwargs: object) -> AsyncSlackResponse:
        ts = self._next_ts()
        self.messages[ts] = str(kwargs.get("text"))
        return response({"ok": True, "ts": ts})

    async def chat_update(self, **kwargs: object) -> AsyncSlackResponse:
        ts, blocks = kwargs.get("ts"), kwargs.get("blocks")
        assert isinstance(ts, str)
        assert isinstance(blocks, list)
        # The thread shows the blocks; the text is for where they cannot be.
        self.messages[ts] = build_fallback_text(blocks, default="")
        self.previews[ts] = str(kwargs.get("text"))
        return response({"ok": True, "ts": ts})

    def previews_say_the_same(self) -> bool:
        """Whether the text of each updated message says what it shows."""
        return self.previews.items() <= self.messages.items()

    async def reactions_add(self, **_: object) -> AsyncSlackResponse:
        self.reacted = True
        return response({"ok": True})

    async def reactions_remove(self, **_: object) -> AsyncSlackResponse:
        self.reacted = False
        return response({"ok": True})

    def _next_ts(self) -> str:
        return f"1700000001.{len(self.messages):06d}"

    def _open(self, ts: object) -> str:
        if not isinstance(ts, str) or ts not in self.open:
            raise slack_error("message_not_in_streaming_state")
        return ts


def markdown(chunks: object) -> str:
    """The Markdown text the chunks of a stream call carry."""
    if not isinstance(chunks, list):
        return ""
    return "".join(
        str(getattr(chunk, "text", ""))
        for chunk in chunks
        if getattr(chunk, "type", None) == "markdown_text"
    )


class Body:
    """The streamed body of an agent's response."""

    def __init__(self, lines: list[bytes]) -> None:
        self.lines = lines
        self.closed = False

    def iter_lines(self) -> Iterator[bytes]:
        return iter(self.lines)

    def close(self) -> None:
        self.closed = True


class Agent:
    """The responses the agent has given, each a stream of the same reply."""

    def __init__(self) -> None:
        self.lines: list[bytes] = []
        self.bodies: list[Body] = []
        self.requests: list[str] = []

    def invoke(self, **kwargs: object) -> dict[str, object]:
        self.requests.append(str(kwargs.get("payload")))
        body = Body(self.lines)
        self.bodies.append(body)
        return {"response": body}


async def read_lines(items: Iterator[bytes]) -> AsyncIterator[bytes]:
    """Each line of a response, as the read of it gives it."""
    for item in items:
        yield item


def sse(*events: dict[str, object]) -> list[bytes]:
    return [f"data: {json.dumps(event)}\n".encode() for event in events]


def client_error(status: int, code: str) -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": code},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "InvokeAgentRuntime",
    )


ENDPOINT = "https://bedrock-agentcore.us-west-2.amazonaws.com"

# How any Slack call fails: Slack answers with an error, the connection
# drops again after the SDK's one retry, or the call times out.
ANY_SLACK_CALL = [
    raises(lambda: slack_error("internal_error")),
    raises(lambda: aiohttp.ServerDisconnectedError()),
    raises(lambda: TimeoutError()),
]
# A message that is full refuses what would make it longer.
FULL = raises(lambda: slack_error("msg_too_long"))
MARKERS = ("reactions_add", "reactions_remove")
# Slack does the call, and its answer is lost on the way back.
LOST = raises(TimeoutError, answered=True)


def notes_left(case: Case, *, note_closes_first: bool = False) -> tuple[int, ...]:
    """How many notes a failed reply may leave: one, or two once two of its
    closes got no answer, since either may be the one that went through,
    and the note is posted rather than left out. When the reply's first
    close is the one with the note, as for a run the agent stopped, two
    failed closes leave two notes unless Slack refused the first: the note
    may be in the message, or in the new one it rolled over to, and is
    posted as well."""
    answered = (ANY_SLACK_CALL[0], FULL)
    closes = [call.failure for call in case.failed("chat_stopStream")]
    if note_closes_first:
        unknown = len(closes) == 2 and closes[0] is not ANY_SLACK_CALL[0]
    else:
        unknown = len([f for f in closes if f not in answered]) >= 2
    return (1, 2) if unknown else (1,)


# How the agent fails, and the note each failure ends on. The read timeout
# bounds the silence between chunks, so it fires while the agent says nothing.
QUIET = raises(lambda: ReadTimeoutError(endpoint_url=ENDPOINT))
BUSY = raises(lambda: client_error(429, "ThrottlingException"))
FORBIDDEN = raises(lambda: client_error(403, "AccessDeniedException"))
MISSING = raises(lambda: EndpointConnectionError(endpoint_url=ENDPOINT))
BROKEN = raises(lambda: client_error(500, "RuntimeClientError"))
CUT_OFF = raises(
    lambda: ResponseStreamingError(error="Connection broken: IncompleteRead")
)
# Another try cannot get past the agent's silence or refusal, so each ends
# the reply on a note of its own. Any other failure, when it ends the reply,
# ends it on REPLY_FAILURE_TEXT.
FINAL_NOTES: dict[Failure, str] = {
    QUIET: TIMEOUT_TEXT,
    BUSY: AGENT_BUSY_TEXT,
    FORBIDDEN: AGENT_UNREACHABLE_TEXT,
    MISSING: AGENT_UNREACHABLE_TEXT,
}
# What another try may get past, so it is sent again when nothing arrived.
RESENDABLE = (BROKEN, CUT_OFF)


class Download:
    """What Slack's file host answers one download with."""

    def __init__(self, status: int, content_type: str, content: bytes) -> None:
        self.status = status
        self.headers = {"Content-Type": content_type}
        self._content = content

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    async def read(self) -> bytes:
        return self._content


def download(_session: aiohttp.ClientSession, url: str, **_: object) -> Download:
    assert url == IMAGE_URL
    return Download(200, "image/png", IMAGE)


class S3Error(Exception):
    """An S3 call's failure, carrying its code as botocore's ClientError does."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class S3Body:
    def __init__(self, content: bytes) -> None:
        self._content = content

    def read(self) -> bytes:
        return self._content


class FakeS3:
    """A bucket that keeps what it is given."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def get_object(self, **kwargs: str) -> GetObjectResponse:
        content = self.objects.get(kwargs["Key"])
        if content is None:
            raise S3Error("NoSuchKey")
        return {"Body": S3Body(content)}

    def put_object(self, **kwargs: str | bytes) -> object:
        content = kwargs["Body"]
        assert isinstance(content, bytes)
        self.objects[str(kwargs["Key"])] = content
        return {}


def answer_with(status: int, content_type: str = "text/plain") -> Failure:
    return returns(
        f"{status} {content_type}", lambda: Download(status, content_type, b"")
    )


# How a download fails in a way another attempt clears: the connection fails
# or goes silent, Slack asks to slow down, or it has a bad moment.
DOWNLOAD_PASSING = [
    raises(lambda: aiohttp.ClientConnectionError("connection reset")),
    raises(lambda: TimeoutError()),
    answer_with(429),
    answer_with(503),
]
# How a download fails for good: the bot may not read the file, or Slack
# answers with its sign-in page. The reply fails rather than go on without
# the file.
DOWNLOAD_LASTING = [answer_with(403), answer_with(200, "text/html")]
# How an S3 call fails: the bucket refuses it, or it cannot be reached.
S3_FAILURES = [
    raises(lambda: S3Error("AccessDenied")),
    raises(lambda: ConnectionError("endpoint unreachable")),
]


def boundaries(slack: FakeSlack, agent: Agent, s3: FakeS3) -> list[Boundary]:
    return [
        Boundary(slack, "conversations_replies", failures=ANY_SLACK_CALL),
        Boundary(slack, "users_info", failures=ANY_SLACK_CALL),
        Boundary(slack, "chat_startStream", failures=ANY_SLACK_CALL),
        Boundary(slack, "chat_appendStream", failures=[*ANY_SLACK_CALL, FULL]),
        Boundary(slack, "chat_stopStream", failures=[*ANY_SLACK_CALL, FULL, LOST]),
        Boundary(slack, "chat_postMessage", failures=[*ANY_SLACK_CALL, LOST]),
        *(Boundary(slack, name, failures=[*ANY_SLACK_CALL, LOST]) for name in MARKERS),
        Boundary(
            agent_service._get_client(),
            "invoke_agent_runtime",
            answer=agent.invoke,
            failures=[QUIET, BUSY, FORBIDDEN, MISSING, BROKEN],
        ),
        Boundary(
            agent_service,
            "_iterate_in_thread",
            answer=read_lines,
            failures=[QUIET, CUT_OFF],
        ),
        Boundary(
            aiohttp.ClientSession,
            "get",
            answer=download,
            failures=[*DOWNLOAD_PASSING, *DOWNLOAD_LASTING],
        ),
        Boundary(s3, "get_object", failures=S3_FAILURES),
        Boundary(s3, "put_object", failures=S3_FAILURES),
    ]


def text_message(message_id: str, *deltas: str) -> list[dict[str, object]]:
    start: dict[str, object] = {
        "type": "TEXT_MESSAGE_START",
        "messageId": message_id,
        "role": "assistant",
    }
    contents: list[dict[str, object]] = [
        {"type": "TEXT_MESSAGE_CONTENT", "messageId": message_id, "delta": delta}
        for delta in deltas
    ]
    end: dict[str, object] = {"type": "TEXT_MESSAGE_END", "messageId": message_id}
    return [start, *contents, end]


RUN = {"threadId": "t", "runId": "r"}
FINISHED = {"type": "RUN_FINISHED", **RUN}
QUESTION = {
    "id": "i-1",
    "reason": "tool_call",
    "message": "Approve call to delete_file?",
    "responseSchema": {
        "type": "object",
        "properties": {"approved": {"type": "boolean"}},
        "required": ["approved"],
    },
}

# A form whose schema is more than a question's metadata can keep.
LARGE_FORM = {
    "id": "i-2",
    "reason": "details",
    "message": "Fill in the details.",
    "responseSchema": {
        "type": "object",
        "properties": {
            f"field_{n}": {"type": "string", "title": f"Field {n}" + "." * 200}
            for n in range(25)
        },
    },
}

SCENARIOS: dict[str, list[dict[str, object]]] = {
    "text": [
        {"type": "RUN_STARTED", **RUN},
        *text_message("m1", "It is ", "half past ", "nine."),
        FINISHED,
    ],
    "tool": [
        {"type": "RUN_STARTED", **RUN},
        *text_message("m1", "Let me check."),
        {"type": "TOOL_CALL_START", "toolCallId": "c1", "toolCallName": "now"},
        {"type": "TOOL_CALL_END", "toolCallId": "c1"},
        {"type": "TOOL_CALL_RESULT", "toolCallId": "c1", "content": "09:30"},
        *text_message("m2", "It is 09:30."),
        FINISHED,
    ],
    "question": [
        {"type": "RUN_STARTED", **RUN},
        *text_message("m1", "I need your approval."),
        {**FINISHED, "outcome": {"type": "interrupt", "interrupts": [QUESTION]}},
    ],
    "large form": [
        {"type": "RUN_STARTED", **RUN},
        *text_message("m1", "I need some details."),
        {**FINISHED, "outcome": {"type": "interrupt", "interrupts": [LARGE_FORM]}},
    ],
    "stopped": [
        {"type": "RUN_STARTED", **RUN},
        *text_message("m1", "It is ", "half past "),
        {**FINISHED, "outcome": {"type": "cancelled"}},
    ],
}


def starts_over(fake: object, *more: object) -> Callable[[], None]:
    """Make a `before` that leaves the fakes as they are now, and Welt as if it
    had just started."""
    put_back = restores(fake, *more)

    def before() -> None:
        put_back()
        _open_streams.clear()
        # The names are kept for the life of the process; every run reads
        # them again, so its calls line up with the first run's.
        bolt_listeners._names = DisplayNames()

    return before


@pytest.mark.parametrize("files", [[], [IMAGE_FILE]], ids=["no file", "an image"])
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_one_failed_call_leaves_the_reply_or_a_note_and_nothing_open(
    scenario: str, files: list[dict[str, object]], monkeypatch: pytest.MonkeyPatch
):
    env = load_env(
        {
            "AGENT_ARN": AGENT_ARN,
            "SLACK_BOT_TOKEN": "xoxb-test",
            # Every append reaches Slack on its own, so the reply can fail
            # between its parts.
            "SLACK_STREAM_BUFFER_SIZE": "1",
            "FILE_INPUT_MODALITIES": "image",
            "FILE_BUCKET": BUCKET,
        }
    )
    monkeypatch.setattr(_files, "retry_delay_seconds", lambda _: 0)
    agent_service.init_client(region_name="us-west-2")
    slack = FakeSlack()
    slack.files = files
    agent = Agent()
    agent.lines = sse(*SCENARIOS[scenario])
    s3 = FakeS3()
    monkeypatch.setattr(
        bolt_listeners,
        "open_file_cache",
        lambda bucket, team_id: S3FileCache(s3, bucket=bucket, team_id=team_id),
    )
    image = base64.b64encode(IMAGE).decode()

    async def read_replies() -> list[dict]:
        response = await slack.conversations_replies(channel=CHANNEL, ts=POST)
        messages = response["messages"]
        assert isinstance(messages, list)
        return messages

    async def answer() -> tuple[int, Exception | None]:
        raised = None
        try:
            await answer_in_thread(
                env=env,
                client=slack,
                channel_id=CHANNEL,
                team_id=TEAM,
                bot_user_id=BOT,
                bot_token=env.slack_bot_token,
                bot_scopes=["files:read"],
                recipient_user_id=PERSON,
                runtime_user_id=PERSON,
                reply_thread_ts=POST,
                waiting_ts=POST,
                read_replies=read_replies,
            )
        except (SlackApiError, aiohttp.ClientError, TimeoutError) as error:
            raised = error
        # Counted while the loop still runs: once it ends, it closes what
        # was left open.
        return sum(not body.closed for body in agent.bodies), raised

    runs = cases(
        answer,
        boundaries(slack, agent, s3),
        before=starts_over(slack, agent, s3),
        second_failures=True,
    )
    # Each case is checked as it is yielded, while the thread is as its run
    # left it. The first is the run with no call failing.
    happy = next(runs)
    whole = slack.text()
    # A run the agent stopped ends with a note that says so; the reply is
    # what comes before it.
    stop = RUN_STOPPED_TEXT if scenario == "stopped" else None
    reply = whole.removesuffix(f"\n\n{stop}") if stop else whole
    assert reply != whole or stop is None
    # A form too large to keep is not asked: the thread says so instead.
    assert (FORM_TOO_LARGE_TEXT in whole) == (scenario == "large form")
    if scenario == "large form":
        assert list(slack.messages.values())[-1] == FORM_TOO_LARGE_TEXT
    assert {str(call.boundary) for call in happy.calls} >= {
        "FakeSlack.chat_startStream",
        "FakeSlack.chat_stopStream",
        "BedrockAgentCore.invoke_agent_runtime",
    }
    assert not any(note in reply for note in (*NOTES, RUN_STOPPED_TEXT))
    assert len(agent.bodies) == 1
    assert happy.result == (0, None)
    copies = dict(s3.objects)
    assert (image in agent.requests[0]) == bool(files)
    assert len(copies) == len(files)

    def raised(case: Case) -> Exception | None:
        _, error = case.result
        return error

    def notes_in_thread() -> list[str]:
        text = slack.text()
        return [note for note in (*NOTES, stop) if note and note in text]

    def finals(case: Case):
        # The failure that ended the reply says which note it ends with.
        return [
            c.failure for c in reversed(case.failed_calls) if c.failure in FINAL_NOTES
        ]

    def ended_on_a_note(case: Case) -> bool:
        """Whether the reply ended early without raising."""
        return raised(case) is None and bool(finals(case) or notes_in_thread())

    def expected_note(case: Case) -> str:
        ended_by = finals(case)
        expected = FINAL_NOTES[ended_by[0]] if ended_by else REPLY_FAILURE_TEXT
        # A stopped run still says it was stopped, unless the reply
        # failed before the agent stopped it.
        if stop is not None and stop in notes_in_thread() and not ended_by:
            expected = stop
        return expected

    def arrived_before(note: str) -> str:
        return slack.text().replace(f"\n\n{note}", "").replace(note, "")

    def no_message_is_left_open_unless_slack_refused_to_close_it_twice(
        case: Case,
    ) -> None:
        # A message whose closing Slack refused twice has nothing left to
        # close it. A stopped run's reply is closed only once, with its note.
        closes = 1 if scenario == "stopped" else 2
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

    def the_reply_raises_only_when_its_note_could_not_be_posted(case: Case) -> None:
        only_when(raised(case) is not None)
        assert case.then_call is not None
        assert case.then_call.boundary.name == "chat_postMessage"

    def a_note_that_could_not_be_posted_is_there_just_when_its_answer_was_lost(
        case: Case,
    ) -> None:
        only_when(raised(case) is not None)
        # A note whose answer was lost is in the thread all the same.
        assert len(notes_in_thread()) == (case.then_failure is LOST), slack.text()

    def a_reply_that_raised_leaves_the_part_that_arrived(case: Case) -> None:
        only_when(raised(case) is not None)
        text = slack.text()
        arrived = text
        for note in notes_in_thread():
            arrived = arrived.replace(f"\n\n{note}", "").replace(note, "")
        assert reply.startswith(arrived), text

    def a_reply_that_ended_early_holds_the_one_note_that_says_what_ended_it(
        case: Case,
    ) -> None:
        only_when(ended_on_a_note(case))
        assert notes_in_thread() == [expected_note(case)], slack.text()

    def the_note_is_there_once_or_twice_when_two_closes_got_no_answer(
        case: Case,
    ) -> None:
        only_when(ended_on_a_note(case))
        text = slack.text()
        left = notes_left(case, note_closes_first=stop is not None)
        assert text.count(expected_note(case)) in left, text

    def the_note_follows_the_part_that_arrived(case: Case) -> None:
        only_when(ended_on_a_note(case))
        assert reply.startswith(arrived_before(expected_note(case))), slack.text()

    def one_failure_another_try_may_get_past_is_sent_again_and_something_arrives(
        case: Case,
    ) -> None:
        # A thread of one post has nothing to cut for a third try.
        only_when(ended_on_a_note(case))
        failed = case.failed_calls
        only_when(len(failed) == 1 and failed[0].failure in RESENDABLE)
        assert arrived_before(expected_note(case)), slack.text()

    def a_reply_that_did_not_end_early_is_the_whole_reply(case: Case) -> None:
        only_when(raised(case) is None and not ended_on_a_note(case))
        assert slack.text() == whole

    def failed_reactions_or_one_full_message_leave_the_whole_reply(
        case: Case,
    ) -> None:
        failed = case.failed_calls
        only_when(
            all(call.boundary.name in MARKERS for call in failed)
            or (len(failed) == 1 and failed[0].failure is FULL)
        )
        assert slack.text() == whole

    def a_download_that_fails_for_good_leaves_only_the_failure_note(
        case: Case,
    ) -> None:
        lasting = any(call.failure in DOWNLOAD_LASTING for call in case.failed("get"))
        only_when(lasting and raised(case) is None)
        text = slack.text()
        assert text == REPLY_FAILURE_TEXT, text

    def the_agent_is_never_asked_without_the_files_it_was_meant_to_see(
        case: Case,
    ) -> None:
        for request in agent.requests:
            assert (image in request) == bool(files)

    def the_bucket_keeps_only_the_image_as_downloaded(case: Case) -> None:
        for key, content in s3.objects.items():
            assert copies.get(key) == content, key

    check(
        runs,
        no_message_is_left_open_unless_slack_refused_to_close_it_twice,
        no_stream_is_kept_as_open,
        the_reaction_comes_off_unless_taking_it_off_failed,
        every_response_from_the_agent_is_closed,
        the_reply_raises_only_when_its_note_could_not_be_posted,
        a_note_that_could_not_be_posted_is_there_just_when_its_answer_was_lost,
        a_reply_that_raised_leaves_the_part_that_arrived,
        a_reply_that_ended_early_holds_the_one_note_that_says_what_ended_it,
        the_note_is_there_once_or_twice_when_two_closes_got_no_answer,
        the_note_follows_the_part_that_arrived,
        one_failure_another_try_may_get_past_is_sent_again_and_something_arrives,
        # A run the agent stops always ends early.
        *([] if stop else [a_reply_that_did_not_end_early_is_the_whole_reply]),
        failed_reactions_or_one_full_message_leave_the_whole_reply,
        # With no file, nothing is downloaded.
        *(
            [a_download_that_fails_for_good_leaves_only_the_failure_note]
            if files
            else []
        ),
        the_agent_is_never_asked_without_the_files_it_was_meant_to_see,
        the_bucket_keeps_only_the_image_as_downloaded,
    )
