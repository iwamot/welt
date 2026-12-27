"""What each step of streaming an agent's reply gives when a call fails.

A reply that breaks off is never taken for a whole one, and what the agent's
answer is read from is closed whatever fails.
"""

from __future__ import annotations

import http.client
import json
from collections.abc import AsyncGenerator, Callable, Iterator, Mapping

import boto3
import pytest
from botocore.credentials import Credentials
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    NoCredentialsError,
    ProfileNotFound,
    ReadTimeoutError,
    ResponseStreamingError,
)
from botocore.session import Session
from cobito import TextDelta
from footfault import Failure, Patch, Result, check, run

from app import agent_service
from app.agent_service import (
    AgentBusy,
    AgentSilenceTimeout,
    AgentUnreachable,
    LocalAgentError,
    _iterate_in_thread,
    _name_failures,
    _render_events_from_sse_lines,
    _stream_http_events,
    _stream_local_events,
    _stream_payload,
    _stream_runtime_events,
    init_client,
    init_url_client,
    stream_agent_events,
    stream_agent_resume_events,
)
from app.agui_logic import AguiRunReader
from app.http_agent_service import HttpAgentClient
from app.stream_logic import FinalStreamError, RenderEvent
from tests.agent_server import Agent, CutOff, Ended, Refused, Stalled, serve
from tests.reply_failures_test import AGENT_ARN, client_error, sse, text_message

RUN = {"threadId": "t", "runId": "r"}
LINES = [
    *sse({"type": "RUN_STARTED", **RUN}, *text_message("m1", "Part 0. ", "Part 1. ")),
    b": a comment that keeps a quiet stream alive\n",
    b"data: not JSON\n",
    *sse({"type": "RUN_FINISHED", **RUN}),
]
WHOLE: list[RenderEvent] = [TextDelta("Part 0. "), TextDelta("Part 1. ")]
ENDPOINT = "https://bedrock-agentcore.us-west-2.amazonaws.com"
QUIET = Failure(ReadTimeoutError(endpoint_url=ENDPOINT))
CUT_OFF = Failure(ResponseStreamingError(error="Connection broken: IncompleteRead"))
BUSY = Failure(client_error(429, "ThrottlingException"))
CONFLICT = Failure(client_error(409, "RetryableConflictException"))
FORBIDDEN = Failure(client_error(403, "AccessDeniedException"))
BROKEN = Failure(client_error(500, "RuntimeClientError"))
NOT_THERE = Failure(EndpointConnectionError(endpoint_url=ENDPOINT))
PAYLOAD = {"threadId": "t", "messages": []}


class Reply:
    """An agent's response, read a line at a time."""

    status = 200

    def __init__(self) -> None:
        self.position = 0
        self.closed = False

    def line(self) -> bytes | None:
        """The next line, or None at the end."""
        if self.position == len(LINES):
            return None
        self.position += 1
        return LINES[self.position - 1]

    def iter_lines(self) -> Iterator[bytes]:
        while (line := self.line()) is not None:
            yield line

    def read1(self, _size: int) -> bytes:
        return self.line() or b""

    def close(self) -> None:
        self.closed = True


def what_arrived_comes_first_and_the_failure_is_raised(
    result: Result[list[RenderEvent]],
) -> None:
    """For a stream that passes a failure on as it is."""
    assert [result.raised] == [failure.effect for failure in result.failures()]
    assert result.return_value == WHOLE[: len(result.return_value)]


