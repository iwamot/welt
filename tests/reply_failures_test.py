"""What a reply leaves in its thread when a call it makes fails.

`answer_in_thread` runs here as it runs for a post: it reads the thread and
the names in it from Slack, invokes the agent on AgentCore Runtime, and
streams the reply back. Slack is a fake that keeps the thread's state, the
agent's reply is a fixed stream of AG-UI events. When the thread has an
image, it is downloaded from a fake of Slack's file host and kept in a fake
bucket. Each run fails one of the calls, at every position and in each way
that leads to an end of its own, and, once more, each call that failure
brought about, such as a resend to the agent or the post of the failure
note.

Whatever fails, no streamed message may be left open unless closing it
failed twice, or it opened with no answer from Slack and the thread could
not be read to find it. The reaction that went on must come off unless
taking it off is what failed, and every response from the agent must be
closed by the time the handler returns, not left for the event loop to close
once nothing refers to it. The reply raises only when its failure note could not be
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

import asyncio
import base64
import json
from collections.abc import AsyncIterator, Iterator
from typing import Self

import aiohttp
import boto3
import pytest
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    ProfileNotFound,
    ReadTimeoutError,
    ResponseStreamingError,
)
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT, DisplayNames, close_open_streams
from footfault import Failure, Patch, Result, check, run
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import agent_service, bolt_listeners, file_cache_service
from app.bolt_listeners import (
    FORM_TOO_LARGE_TEXT,
    answer_in_thread,
)
from app.env import load_env
from app.interrupt_logic import build_fallback_text
from app.reply_logic import AGENT_BUSY_TEXT, AGENT_UNREACHABLE_TEXT, RUN_STOPPED_TEXT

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


def response(data: dict[str, object], status_code: int = 200) -> AsyncSlackResponse:
    return AsyncSlackResponse(
        client=None,
        http_verb="POST",
        api_url="https://slack.com/api/",
        req_args={},
        data=data,
        headers={},
        status_code=status_code,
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
        # The messages opened as streams, and those still open.
        self.streams: list[str] = []
        self.open: set[str] = set()
        self.uploaded: list[tuple[object, object]] = []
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
        streamed = [
            {
                "type": "message",
                "user": BOT,
                "ts": ts,
                "text": self.messages[ts],
                "streaming_state": "in_progress" if ts in self.open else "completed",
            }
            for ts in self.streams
        ]
        messages = [post, *streamed]
        return response({"ok": True, "messages": messages, "has_more": False})

    async def users_info(self, **kwargs: object) -> AsyncSlackResponse:
        user = {"id": kwargs.get("user"), "name": "alice", "profile": {}}
        return response({"ok": True, "user": user})

    async def chat_startStream(self, **kwargs: object) -> AsyncSlackResponse:
        return response({"ok": True, "ts": self._start(kwargs.get("chunks"))})

    async def chat_appendStream(self, **kwargs: object) -> AsyncSlackResponse:
        ts = self._open(kwargs.get("ts"))
        self.messages[ts] += markdown(kwargs.get("chunks"))
        return response({"ok": True, "ts": ts})

    async def chat_stopStream(self, **kwargs: object) -> AsyncSlackResponse:
        ts = self._stop(kwargs.get("ts"), kwargs.get("chunks"))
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

    async def files_upload_v2(self, **kwargs: object) -> AsyncSlackResponse:
        self.uploaded.append((kwargs.get("filename"), kwargs.get("file")))
        return response({"ok": True})

    async def reactions_add(self, **_: object) -> AsyncSlackResponse:
        self.reacted = True
        return response({"ok": True})

    async def reactions_remove(self, **_: object) -> AsyncSlackResponse:
        self.reacted = False
        return response({"ok": True})

    def _next_ts(self) -> str:
        return f"1700000001.{len(self.messages):06d}"

    def close_itself(self, **kwargs: object) -> None:
        """Slack has closed the message itself, and says so to the call."""
        self.open.discard(str(kwargs["ts"]))
        raise slack_error("message_not_in_streaming_state")

    def start_unanswered(self, **kwargs: object) -> None:
        """The message opens, and the call times out before Slack says so."""
        self._start(kwargs.get("chunks"))
        raise TimeoutError

    def stop_unanswered(self, **kwargs: object) -> None:
        """The message closes, and a gateway answers before Slack says so."""
        self._stop(kwargs.get("ts"), kwargs.get("chunks"))
        raise gateway_page()

    def _start(self, chunks: object) -> str:
        ts = self._next_ts()
        self.messages[ts] = markdown(chunks)
        self.streams.append(ts)
        self.open.add(ts)
        return ts

    def _stop(self, ts: object, chunks: object) -> str:
        ts = self._open(ts)
        self.messages[ts] += markdown(chunks)
        self.open.discard(ts)
        return ts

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
    """The streamed body of an agent's response.

    The event loop closes what was left open when it ends, in tasks of its own.
    That is too late, so only the task that reads the body can close it.
    """

    def __init__(self, lines: list[bytes]) -> None:
        self.lines = lines
        self.closed = False
        self._reader: asyncio.Task[object] | None = None

    def iter_lines(self) -> Iterator[bytes]:
        self._reader = asyncio.current_task()
        return iter(self.lines)

    def close(self) -> None:
        self.closed |= asyncio.current_task() is self._reader


class Agent:
    """The responses the agent has given, each a stream of the same reply."""

    def __init__(self) -> None:
        self.lines: list[bytes] = []
        self.bodies: list[Body] = []
        self.requests: list[str] = []
        # The user each request says it is for.
        self.askers: list[object] = []

    def invoke(self, **kwargs: object) -> dict[str, object]:
        self.askers.append(kwargs.get("runtimeUserId"))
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


def gateway_page() -> SlackApiError:
    """What the SDK raises when a gateway's HTML page comes in place of Slack's
    answer: it keeps nothing of the page."""
    return SlackApiError("The request to the Slack API failed.", response({}, 504))


# What it raises for a plain-text page that comes with status 200, which it
# takes for a JSON object.
TEXT_PAGE = AttributeError("'str' object has no attribute 'get'")
# How any Slack call fails: Slack refuses it, or no answer of Slack comes, which
# the SDK raises as an error of its own or as another exception. A lost
# connection and a timeout go the way of the second, and so does Slack's
# `internal_error`, which may have partly succeeded, the way of the first.
REFUSED = Failure(slack_error("ratelimited"))
NO_ANSWER = Failure(TEXT_PAGE)
ANY_SLACK_CALL = [REFUSED, Failure(gateway_page()), NO_ANSWER]
# A message that is full refuses what would make it longer.
FULL = Failure(slack_error("msg_too_long"))


def notes_left(slack: FakeSlack, result: Result) -> tuple[int, ...]:
    """How many notes a failed reply may leave: one, whatever fails but these."""
    match [failure.effect for failure in result.failures(to=slack.chat_stopStream)]:
        # Slack closing the message itself right after a close got no answer looks
        # the same as that close having gone through with the note.
        case [*_, lost, last] if lost is TEXT_PAGE and last == slack.close_itself:
            return (0, 1)
        # One close went through with the note and no answer, and the other
        # failed too, so nothing tells that the note is there, and it is posted
        # as well.
        case [*_, slack.stop_unanswered, _]:
            return (1, 2)
        case [*_, lost, slack.stop_unanswered] if lost is TEXT_PAGE:
            return (1, 2)
        # A note that moved on from a full message is in the new one from the start,
        # and is posted as well when Slack will not close that.
        case [*_, full, _] if full is FULL.effect:
            return (1, 2)
    return (1,)


# How the agent fails, and the note each failure ends on. The read timeout
# bounds the silence between chunks, so it fires while the agent says nothing.
QUIET = Failure(ReadTimeoutError(endpoint_url=ENDPOINT))
BUSY = Failure(client_error(429, "ThrottlingException"))
FORBIDDEN = Failure(client_error(403, "AccessDeniedException"))
MISSING = Failure(EndpointConnectionError(endpoint_url=ENDPOINT))
BROKEN = Failure(client_error(424, "RuntimeClientError"))
CUT_OFF = Failure(ResponseStreamingError(error="Connection broken: IncompleteRead"))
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

    def get_object(self, **kwargs: str) -> dict[str, S3Body]:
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
    return Failure(
        Download(status, content_type, b""), label=f"{status} {content_type}"
    )


# How a download fails in a way another attempt clears: the connection fails
# or goes silent, Slack asks to slow down, or it has a bad moment.
DOWNLOAD_PASSING = [
    Failure(aiohttp.ClientConnectionError("connection reset")),
    Failure(TimeoutError()),
    answer_with(429),
    answer_with(503),
]
# How a download fails for good: the bot may not read the file, or Slack
# answers with its sign-in page. The reply fails rather than go on without
# the file.
DOWNLOAD_LASTING = [answer_with(403), answer_with(200, "text/html")]
# How an S3 call fails: the bucket refuses it, or it cannot be reached.
S3_FAILURES = [
    Failure(S3Error("AccessDenied")),
    Failure(EndpointConnectionError(endpoint_url="https://s3.us-west-2.amazonaws.com")),
]

# How the S3 client fails to be made: the profile it is to use is not there.
CLIENT_FAILURES = [Failure(ProfileNotFound(profile="missing"))]


def shutdown_finds_nothing_to_close(slack: FakeSlack) -> bool:
    """Whether closing the streams still open, as a shutdown does, writes nothing."""
    before = slack.text()
    asyncio.run(close_open_streams())
    return slack.text() == before


async def no_wait(delay: float) -> None:
    """What stands for `asyncio.sleep`, so that another attempt comes at once."""


def opened_unfound(slack: FakeSlack, result: Result) -> bool:
    """Whether a message opened with no answer, and the thread was not read."""
    starts = [failure.effect for failure in result.failures(to=slack.chat_startStream)]
    unread = result.failed_calls(to=slack.conversations_replies)
    return slack.start_unanswered in starts and bool(unread)


def patches(slack: FakeSlack, agent: Agent, s3: FakeS3) -> list[Patch]:
    """The calls of a reply, each failing in the ways that lead to different ends.

    The steps of a reply are run with `ANY_SLACK_CALL` in `listeners_failures_test`.
    """
    closed = Failure(slack.close_itself, label="the message closed by Slack")
    unanswered = Failure(
        slack.start_unanswered, label="the message opened with no answer"
    )
    stopped = Failure(slack.stop_unanswered, label="the message closed with no answer")
    return [
        Patch(slack.conversations_replies, failures=[NO_ANSWER]),
        Patch(slack.users_info, failures=[NO_ANSWER]),
        Patch(slack.chat_startStream, failures=[REFUSED, NO_ANSWER, unanswered]),
        Patch(slack.chat_appendStream, failures=[REFUSED, NO_ANSWER, FULL, closed]),
        Patch(
            slack.chat_stopStream, failures=[REFUSED, NO_ANSWER, FULL, closed, stopped]
        ),
        Patch(slack.chat_postMessage, failures=[NO_ANSWER]),
        Patch(slack.reactions_add, failures=[REFUSED, NO_ANSWER]),
        Patch(slack.reactions_remove, failures=[NO_ANSWER]),
        Patch(
            agent_service._get_client().invoke_agent_runtime,
            fake=agent.invoke,
            failures=[QUIET, BUSY, FORBIDDEN, MISSING, BROKEN],
        ),
        Patch(
            agent_service._iterate_in_thread, fake=read_lines, failures=[QUIET, CUT_OFF]
        ),
        Patch(
            aiohttp.ClientSession.get,
            fake=download,
            failures=[*DOWNLOAD_PASSING, *DOWNLOAD_LASTING],
        ),
        Patch(asyncio.sleep, fake=no_wait),
        Patch(boto3.client, fake=lambda _: s3, failures=CLIENT_FAILURES),
        Patch(s3.get_object, failures=S3_FAILURES),
        Patch(s3.put_object, failures=S3_FAILURES),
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
LARGE_SCHEMA: dict[str, object] = {
    "type": "object",
    "properties": {
        f"field_{n}": {"type": "string", "title": f"Field {n}" + "." * 200}
        for n in range(25)
    },
}
LARGE_FORM = {
    "id": "i-2",
    "reason": "details",
    "message": "Fill in the details.",
    "responseSchema": LARGE_SCHEMA,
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


def just_started() -> None:
    """Leave Welt as if it had just started."""
    file_cache_service._client.cache_clear()
    # The names are kept for the life of the process; every run reads them
    # again, so its calls line up with the first run's.
    bolt_listeners._names = DisplayNames()


@pytest.mark.parametrize("files", [[], [IMAGE_FILE]], ids=["no file", "an image"])
@pytest.mark.parametrize("scenario", SCENARIOS)
def test_one_failed_call_leaves_the_reply_or_a_note_and_nothing_open(
    scenario: str, files: list[dict[str, object]]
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
    agent_service.init_client(region_name="us-west-2")
    slack = FakeSlack()
    slack.files = files
    agent = Agent()
    agent.lines = sse(*SCENARIOS[scenario])
    s3 = FakeS3()
    markers = (slack.reactions_add, slack.reactions_remove)
    image = base64.b64encode(IMAGE).decode()

    async def read_replies() -> list[dict]:
        response = await slack.conversations_replies(channel=CHANNEL, ts=POST)
        messages = response["messages"]
        assert isinstance(messages, list)
        return messages

    runs = run(
        answer_in_thread,
        kwargs={
            "env": env,
            "client": slack,
            "channel_id": CHANNEL,
            "team_id": TEAM,
            "bot_user_id": BOT,
            "bot_token": env.slack_bot_token,
            "bot_scopes": ["files:read"],
            "recipient_user_id": PERSON,
            "runtime_user_id": PERSON,
            "reply_thread_ts": POST,
            "waiting_ts": POST,
            "read_replies": read_replies,
        },
        patches=patches(slack, agent, s3),
        reset=[slack, agent, s3, just_started],
    )
    # Each run is checked as it is yielded, while the thread is as its run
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
    for function in (
        slack.chat_startStream,
        slack.chat_stopStream,
        agent_service._get_client().invoke_agent_runtime,
    ):
        assert happy.calls(to=function)
    assert not any(note in reply for note in (*NOTES, RUN_STOPPED_TEXT))
    assert [body.closed for body in agent.bodies] == [True]
    copies = dict(s3.objects)
    assert (image in agent.requests[0]) == bool(files)
    assert len(copies) == len(files)

    def notes_in_thread() -> list[str]:
        text = slack.text()
        return [note for note in (*NOTES, stop) if note and note in text]

    def finals(result: Result):
        # The failure that ended the reply says which note it ends with.
        return [
            c.failure
            for c in reversed(result.failed_calls())
            if c.failure in FINAL_NOTES
        ]

    def ended_on_a_note(result: Result) -> bool:
        """Whether the reply ended early without raising."""
        return result.raised is None and bool(finals(result) or notes_in_thread())

    def expected_note(result: Result) -> str:
        ended_by = finals(result)
        expected = FINAL_NOTES[ended_by[0]] if ended_by else REPLY_FAILURE_TEXT
        # A stopped run still says it was stopped, unless the reply
        # failed before the agent stopped it.
        if stop is not None and stop in notes_in_thread() and not ended_by:
            expected = stop
        return expected

    def arrived_before(note: str) -> str:
        return slack.text().replace(f"\n\n{note}", "").replace(note, "")

    def no_message_is_left_open_unless_it_could_not_be_closed(
        result: Result,
    ) -> None:
        # A message whose closing failed twice has nothing left to close it. A
        # stopped run's reply is closed only once, with its note.
        closes = 1 if scenario == "stopped" else 2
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

    def the_reply_raises_only_when_its_note_could_not_be_posted(result: Result) -> None:
        if result.raised is not None:
            assert result.failed_calls(to=slack.chat_postMessage)

    def a_reply_that_raised_leaves_no_note(
        result: Result,
    ) -> None:
        if result.raised is not None:
            assert not notes_in_thread(), slack.text()

    def a_reply_that_raised_leaves_the_part_that_arrived(result: Result) -> None:
        if result.raised is not None:
            text = slack.text()
            arrived = text
            for note in notes_in_thread():
                arrived = arrived.replace(f"\n\n{note}", "").replace(note, "")
            assert reply.startswith(arrived), text

    def a_reply_that_ended_early_holds_the_one_note_that_says_what_ended_it(
        result: Result,
    ) -> None:
        if ended_on_a_note(result):
            assert notes_in_thread() == [expected_note(result)], slack.text()

    def the_note_is_left_once(
        result: Result,
    ) -> None:
        if ended_on_a_note(result):
            text = slack.text()
            left = notes_left(slack, result)
            assert text.count(expected_note(result)) in left, text

    def the_note_follows_the_part_that_arrived(result: Result) -> None:
        if ended_on_a_note(result):
            assert reply.startswith(arrived_before(expected_note(result))), slack.text()

    def one_failure_another_try_may_get_past_is_sent_again_and_something_arrives(
        result: Result,
    ) -> None:
        # A thread of one post has nothing to cut for a third try.
        if ended_on_a_note(result):
            failed = result.failed_calls()
            if len(failed) == 1 and failed[0].failure in RESENDABLE:
                assert arrived_before(expected_note(result)), slack.text()

    def a_reply_that_did_not_end_early_is_the_whole_reply(result: Result) -> None:
        if result.raised is None and not ended_on_a_note(result):
            assert slack.text() == whole

    def failed_reactions_or_one_full_message_leave_the_whole_reply(
        result: Result,
    ) -> None:
        failed = result.failed_calls()
        if all(call.function in markers for call in failed) or (
            len(failed) == 1 and failed[0].failure is FULL
        ):
            assert slack.text() == whole

    def a_download_that_fails_for_good_leaves_only_the_failure_note(
        result: Result,
    ) -> None:
        lasting = any(
            call.failure in DOWNLOAD_LASTING
            for call in result.failed_calls(to=aiohttp.ClientSession.get)
        )
        if lasting and result.raised is None:
            text = slack.text()
            assert text == REPLY_FAILURE_TEXT, text

    def the_agent_is_never_asked_without_the_files_it_was_meant_to_see(
        result: Result,
    ) -> None:
        for request in agent.requests:
            assert (image in request) == bool(files)

    def the_agent_is_told_who_asked(result: Result) -> None:
        for asker in agent.askers:
            assert asker == f"slack:{TEAM}:{PERSON}"

    def the_bucket_keeps_only_the_image_as_downloaded(result: Result) -> None:
        for key, content in s3.objects.items():
            assert copies.get(key) == content, key

    check(
        runs,
        no_message_is_left_open_unless_it_could_not_be_closed,
        no_stream_is_kept_as_open,
        the_reaction_comes_off_unless_taking_it_off_failed,
        every_response_from_the_agent_is_closed,
        the_reply_raises_only_when_its_note_could_not_be_posted,
        a_reply_that_raised_leaves_no_note,
        a_reply_that_raised_leaves_the_part_that_arrived,
        a_reply_that_ended_early_holds_the_one_note_that_says_what_ended_it,
        the_note_is_left_once,
        the_note_follows_the_part_that_arrived,
        one_failure_another_try_may_get_past_is_sent_again_and_something_arrives,
        # A run the agent stops always ends early.
        *([] if stop else [a_reply_that_did_not_end_early_is_the_whole_reply]),
        failed_reactions_or_one_full_message_leave_the_whole_reply,
        # With no file, nothing is downloaded or kept.
        *(
            [
                a_download_that_fails_for_good_leaves_only_the_failure_note,
                the_bucket_keeps_only_the_image_as_downloaded,
            ]
            if files
            else []
        ),
        the_agent_is_never_asked_without_the_files_it_was_meant_to_see,
        the_agent_is_told_who_asked,
    )
