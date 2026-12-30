"""I/O for invoking the agent and streaming its reply.

There is one way to invoke an agent for each kind of address: a Runtime ARN
uses `invoke_agent_runtime`; AGENT_URL uses HTTP, signed or not, to its
`/invocations` path. With neither configured, plain HTTP reaches the
AgentCore SDK's local `/invocations` endpoint. Every one sends an AG-UI
`RunAgentInput`, for a conversation turn and for a resumed run alike, and gives
the lines of the reply, which are read into render events here.
boto3 and http.client are synchronous, so the blocking invoke call and each
blocking read of the response are pushed to a worker thread to keep the
event loop free. A reply is not always read to its end — an error event, or
a failed Slack call while the reply is being rendered, ends the run there —
so the response is closed however the reading ends. A failure in the caller
leaves the stream where it was, so a caller that stops reading closes the
stream it was given, and the stream closes the read beneath it. A stream that
falls silent past the read timeout ends as `AgentSilenceTimeout`, which
tells a slow agent apart from a broken one.
"""

from __future__ import annotations

import asyncio
import http.client
import logging
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Generator,
    Iterator,
)
from contextlib import (
    AbstractAsyncContextManager,
    asynccontextmanager,
    closing,
    contextmanager,
)
from typing import Protocol, assert_never

import boto3
from botocore.config import Config
from botocore.response import StreamingBody

from app.agent_logic import (
    build_local_headers,
    build_qualifier_kwargs,
    build_user_kwargs,
    local_refusal,
    name_failure,
)
from app.agui_logic import Run, end_run, read_event, run_payload
from app.env_logic import AgentAddress, LocalAgent, RuntimeAgent, UrlAgent
from app.http_agent_service import HttpAgentClient
from app.stream_logic import (
    RenderEvent,
    UnreadableLineError,
    read_sse_line,
    split_lines,
)

logger = logging.getLogger(__name__)


# Welt puts no ceiling on how long a reply may take — that is between the
# agent and AgentCore Runtime's own limits. Hang detection is the connection
# layer's job: the read timeout bounds the silence between stream chunks, so
# a stalled connection dies while a healthy long-running stream keeps going.
# The standard retry mode retries what the service model marks retryable —
# notably the 409 RetryableConflictException a session mid-provision or
# mid-teardown answers with. It is named here so that a legacy mode set in the
# environment or a shared AWS config file, which only retries throttling codes
# and 5xx, does not take its place.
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


class Agent(Protocol):
    """An agent Welt can invoke."""

    def invoked(
        self, payload: bytes, *, session_id: str, user_id: str | None
    ) -> AbstractAsyncContextManager[Iterator[bytes]]:
        """
        Have a run open while the body reads its reply.

        Args:
            payload (bytes): The `RunAgentInput`, as JSON.
            session_id (str): The runtimeSessionId.
            user_id (str | None): The runtimeUserId, or None for a turn on
                nobody's behalf.

        Returns:
            AbstractAsyncContextManager[Iterator[bytes]]: Gives the lines of
                the reply, each waited for as it is read.
        """
        ...


def connect_agent(address: AgentAddress) -> Agent:
    """
    Prepare to invoke the agent, once at startup.

    A misconfigured credential chain then fails at boot instead of on the
    first message, and client creation (not thread-safe through boto3's
    default session) never races between worker threads.

    Args:
        address (AgentAddress): Where the agent is (`Env.agent`).

    Returns:
        Agent: The agent.
    """
    match address:
        case RuntimeAgent():
            return RuntimeAgentClient(address)
        case UrlAgent():
            return UrlAgentClient(address)
        case LocalAgent():
            # The agent may start, stop, or be swapped while Welt runs, and an
            # unreachable one surfaces as a failed reply.
            logger.info(
                "AGENT_ARN and AGENT_URL are not set — invoking the local agent at %s",
                LOCAL_AGENT_URL,
            )
            return LocalAgentClient()
        case _:
            assert_never(address)


class RuntimeAgentClient:
    """Invokes an agent on AgentCore Runtime."""

    def __init__(self, address: RuntimeAgent) -> None:
        """
        Create the client.

        Args:
            address (RuntimeAgent): Where the agent is. Its region comes from
                the ARN instead of ambient configuration.
        """
        self._address = address
        self._client = boto3.client(
            "bedrock-agentcore", region_name=address.region, config=_CLIENT_CONFIG
        )

    @asynccontextmanager
    async def invoked(
        self, payload: bytes, *, session_id: str, user_id: str | None
    ) -> AsyncGenerator[Iterator[bytes]]:
        """Have a run open while the body reads its reply (see `Agent`)."""
        response = await asyncio.to_thread(
            self._client.invoke_agent_runtime,
            agentRuntimeArn=self._address.arn,
            runtimeSessionId=session_id,
            contentType="application/json",
            accept="text/event-stream",
            payload=payload,
            **build_user_kwargs(user_id),
            **build_qualifier_kwargs(self._address.qualifier),
        )
        body = response.get("response")
        if not isinstance(body, StreamingBody):
            raise TypeError("InvokeAgentRuntime answered without a reply")
        with closing(body):
            yield body.iter_lines()