@pytest.mark.parametrize("user_id", [None, "slack:T1:U1"])
@pytest.mark.parametrize("qualifier", [None, "prod"])
def test_stream_runtime_events_closes_the_response_and_raises_what_failed(
    qualifier: str | None, user_id: str | None
):
    init_client(region_name="us-west-2")
    reply, reader = Reply(), AguiRunReader([])

    def invoke(**kwargs: object) -> dict[str, object]:
        # InvokeAgentRuntime takes no None for either.
        assert None not in kwargs.values()
        assert kwargs.get("qualifier") == qualifier
        assert kwargs.get("runtimeUserId") == user_id
        assert kwargs["payload"] == json.dumps(PAYLOAD).encode()
        return {"response": reply}

    invoked = agent_service._get_client().invoke_agent_runtime
    runs = run(
        _stream_runtime_events,
        kwargs={
            "agent_arn": AGENT_ARN,
            "qualifier": qualifier,
            "payload": PAYLOAD,
            "session_id": "s-1",
            "user_id": user_id,
            "reader": reader,
        },
        patches=[
            Patch(invoked, fake=invoke, failures=[BUSY, NOT_THERE]),
            Patch(reply.line, failures=[QUIET, CUT_OFF]),
        ],
        reset=[reply, reader],
    )
    assert next(runs).return_value == WHOLE
    assert reply.closed

    def a_response_that_came_is_closed(result: Result) -> None:
        assert reply.closed == (not result.failed_calls(to=invoked))

    check(
        runs,
        what_arrived_comes_first_and_the_failure_is_raised,
        a_response_that_came_is_closed,
    )


def test_stream_http_events_closes_the_response_and_raises_what_failed(
    monkeypatch: pytest.MonkeyPatch,
):
    client = HttpAgentClient(url="http://127.0.0.1", signing=None)
    monkeypatch.setattr(agent_service, "_http_client", client)
    reply, reader = Reply(), AguiRunReader([])

    def invoke(*, payload: dict, session_id: str, user_id: str | None) -> Reply:
        assert (payload, session_id, user_id) == (PAYLOAD, "s-1", "slack:T1:U1")
        return reply

    runs = run(
        _stream_http_events,
        kwargs={
            "payload": PAYLOAD,
            "session_id": "s-1",
            "user_id": "slack:T1:U1",
            "reader": reader,
        },
        patches=[
            Patch(client.invoke, fake=invoke, failures=[BUSY, NOT_THERE]),
            Patch(reply.line, failures=[QUIET, CUT_OFF]),
        ],
        reset=[reply, reader],
    )
    assert next(runs).return_value == WHOLE
    assert reply.closed

    def a_response_that_came_is_closed(result: Result) -> None:
        assert reply.closed == (not result.failed_calls(to=client.invoke))

    check(
        runs,
        what_arrived_comes_first_and_the_failure_is_raised,
        a_response_that_came_is_closed,
    )


