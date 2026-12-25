"""What a reply from an agent addressed by URL leaves when a request to it fails.

`answer_in_thread` runs as it does for a post, with Welt set up for an agent
at AGENT_URL. The agent is a real HTTP server in the test's own process,
which streams its reply as AG-UI events over a chunked response, and Welt's
own client sends the turn to it. Slack is the fake of `reply_failures_test`.
Each run fails one request to the agent where it is sent, one answer of the
agent, or one append to the reply in Slack, which stops the reply while the
agent's response is still being read; it fails it at every position and in
every way it can fail, and then each call that failure brings about, such as
a retry.

Whatever fails, every response from the agent is closed. What Slack's
failures leave in the thread is `reply_failures_test`'s to check; for the
agent's own, a request that another try may get past is tried again, so one
failure of that kind leaves the whole reply. Otherwise the thread holds the
part that arrived followed by one note, which says what ended the reply: the
agent was busy, or Welt may not call it, or nothing came back in time, or
the reply failed. A failure that goes on past every try ends on the note its
kind calls for: one that may have come from the conversation, such as a
dropped connection or a server error, is first sent again shorter.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from typing import NamedTuple

import aiohttp
import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import (
    ConnectionClosedError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from botocore.httpsession import URLLib3Session
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT
from footfault import (
    Boundary,
    Case,
    Failure,
    cases,
    check,
    only_when,
    raises,
    returns,
)
from slack_sdk.errors import SlackApiError

from app import agent_service, http_agent_service
from app.bolt_listeners import (
    AGENT_BUSY_TEXT,
    AGENT_UNREACHABLE_TEXT,
    answer_in_thread,
)
from app.env import load_env
from tests.reply_failures_test import (
    ANY_SLACK_CALL,
    BOT,
    CHANNEL,
    NOTES,
    PERSON,
    POST,
    SCENARIOS,
    TEAM,
    FakeSlack,
    sse,
    starts_over,
)


class Whole(NamedTuple):
    """The agent's reply, streamed whole."""

    lines: list[bytes]


class Refused(NamedTuple):
    """The agent's refusal, with the error Runtime's model gives it."""

    status: int
    code: str


class CutOff(NamedTuple):
    """The agent's reply, broken off after so many lines."""

    lines: list[bytes]


class Ended(NamedTuple):
    """The agent's reply, ended after so many lines by closing the connection.

    Sent without chunks, a response ends where the connection does, so the
    break is no error to HTTP.
    """

    lines: list[bytes]


class Stalled(NamedTuple):
    """The agent's reply, stopped after so many lines for so many seconds."""

    lines: list[bytes]
    seconds: float


Answer = Whole | Refused | CutOff | Ended | Stalled


class Agent:
    """The agent: what it answers each request with."""

    def __init__(self, lines: list[bytes]) -> None:
        self.lines = lines

    def respond(self) -> Answer:
        return Whole(self.lines)