class UrlAgentClient:
    """Invokes an agent served over HTTP anywhere."""

    def __init__(self, address: UrlAgent) -> None:
        """
        Create the client.

        Args:
            address (UrlAgent): Where the agent is.
        """
        self._http = HttpAgentClient(url=address.url, signing=address.signing)

    @asynccontextmanager
    async def invoked(
        self, payload: bytes, *, session_id: str, user_id: str | None
    ) -> AsyncGenerator[Iterator[bytes]]:
        """Have a run open while the body reads its reply (see `Agent`)."""
        body = await asyncio.to_thread(
            self._http.invoke, payload, session_id=session_id, user_id=user_id
        )
        with closing(body):
            yield body.iter_lines()


class LocalAgentClient:
    """Invokes the agent that the AgentCore SDK serves on this machine."""

    @asynccontextmanager
    async def invoked(
        self, payload: bytes, *, session_id: str, user_id: str | None
    ) -> AsyncGenerator[Iterator[bytes]]:
        """
        Have a run open while the body reads its reply (see `Agent`).

        The runtimeUserId has no local counterpart — the SDK exposes no header
        for it — so local agents see no caller identity.
        """
        with closing(
            http.client.HTTPConnection(
                LOCAL_AGENT_HOST, LOCAL_AGENT_PORT, timeout=LOCAL_AGENT_TIMEOUT
            )
        ) as connection:
            response = await asyncio.to_thread(
                _ask_local_agent, connection, payload, session_id
            )
            refusal = local_refusal(response.status)
            if refusal is not None:
                raise refusal
            # read1 rather than iterating the response for its lines: iterating
            # ends quietly when the stream is cut off mid-reply — the agent gone
            # before its last chunk — as if the reply were complete, and a reply
            # that renders nothing opens no message, so the failure would reach
            # no one. read1 raises IncompleteRead there instead.
            yield split_lines(iter(lambda: response.read1(_LOCAL_READ_SIZE), b""))


def _ask_local_agent(
    connection: http.client.HTTPConnection, payload: bytes, session_id: str
) -> http.client.HTTPResponse:
    """Send a run to the local agent, and wait for its answer to begin."""
    connection.request(
        "POST", "/invocations", body=payload, headers=build_local_headers(session_id)
    )
    return connection.getresponse()


async def stream_run(
    agent: Agent, run: Run, *, session_id: str, user_id: str | None
) -> AsyncGenerator[RenderEvent]:
    """
    Ask the agent for a run, and stream what it replies.

    Args:
        agent (Agent): The agent.
        run (Run): The run.
        session_id (str): The runtimeSessionId (Slack thread/DM key).
        user_id (str | None): The runtimeUserId (verified Slack identity),
            or None for a turn on nobody's behalf.

    Yields:
        RenderEvent: Text deltas, tool-use indicators, and stream errors. A
            caller that stops reading before the end closes it.
    """
    state = run.state
    with failures_named():
        async with agent.invoked(
            run_payload(run), session_id=session_id, user_id=user_id
        ) as lines:
            async for line in _iterate_in_thread(lines):
                event = read_sse_line(line)
                if event is None:
                    continue
                if isinstance(event, UnreadableLineError):
                    logger.debug("Ignoring unparseable SSE line: %.200s", event)
                    continue
                state, rendered = read_event(state, event)
                for render_event in rendered:
                    yield render_event
    for render_event in end_run(state):
        yield render_event


@contextmanager
def failures_named() -> Generator[None]:
    """
    Have a failure of the body named, where a caller can act on it.

    Only the agent's stream runs inside, so a bare TimeoutError here (which
    asyncio raises too) can only be a read.
    """
    try:
        yield
    except Exception as error:
        named = name_failure(error)
        if named is None:
            raise
        raise named from error


async def _iterate_in_thread(items: Iterator[bytes]) -> AsyncIterator[bytes]:
    """Read an iterator whose every step blocks, each on a worker thread."""
    # None marks the end because StopIteration cannot cross the thread boundary.
    while (item := await asyncio.to_thread(_next_or_none, items)) is not None:
        yield item


def _next_or_none(items: Iterator[bytes]) -> bytes | None:
    """Take the next item, or None at the end."""
    return next(items, None)
