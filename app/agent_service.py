"""I/O for invoking the agent and streaming its reply.

The invoke paths share one render-event surface. A Runtime ARN uses
`invoke_agent_runtime`, optionally with a Gateway endpoint override; a
harness ARN uses `invoke_harness`. A Gateway URL without an ARN uses signed
HTTP to its target's `/invocations` path. With neither configured, plain
HTTP reaches the AgentCore SDK's local `/invocations` endpoint.
Runtime, Gateway, and local agents receive `messages` for a conversation
turn or `interrupt_responses` to resume an interrupted run, or an AG-UI
`RunAgentInput` for both where the agent speaks AG-UI.
boto3 and http.client are synchronous, so the blocking invoke call and each
blocking read of the response are pushed to a worker thread to keep the
event loop free. A reply is not always read to its end — an error event, or
a failed Slack call while the reply is being rendered, ends the run there —
so every path closes its response on the way out instead of leaving the
connection to be reclaimed whenever the stream is finalized. A stream that
falls silent past the read timeout ends as `AgentSilenceTimeout`, which
tells a slow agent apart from a broken one.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import logging
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    ReadTimeoutError,
)

from app.agent_logic import (
    build_qualifier_kwargs,
    build_user_kwargs,
    classify_refusal,
    is_harness_arn,
)
from app.agui_logic import AguiRunReader, build_run_input
from app.converse_logic import Message, keep_messages_after_last_assistant
from app.http_agent_service import HttpAgentClient
from app.stream_logic import (
    RenderEvent,
    harness_final_stop_error,
    parse_harness_event,
    parse_sse_data_line,
    parse_stream_events,
    split_lines,
)

logger = logging.getLogger(__name__)

# Reads one decoded event of the reply, in the dialect the agent speaks.
ParseEvent = Callable[[dict], Sequence[RenderEvent]]


class AgentSilenceTimeout(Exception):
    """The agent sent nothing for long enough that the read timeout fired."""


class AgentBusy(Exception):
    """The agent refused the invocation for now, after the retries."""


class AgentUnreachable(Exception):
    """Welt may not call the agent, or the agent is not there."""


class LocalAgentError(Exception):
    """The local agent answered with a status other than success."""

    def __init__(self, status: int) -> None:
        """
        Keep the status.

        Args:
            status (int): The HTTP status.
        """
        super().__init__(f"The local agent answered {status}")
        self.status = status


_client = None
_http_client: HttpAgentClient | None = None

# Welt puts no ceiling on how long a reply may take — that is between the
# agent and AgentCore Runtime's own limits. Hang detection is the connection
# layer's job: the read timeout bounds the silence between stream chunks, so
# a stalled connection dies while a healthy long-running stream keeps going.
# The standard retry mode retries what the service model marks retryable —
# notably the 409 RetryableConflictException a session mid-provision or
# mid-teardown answers with — where the default legacy mode only retries
# throttling codes and 5xx.
_CLIENT_CONFIG = Config(read_timeout=60, retries={"mode": "standard"})

# Where local mode finds the agent: the AgentCore SDK's local server, which
# serves the same /invocations + SSE surface as the Runtime, on its default
# port. http.client (rather than urllib) keeps a developer's HTTP_PROXY out
# of the way — these requests must reach localhost directly.
LOCAL_AGENT_HOST = "localhost"
LOCAL_AGENT_PORT = 8080
LOCAL_AGENT_URL = f"http://{LOCAL_AGENT_HOST}:{LOCAL_AGENT_PORT}"

# The socket timeout plays the same role as the boto3 read timeout above:
# it bounds each blocking read, not the whole reply.
LOCAL_AGENT_TIMEOUT = 60

# The most one read of the local agent's reply takes.
_LOCAL_READ_SIZE = 65536


def init_client(
    *, region_name: str, gateway_url: str | None = None, gateway_only: bool = False
) -> None:
    """
    Create the shared bedrock-agentcore client.

    Called once at startup, before any listener runs: a misconfigured
    credential chain then fails at boot instead of on the first message,
    and client creation (not thread-safe through boto3's default session)
    never races between worker threads.

    Args:
        region_name (str): The signing region (`Env.agent_region`), derived
            from the ARN or Gateway URL instead of ambient configuration.
        gateway_url (str | None): IAM-authenticated Gateway target base URL,
            or None to invoke Runtime directly.
        gateway_only (bool): Whether no ARN is configured, selecting signed
            HTTP instead of the Runtime SDK's endpoint-override mode.

    Returns:
        None
    """
    global _client, _http_client
    _client = None
    _http_client = None
    if gateway_only and gateway_url is not None:
        _http_client = HttpAgentClient(
            url=gateway_url, signing=("bedrock-agentcore", region_name)
        )
    else:
        _client = boto3.client(
            "bedrock-agentcore",
            region_name=region_name,
            endpoint_url=gateway_url,
            config=_CLIENT_CONFIG,
        )


def init_url_client(*, url: str, signing: tuple[str, str] | None) -> None:
    """
    Address the agent at AGENT_URL, once at startup.

    Args:
        url (str): The agent's base URL (`Env.agent_url`).
        signing (tuple[str, str] | None): The SigV4 service name and region
            (`Env.agent_sigv4_service`, `Env.agent_sigv4_region`), or None
            to send the requests unsigned.

    Returns:
        None
    """
    global _client, _http_client
    _client = None
    _http_client = HttpAgentClient(url=url, signing=signing)


def _get_client():
    if _client is None:
        raise RuntimeError("agent_service.init_client() must be called at startup")
    return _client


def log_local_mode() -> None:
    """
    Announce local mode, once at startup.

    Local mode's counterpart to `init_client`: with no ARN, Gateway URL or
    AGENT_URL configured, this log line names the local target. The agent
    may start, stop, or be swapped while Welt runs, and an unreachable one
    surfaces as a failed reply.

    Returns:
        None
    """
    logger.info(
        "AGENT_ARN, AGENT_GATEWAY_URL and AGENT_URL are not set — invoking the local agent at %s",
        LOCAL_AGENT_URL,
    )


def stream_agent_events(
    *,
    agent_arn: str | None,
    agent_qualifier: str | None,
    messages: list[Message],
    session_id: str,
    user_id: str | None,
    agent_manages_history: bool,
    agui_thread_id: str | None = None,
    last_is_posted: bool = True,
) -> AsyncIterator[RenderEvent]:
    """
    Invoke the agent and stream render events parsed from its reply.

    Args:
        agent_arn (str | None): The ARN of the AgentCore Runtime agent or
            managed harness to invoke, or None for an agent addressed by URL
            (a Gateway's or AGENT_URL) or for local mode.
        agent_qualifier (str | None): The endpoint to invoke on that target
            (`Env.agent_qualifier`), or None for the DEFAULT endpoint.
        messages (list[Message]): The conversation, Converse-shaped.
        session_id (str): The runtimeSessionId (Slack thread/DM key).
        user_id (str | None): The runtimeUserId (verified Slack identity),
            or None for a turn on nobody's behalf.
        agent_manages_history (bool): Whether the agent keeps the
            conversation history itself (`Env.agent_manages_history`). If
            so, only the messages it has not seen yet are sent — re-sending
            the whole thread would duplicate its stored history.
        agui_thread_id (str | None): The AG-UI thread to run on, for an
            agent that speaks AG-UI; None for Welt's own wire.
        last_is_posted (bool): Whether the last message is in the thread, as
            a queued request is not.

    Returns:
        AsyncIterator[RenderEvent]: Text deltas, tool-use indicators, and
            stream errors.
    """
    if agent_manages_history:
        messages = keep_messages_after_last_assistant(messages)
    if agent_arn is not None and is_harness_arn(agent_arn):
        return _name_failures(
            _stream_harness_events(
                harness_arn=agent_arn,
                qualifier=agent_qualifier,
                messages=messages,
                session_id=session_id,
                user_id=user_id,
            )
        )
    if agui_thread_id is None:
        payload: dict = {"messages": messages}
        parse: ParseEvent = parse_stream_events
    else:
        run_id = str(uuid4())
        payload = build_run_input(
            messages,
            thread_id=agui_thread_id,
            run_id=run_id,
            # A thread that outlives the turn already holds messages, so
            # these are named after the run instead.
            message_id_prefix=run_id if agent_manages_history else agui_thread_id,
        )
        ids = [message["id"] for message in payload["messages"]]
        # An agent that keeps the history keeps the paused calls in it.
        parse = AguiRunReader(
            None if agent_manages_history else (ids if last_is_posted else ids[:-1]),
            sent_ids=ids,
        )
    return _stream_payload(
        agent_arn=agent_arn,
        agent_qualifier=agent_qualifier,
        payload=payload,
        session_id=session_id,
        user_id=user_id,
        parse=parse,
    )


def stream_agent_resume_events(
    *,
    agent_arn: str | None,
    agent_qualifier: str | None,
    interrupt_responses: dict,
    session_id: str,
    user_id: str,
) -> AsyncIterator[RenderEvent]:
    """
    Resume an interrupted run with the collected answers.

    Never the harness path: interrupts only ever come from a runtime or
    local agent, so this is only reached for one (a press on a button left
    over from an earlier runtime target after AGENT_ARN moved to a harness
    simply fails, surfacing through the usual reply-failure route).

    Args:
        agent_arn (str | None): The ARN of the AgentCore Runtime agent to
            resume, or None for an agent addressed by URL or for local mode.
        agent_qualifier (str | None): The endpoint the interrupted run was
            invoked on, so the resume reaches the same agent version.
        interrupt_responses (dict): The collected answers, one value per
            interrupt id (`interrupt_logic.build_interrupt_responses`).
        session_id (str): The runtimeSessionId the interrupted run used.
        user_id (str): The runtimeUserId (the presser's verified identity).

    Returns:
        AsyncIterator[RenderEvent]: The resumed reply's render events.
    """
    return _stream_payload(
        agent_arn=agent_arn,
        agent_qualifier=agent_qualifier,
        payload={"interrupt_responses": interrupt_responses},
        session_id=session_id,
        user_id=user_id,
        parse=parse_stream_events,
    )


def stream_agui_resume_events(
    *,
    agent_arn: str | None,
    agent_qualifier: str | None,
    messages: list[Message],
    held: Sequence[dict],
    answers: Mapping[str, object],
    thread_id: str,
    session_id: str,
    user_id: str,
    agent_manages_history: bool,
) -> AsyncIterator[RenderEvent]:
    """
    Resume an interrupted AG-UI run with the collected answers.

    AG-UI resumes with a new run on the same thread, which carries the
    conversation as any run does.

    Args:
        agent_arn (str | None): As for `stream_agent_resume_events`.
        agent_qualifier (str | None): As for `stream_agent_resume_events`.
        messages (list[Message]): The conversation the interrupted run was
            given, or none of it for an agent that keeps the history itself.
        held (Sequence[dict]): The messages held from that run.
        answers (Mapping[str, object]): The answer per interrupt id.
        thread_id (str): The AG-UI thread the questions were asked on.
        session_id (str): The runtimeSessionId the interrupted run used.
        user_id (str): The runtimeUserId (the presser's verified identity).
        agent_manages_history (bool): Whether the agent keeps the history.

    Returns:
        AsyncIterator[RenderEvent]: The resumed reply's render events.
    """
    payload = build_run_input(
        messages,
        thread_id=thread_id,
        run_id=str(uuid4()),
        message_id_prefix=thread_id,
        held=held,
        answers=answers,
    )
    from_thread = payload["messages"][: len(messages)]
    return _stream_payload(
        agent_arn=agent_arn,
        agent_qualifier=agent_qualifier,
        payload=payload,
        session_id=session_id,
        user_id=user_id,
        # A run that stops again shows what was held before as well, and it
        # is held again with the rest.
        parse=AguiRunReader(
            None
            if agent_manages_history
            else [message["id"] for message in from_thread],
            sent_ids=[message["id"] for message in payload["messages"]],
        ),
    )


def _stream_payload(
    *,
    agent_arn: str | None,
    agent_qualifier: str | None,
    payload: dict,
    session_id: str,
    user_id: str | None,
    parse: ParseEvent,
) -> AsyncIterator[RenderEvent]:
    """Send a payload to wherever the agent is, and stream what it replies."""
    if agent_arn is None and _http_client is not None:
        events = _stream_http_events(
            payload=payload, session_id=session_id, user_id=user_id, parse=parse
        )
    elif agent_arn is None:
        events = _stream_local_events(
            payload=payload, session_id=session_id, parse=parse
        )
    else:
        events = _stream_runtime_events(
            agent_arn=agent_arn,
            qualifier=agent_qualifier,
            payload=payload,
            session_id=session_id,
            user_id=user_id,
            parse=parse,
        )
    return _name_failures(events)


async def _name_failures(
    events: AsyncIterator[RenderEvent],
) -> AsyncIterator[RenderEvent]:
    # A read timeout means the stream went quiet, which is not always a
    # stalled connection: a model that thinks before it speaks sends nothing
    # while it does. Naming that case as its own exception is what lets a
    # caller say so instead of reporting a broken reply. Wrapping all invoke
    # paths here keeps the two timeout flavours — boto3's and the socket's —
    # in one place, and only the agent's stream runs inside this scope, so a
    # bare TimeoutError here (which asyncio raises too) can only be a read.
    try:
        async for render_event in events:
            yield render_event
    except (ReadTimeoutError, TimeoutError) as error:
        raise AgentSilenceTimeout from error
    except (EndpointConnectionError, ConnectionRefusedError) as error:
        raise AgentUnreachable from error
    except (ClientError, LocalAgentError) as error:
        status = (
            error.status
            if isinstance(error, LocalAgentError)
            else error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        )
        match classify_refusal(status):
            case "busy":
                raise AgentBusy from error
            case "unreachable":
                raise AgentUnreachable from error
        raise


async def _stream_runtime_events(
    *,
    agent_arn: str,
    qualifier: str | None,
    payload: dict,
    session_id: str,
    user_id: str | None,
    parse: ParseEvent,
) -> AsyncIterator[RenderEvent]:
    payload_bytes = json.dumps(payload).encode("utf-8")

    def invoke() -> dict:
        return _get_client().invoke_agent_runtime(
            agentRuntimeArn=agent_arn,
            runtimeSessionId=session_id,
            contentType="application/json",
            accept="text/event-stream",
            payload=payload_bytes,
            **build_user_kwargs(user_id),
            **build_qualifier_kwargs(qualifier),
        )

    response = await asyncio.to_thread(invoke)
    stream = response["response"]
    try:
        lines: Iterator[bytes] = stream.iter_lines()
        async for render_event in _render_events_from_sse_lines(lines, parse):
            yield render_event
    finally:
        stream.close()


async def _stream_http_events(
    *, payload: dict, session_id: str, user_id: str | None, parse: ParseEvent
) -> AsyncIterator[RenderEvent]:
    if _http_client is None:
        raise RuntimeError("agent_service.init_client() must be called at startup")
    stream = await asyncio.to_thread(
        _http_client.invoke, payload=payload, session_id=session_id, user_id=user_id
    )
    try:
        async for event in _render_events_from_sse_lines(stream.iter_lines(), parse):
            yield event
    finally:
        stream.close()


async def _stream_local_events(
    *, payload: dict, session_id: str, parse: ParseEvent
) -> AsyncIterator[RenderEvent]:
    connection = http.client.HTTPConnection(
        LOCAL_AGENT_HOST, LOCAL_AGENT_PORT, timeout=LOCAL_AGENT_TIMEOUT
    )

    def invoke() -> http.client.HTTPResponse:
        # The runtimeSessionId travels in the header the SDK's local server
        # reads; the runtimeUserId has no local counterpart — the SDK exposes
        # no header for it — so local agents see no caller identity.
        connection.request(
            "POST",
            "/invocations",
            body=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": session_id,
            },
        )
        response = connection.getresponse()
        # A Runtime invoke fails as an exception boto3 raises; a local one
        # answers with a status and raises nothing. Left at that, the error
        # body parses as an event stream carrying nothing, and a reply that
        # renders nothing opens no message — the failure would reach no one.
        # What went wrong is the local agent's own to report, on the console
        # it runs in, so the status is all this carries.
        if not 200 <= response.status < 300:
            raise LocalAgentError(response.status)
        return response

    try:
        response = await asyncio.to_thread(invoke)
        # read1 rather than iterating the response for its lines: iterating
        # ends quietly when the stream is cut off mid-reply — the agent gone
        # before its last chunk — as if the reply were complete, and a reply
        # that renders nothing opens no message, so the failure would reach
        # no one. read1 raises IncompleteRead there instead.
        chunks = iter(lambda: response.read1(_LOCAL_READ_SIZE), b"")
        async for render_event in _render_events_from_sse_lines(
            split_lines(chunks), parse
        ):
            yield render_event
    finally:
        connection.close()


async def _render_events_from_sse_lines(
    lines: Iterator[bytes], parse: ParseEvent
) -> AsyncIterator[RenderEvent]:
    async for line in _iterate_in_thread(lines):
        decoded_line = line.decode("utf-8")
        event = parse_sse_data_line(decoded_line)
        if event is None:
            # A non-blank line that parses to nothing usually means the agent
            # yielded something the Runtime SDK could not keep as JSON (it
            # degrades such events to a quoted string), so leave a trace.
            if decoded_line.strip():
                logger.debug("Ignoring unparseable SSE line: %.200s", decoded_line)
            continue
        for render_event in parse(event):
            yield render_event
    if isinstance(parse, AguiRunReader):
        for render_event in parse.end():
            yield render_event


async def _stream_harness_events(
    *,
    harness_arn: str,
    qualifier: str | None,
    messages: list[Message],
    session_id: str,
    user_id: str | None,
) -> AsyncIterator[RenderEvent]:
    def invoke() -> dict:
        return _get_client().invoke_harness(
            harnessArn=harness_arn,
            runtimeSessionId=session_id,
            messages=messages,
            **build_user_kwargs(user_id),
            **build_qualifier_kwargs(qualifier),
        )

    response = await asyncio.to_thread(invoke)
    stream = response["stream"]
    last_stop_reason: object = None
    try:
        events: Iterator[dict] = iter(stream)
        async for event in _iterate_in_thread(events):
            message_stop = event.get("messageStop")
            if isinstance(message_stop, dict):
                last_stop_reason = message_stop.get("stopReason")
            render_event = parse_harness_event(event)
            if render_event is not None:
                yield render_event
    finally:
        stream.close()
    stop_error = harness_final_stop_error(last_stop_reason)
    if stop_error is not None:
        yield stop_error


async def _iterate_in_thread[T](items: Iterator[T]) -> AsyncIterator[T]:
    # Each blocking read waits in a worker thread; a None sentinel marks the
    # end because StopIteration cannot cross the thread boundary.
    def next_item() -> T | None:
        return next(items, None)

    while True:
        item = await asyncio.to_thread(next_item)
        if item is None:
            break
        yield item