def test_stream_local_events_never_ends_quietly_and_closes_its_connection(
    monkeypatch: pytest.MonkeyPatch,
):
    """The agent is a real HTTP server, which refuses the request, breaks its
    reply off, or goes quiet in the middle of it."""
    agent = Agent(LINES)
    server = serve(agent)
    silence = 0.3
    monkeypatch.setattr(agent_service, "LOCAL_AGENT_HOST", "127.0.0.1")
    monkeypatch.setattr(agent_service, "LOCAL_AGENT_PORT", server.server_port)
    monkeypatch.setattr(agent_service, "LOCAL_AGENT_TIMEOUT", silence)
    connections: list[http.client.HTTPConnection] = []
    request = http.client.HTTPConnection.request

    def sent(
        connection: http.client.HTTPConnection,
        method: str,
        url: str,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        connections.append(connection)
        request(connection, method, url, body=body, headers=headers or {})

    def left_open() -> int:
        return sum(connection.sock is not None for connection in connections)

    reader = AguiRunReader([])
    # What each failure ends the stream with.
    ends: dict[Failure, type[Exception]] = {
        Failure(ConnectionRefusedError("refused")): ConnectionRefusedError,
        Failure(ConnectionResetError("reset")): ConnectionResetError,
    }
    cut = LINES[:3]
    answers: dict[Failure, type[Exception]] = {
        **{
            Failure(Refused(status, "Error"), label=str(status)): LocalAgentError
            for status in (403, 404, 409, 429, 500)
        },
        Failure(CutOff([]), label="cut before anything"): http.client.HTTPException,
        Failure(CutOff(cut), label="cut midway"): http.client.HTTPException,
        Failure(Stalled(cut, silence * 2), label="quiet midway"): TimeoutError,
    }
    # To HTTP this is no error, but the run never said it ended.
    ended = Failure(Ended(cut), label="ended midway")
    try:
        runs = run(
            _stream_local_events,
            kwargs={"payload": PAYLOAD, "session_id": "s-1", "reader": reader},
            patches=[
                Patch(http.client.HTTPConnection.request, fake=sent, failures=[*ends]),
                Patch(agent.respond, failures=[*answers, ended]),
            ],
            reset=[connections, reader],
        )
        assert next(runs).return_value == WHOLE
        assert len(connections) == 1
        assert not left_open()

        def every_connection_is_closed(result: Result) -> None:
            assert not left_open()

        def a_failure_is_raised(result: Result) -> None:
            [failure] = result.failures()
            if failure is not ended:
                assert isinstance(result.raised, (ends | answers)[failure])

        def a_refusal_says_its_status(result: Result) -> None:
            [failure] = result.failures()
            if isinstance(failure.effect, Refused):
                assert isinstance(result.raised, LocalAgentError)
                assert result.raised.status == failure.effect.status

        def a_reply_that_ended_early_ends_with_an_error(result: Result) -> None:
            if result.failures() == [ended]:
                *given, last = result.return_value
                assert result.raised is None
                assert given == WHOLE[: len(given)]
                assert isinstance(last, FinalStreamError)

        check(
            runs,
            every_connection_is_closed,
            a_failure_is_raised,
            a_refusal_says_its_status,
            a_reply_that_ended_early_ends_with_an_error,
        )
    finally:
        server.shutdown()
        server.server_close()


def test_render_events_from_sse_lines_gives_what_arrived_and_raises_what_failed():
    reply = Reply()
    runs = run(
        _render_events_from_sse_lines,
        args=lambda: [reply.iter_lines(), AguiRunReader([])],
        patches=[Patch(reply.line, failures=[QUIET, CUT_OFF])],
        reset=[reply],
    )
    assert next(runs).return_value == WHOLE
    check(runs, what_arrived_comes_first_and_the_failure_is_raised)


def test_iterate_in_thread_gives_every_item_before_what_failed():
    reply = Reply()
    for result in run(
        _iterate_in_thread,
        args=lambda: [reply.iter_lines()],
        patches=[Patch(reply.line, failures=[QUIET])],
        reset=[reply],
    ):
        assert [result.raised] == ([f.effect for f in result.failures()] or [None])
        # One more read than there are lines finds the end.
        assert result.return_value == LINES[: len(result.calls()) - 1]


class Source:
    """A stream of render events that can be closed."""

    def __init__(self) -> None:
        self.closed = False

    def next(self, event: RenderEvent) -> RenderEvent:
        return event

    async def events(self) -> AsyncGenerator[RenderEvent, None]:
        try:
            for event in WHOLE:
                yield self.next(event)
        finally:
            self.closed = True


def test_name_failures_says_which_kind_ended_the_stream():
    # What each failure is named, or None where it stays what it was.
    names: dict[Failure, type[Exception] | None] = {
        QUIET: AgentSilenceTimeout,
        Failure(TimeoutError()): AgentSilenceTimeout,
        BUSY: AgentBusy,
        CONFLICT: AgentBusy,
        Failure(LocalAgentError(429)): AgentBusy,
        FORBIDDEN: AgentUnreachable,
        Failure(client_error(404, "ResourceNotFoundException")): AgentUnreachable,
        Failure(LocalAgentError(404)): AgentUnreachable,
        NOT_THERE: AgentUnreachable,
        Failure(ConnectionRefusedError()): AgentUnreachable,
        BROKEN: None,
        Failure(LocalAgentError(500)): None,
        Failure(ClientError({}, "InvokeAgentRuntime")): None,
        CUT_OFF: None,
        Failure(ConnectionResetError()): None,
    }
    source = Source()

    runs = run(
        _name_failures,
        args=lambda: [source.events()],
        patches=[Patch(source.next, failures=[*names])],
        reset=[source],
    )
    assert next(runs).return_value == WHOLE
    assert source.closed

    def the_failure_is_named_and_kept_as_the_cause(result: Result) -> None:
        error = result.raised
        [failure] = result.failures()
        named = names[failure]
        if named is None:
            assert error is failure.effect
        else:
            assert error is not None
            assert (type(error), error.__cause__) == (named, failure.effect)

    def what_came_before_it_is_given(result: Result) -> None:
        assert result.return_value == WHOLE[: len(result.calls()) - 1]

    def the_stream_beneath_is_closed(result: Result) -> None:
        assert source.closed

    check(
        runs,
        the_failure_is_named_and_kept_as_the_cause,
        what_came_before_it_is_given,
        the_stream_beneath_is_closed,
    )


@pytest.mark.parametrize("where", ["Runtime", "AGENT_URL", "this machine"])
def test_stream_payload_asks_the_agent_where_it_is_and_names_what_failed(
    where: str, monkeypatch: pytest.MonkeyPatch
):
    init_client(region_name="us-west-2")
    if where == "AGENT_URL":
        client = HttpAgentClient(url="http://127.0.0.1", signing=None)
        monkeypatch.setattr(agent_service, "_http_client", client)
    reply, reader = Reply(), AguiRunReader([])
    places = {
        "Runtime": agent_service._get_client().invoke_agent_runtime,
        "AGENT_URL": HttpAgentClient.invoke,
        "this machine": http.client.HTTPConnection.request,
    }
    runs = run(
        _stream_payload,
        kwargs={
            "agent_arn": AGENT_ARN if where == "Runtime" else None,
            "agent_qualifier": None,
            "payload": PAYLOAD,
            "session_id": "s-1",
            "user_id": None,
            "reader": reader,
        },
        patches=[
            Patch(
                places["Runtime"],
                fake=lambda **_: {"response": reply},
                failures=[NOT_THERE],
            ),
            Patch(
                places["AGENT_URL"], fake=lambda *_, **__: reply, failures=[NOT_THERE]
            ),
            Patch(
                places["this machine"],
                fake=lambda *_, **__: None,
                failures=[Failure(ConnectionRefusedError("refused"))],
            ),
            Patch(http.client.HTTPConnection.getresponse, fake=lambda _: reply),
            Patch(reply.line, failures=[QUIET]),
        ],
        reset=[reply, reader],
    )
    happy = next(runs)
    assert happy.return_value == WHOLE
    for place, function in places.items():
        assert len(happy.calls(to=function)) == (place == where)

    def an_agent_that_is_not_there_is_named_so(result: Result) -> None:
        if result.failed_calls(to=places[where]):
            assert isinstance(result.raised, AgentUnreachable)

    def an_agent_that_goes_quiet_is_named_so(result: Result) -> None:
        if result.failures() == [QUIET]:
            assert isinstance(result.raised, AgentSilenceTimeout)

    check(
        runs,
        an_agent_that_is_not_there_is_named_so,
        an_agent_that_goes_quiet_is_named_so,
    )


ASKED_FAILURES = [BUSY, FORBIDDEN, BROKEN, NOT_THERE, QUIET]


def test_stream_agent_events_asks_the_agent_once_whatever_it_answers():
    """The conversation goes to the agent once: sending it again is for the
    caller to decide, who knows what already arrived."""
    init_client(region_name="us-west-2")
    reply = Reply()
    invoked = agent_service._get_client().invoke_agent_runtime
    runs = run(
        stream_agent_events,
        kwargs={
            "agent_arn": AGENT_ARN,
            "agent_qualifier": None,
            "messages": [{"role": "user", "content": [{"text": "@alice: hi"}]}],
            "session_id": "s-1",
            "user_id": None,
            "thread_id": "thread-1",
        },
        patches=[
            Patch(
                invoked, fake=lambda **_: {"response": reply}, failures=ASKED_FAILURES
            ),
            Patch(reply.line, failures=[QUIET, CUT_OFF]),
        ],
        reset=[reply],
    )
    happy = next(runs)
    assert happy.return_value == WHOLE
    body = sent_to(invoked, happy)
    assert body["threadId"] == "thread-1"
    said = [(message["role"], message["content"]) for message in body["messages"]]
    assert said == [("user", "@alice: hi")]
    assert "resume" not in body

    def the_agent_is_asked_once(result: Result) -> None:
        assert len(result.calls(to=invoked)) == 1

    def a_failure_is_raised(result: Result) -> None:
        assert result.raised is not None

    check(runs, the_agent_is_asked_once, a_failure_is_raised)


def test_stream_agent_resume_events_answers_the_agent_once_whatever_it_answers():
    """The answers go to the agent once, after the conversation and what was
    held of the interrupted run."""
    init_client(region_name="us-west-2")
    reply = Reply()
    held = {"id": "a-1", "role": "assistant", "toolCalls": [{"id": "c-1"}]}
    invoked = agent_service._get_client().invoke_agent_runtime
    runs = run(
        stream_agent_resume_events,
        kwargs={
            "agent_arn": AGENT_ARN,
            "agent_qualifier": None,
            "messages": [{"role": "user", "content": [{"text": "@alice: hi"}]}],
            "held": [held],
            "answers": {"c-1": True},
            "thread_id": "thread-1",
            "session_id": "s-1",
            "user_id": "slack:T1:U1",
        },
        patches=[
            Patch(
                invoked, fake=lambda **_: {"response": reply}, failures=ASKED_FAILURES
            ),
            Patch(reply.line, failures=[QUIET, CUT_OFF]),
        ],
        reset=[reply],
    )
    happy = next(runs)
    assert happy.return_value == WHOLE
    body = sent_to(invoked, happy)
    assert body["threadId"] == "thread-1"
    asked, kept = body["messages"]
    assert (asked["content"], kept) == ("@alice: hi", held)
    assert body["resume"] == [
        {"interruptId": "c-1", "status": "resolved", "payload": True}
    ]

    def the_agent_is_answered_once(result: Result) -> None:
        assert len(result.calls(to=invoked)) == 1

    def a_failure_is_raised(result: Result) -> None:
        assert result.raised is not None

    check(runs, the_agent_is_answered_once, a_failure_is_raised)


def sent_to(invoked: Callable[..., object], result: Result) -> dict:
    """What the agent was sent, asked once."""
    [call] = result.calls(to=invoked)
    payload = call.kwargs["payload"]
    assert isinstance(payload, bytes)
    return json.loads(payload)


def test_init_client_leaves_the_agent_on_runtime_or_raises(
    monkeypatch: pytest.MonkeyPatch,
):
    made = object()

    def client(service: str, *, region_name: str, config: object) -> object:
        assert (service, region_name) == ("bedrock-agentcore", "eu-west-1")
        return made

    def addressed_by_url() -> None:
        monkeypatch.setattr(agent_service, "_client", None)
        monkeypatch.setattr(agent_service, "_http_client", object())

    wrong = Failure(ProfileNotFound(profile="welt"))
    for result in run(
        init_client,
        kwargs={"region_name": "eu-west-1"},
        patches=[Patch(boto3.client, fake=client, failures=[wrong])],
        reset=[addressed_by_url],
    ):
        assert [result.raised] == ([f.effect for f in result.failures()] or [None])
        if result.raised is None:
            assert agent_service._client is made
            assert agent_service._http_client is None


def test_init_url_client_leaves_the_agent_at_its_url_or_raises(
    monkeypatch: pytest.MonkeyPatch,
):
    def on_runtime() -> None:
        monkeypatch.setattr(agent_service, "_client", object())
        monkeypatch.setattr(agent_service, "_http_client", None)

    missing = Failure(None, label="no credentials")
    for result in run(
        init_url_client,
        kwargs={"url": ENDPOINT, "signing": ("lambda", "us-east-1")},
        patches=[
            Patch(
                Session.get_credentials,
                fake=lambda _: Credentials("AKIDEXAMPLE", "example"),
                failures=[missing],
            )
        ],
        reset=[on_runtime],
    ):
        if result.failures():
            assert isinstance(result.raised, NoCredentialsError)
        else:
            assert isinstance(agent_service._http_client, HttpAgentClient)
            assert agent_service._client is None