def serve(agent: Agent) -> ThreadingHTTPServer:
    """Serve the agent's /invocations until the server is shut down."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        # An answer's parts go out as they are written, not held back until
        # Welt's side acknowledges the last.
        disable_nagle_algorithm = True

        def log_message(self, format: str, *args: object) -> None:
            # The requests are the test's own; logging them adds nothing.
            pass

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            match agent.respond():
                case Refused(status=status, code=code):
                    body = json.dumps({"message": code}).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("X-Amzn-ErrorType", code)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                case Whole(lines=lines):
                    self._stream(lines)
                    self.wfile.write(b"0\r\n\r\n")
                case CutOff(lines=lines):
                    self._stream(lines)
                    self.close_connection = True
                case Stalled(lines=lines, seconds=seconds):
                    self._stream(lines)
                    time.sleep(seconds)
                    self.close_connection = True
                case Ended(lines=lines):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(b"".join(line + b"\n" for line in lines))
                    self.close_connection = True

        def _stream(self, lines: list[bytes]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for line in lines:
                chunk = line + b"\n"
                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            self.wfile.flush()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


SLACK_FAILURES = (SlackApiError, aiohttp.ClientError, TimeoutError)
ENDPOINT = "http://127.0.0.1"
# How a request fails where it is sent: the agent cannot be reached, the
# connection drops, or no answer comes in time.
SEND_FAILURES = [
    raises(lambda: EndpointConnectionError(endpoint_url=ENDPOINT)),
    raises(lambda: ConnectionClosedError(endpoint_url=ENDPOINT)),
    raises(lambda: ReadTimeoutError(endpoint_url=ENDPOINT)),
]
BUSY = returns("429", lambda: Refused(429, "ThrottlingException"))
CONFLICT = returns("409", lambda: Refused(409, "RetryableConflictException"))
FORBIDDEN = returns("403", lambda: Refused(403, "AccessDeniedException"))
MISSING = returns("404", lambda: Refused(404, "ResourceNotFoundException"))
BROKEN = returns("500", lambda: Refused(500, "RuntimeClientError"))
UNAVAILABLE = returns("503", lambda: Refused(503, "ServiceUnavailableException"))
# What another try may get past: botocore's standard retry tries again on
# these, up to three attempts in all; Runtime's model marks its session
# conflict as one.
RETRIED = (*SEND_FAILURES, BUSY, CONFLICT, BROKEN, UNAVAILABLE)
# The same failures going on past every try: the agent has gone away.
UNREACHABLE_FOR_GOOD = replace(SEND_FAILURES[0], lasting=True)
CLOSED_FOR_GOOD = replace(SEND_FAILURES[1], lasting=True)
SILENT_FOR_GOOD = replace(SEND_FAILURES[2], lasting=True)
BUSY_FOR_GOOD = replace(BUSY, lasting=True)
BROKEN_FOR_GOOD = replace(BROKEN, lasting=True)
# The note a reply ends on when the failure it last met is one of these: the
# agent was busy, or Welt may not call it, or nothing came back in time. Any
# other ends it on REPLY_FAILURE_TEXT.
ENDING_NOTES: dict[Failure, str] = {
    **dict.fromkeys(
        [BUSY, CONFLICT, BUSY_FOR_GOOD],
        AGENT_BUSY_TEXT,
    ),
    **dict.fromkeys(
        [SEND_FAILURES[0], UNREACHABLE_FOR_GOOD, FORBIDDEN, MISSING],
        AGENT_UNREACHABLE_TEXT,
    ),
    **dict.fromkeys([SEND_FAILURES[2], SILENT_FOR_GOOD], TIMEOUT_TEXT),
}


def failed(case: Case) -> list[Failure]:
    """The failures the calls of a run met, in the order met."""
    return [call.failure for call in case.calls if call.failure is not None]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_a_failed_request_to_the_agent_leaves_the_reply_or_a_note(
    scenario: str, monkeypatch: pytest.MonkeyPatch
):
    # A comment after each event, as a server sends to keep a quiet stream
    # alive, makes the response longer than one read of it, so a reply that
    # stops leaves some of it unread.
    lines = [
        line
        for event in sse(*SCENARIOS[scenario])
        for line in (event, b": " + b" " * 2048 + b"\n")
    ]
    agent = Agent(lines)
    server = serve(agent)
    url = f"http://127.0.0.1:{server.server_port}"
    env = load_env(
        {
            "AGENT_URL": url,
            "SLACK_BOT_TOKEN": "xoxb-test",
            # Every append reaches Slack on its own, so a reply broken off
            # midway has shown its part.
            "SLACK_STREAM_BUFFER_SIZE": "1",
        }
    )
    # The retries wait for nothing.
    monkeypatch.setattr(
        http_agent_service, "time", SimpleNamespace(sleep=lambda _: None)
    )
    agent_service.init_url_client(url=url, signing=None)
    slack = FakeSlack()
    responses: list[AWSResponse] = []
    send = URLLib3Session.send

    def sent(session: URLLib3Session, request: object) -> AWSResponse:
        response = send(session, request)
        responses.append(response)
        return response

    async def read_replies() -> list[dict]:
        replies = await slack.conversations_replies(channel=CHANNEL, ts=POST)
        messages = replies["messages"]
        assert isinstance(messages, list)
        return messages

    async def answer() -> int:
        try:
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
        except SLACK_FAILURES:
            # The note could not be posted either.
            pass
        # A response read to its end, or until its read failed, is closed by
        # then; one left unread, only when Welt closes it.
        return sum(not response.raw.closed for response in responses)

    cut = len(lines) // 2
    boundaries = [
        Boundary(slack, "chat_appendStream", failures=ANY_SLACK_CALL),
        Boundary(
            URLLib3Session,
            "send",
            answer=sent,
            failures=[
                *SEND_FAILURES,
                UNREACHABLE_FOR_GOOD,
                CLOSED_FOR_GOOD,
                SILENT_FOR_GOOD,
            ],
        ),
        Boundary(
            agent,
            "respond",
            failures=[
                BUSY,
                CONFLICT,
                FORBIDDEN,
                MISSING,
                BROKEN,
                UNAVAILABLE,
                BUSY_FOR_GOOD,
                BROKEN_FOR_GOOD,
                returns("cut before anything", lambda: CutOff([])),
                returns("cut midway", lambda: CutOff(lines[:cut])),
                returns("ended midway", lambda: Ended(lines[:cut])),
            ],
        ),
    ]
    try:
        runs = cases(
            lambda: asyncio.run(answer()),
            boundaries,
            before=starts_over(slack, responses),
            second_failures=True,
        )
        happy = next(runs)
        whole = slack.text()
        assert happy.result == 0
        assert whole
        assert not any(note in whole for note in NOTES)

        def slack_failed(case: Case) -> bool:
            """Whether a call to Slack failed, which leaves the thread to
            `reply_failures_test`."""
            return any(failure in ANY_SLACK_CALL for failure in failed(case))

        def tried_again(case: Case) -> bool:
            failures = failed(case)
            return len(failures) == 1 and failures[0] in RETRIED

        def notes_in_thread() -> list[str]:
            text = slack.text()
            return [note for note in NOTES if note in text]

        def every_response_from_the_agent_is_closed(case: Case) -> None:
            assert case.result == 0

        def a_failure_of_the_agent_leaves_no_message_open(case: Case) -> None:
            only_when(not slack_failed(case))
            assert not slack.open

        def a_failure_of_the_agent_leaves_no_reaction_on(case: Case) -> None:
            only_when(not slack_failed(case))
            assert not slack.reacted

        def one_failure_another_try_may_get_past_leaves_the_whole_reply(
            case: Case,
        ) -> None:
            only_when(not slack_failed(case))
            only_when(tried_again(case))
            text = slack.text()
            assert text == whole, text

        def a_failure_that_goes_on_past_every_try_ends_on_a_note(case: Case) -> None:
            only_when(not slack_failed(case))
            only_when(not tried_again(case))
            only_when(any(failure.lasting for failure in failed(case)))
            assert notes_in_thread(), slack.text()

        def a_reply_without_a_note_is_the_whole_reply(case: Case) -> None:
            only_when(not slack_failed(case))
            only_when(not tried_again(case))
            only_when(not notes_in_thread())
            text = slack.text()
            assert text == whole, text

        def a_reply_that_is_not_whole_holds_one_note_once(case: Case) -> None:
            only_when(not slack_failed(case))
            only_when(not tried_again(case))
            notes = notes_in_thread()
            only_when(notes)
            text = slack.text()
            assert len(notes) == 1, text
            [note] = notes
            assert text.count(note) == 1, text

        def the_note_says_what_ended_the_reply(case: Case) -> None:
            only_when(not slack_failed(case))
            only_when(not tried_again(case))
            notes = notes_in_thread()
            only_when(len(notes) == 1)
            # The last failure met is the one that ended the reply.
            [note] = notes
            expected = ENDING_NOTES.get(failed(case)[-1], REPLY_FAILURE_TEXT)
            assert note == expected, slack.text()

        def the_note_follows_the_part_that_arrived(case: Case) -> None:
            only_when(not slack_failed(case))
            only_when(not tried_again(case))
            notes = notes_in_thread()
            only_when(len(notes) == 1)
            [note] = notes
            text = slack.text()
            arrived = text.replace(f"\n\n{note}", "").replace(note, "")
            assert whole.startswith(arrived), text

        check(
            runs,
            every_response_from_the_agent_is_closed,
            a_failure_of_the_agent_leaves_no_message_open,
            a_failure_of_the_agent_leaves_no_reaction_on,
            one_failure_another_try_may_get_past_leaves_the_whole_reply,
            a_failure_that_goes_on_past_every_try_ends_on_a_note,
            a_reply_without_a_note_is_the_whole_reply,
            a_reply_that_is_not_whole_holds_one_note_once,
            the_note_says_what_ended_the_reply,
            the_note_follows_the_part_that_arrived,
        )
    finally:
        server.shutdown()
        server.server_close()
