"""Pure logic for addressing the agent behind an AgentCore invoke call.

This module decides *where* a conversation goes and *as whom*: the Runtime
and endpoint the configured ARN names, the runtimeSessionId that keys the
conversation (one Slack thread = one session), and the runtimeUserId that
carries the verified Slack identity. It also names the ways an invocation
fails. The request payload lives in `agui_logic`, built from the
conversation `converse_logic` reads.
"""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from botocore.exceptions import ClientError, ReadTimeoutError
from botocore.exceptions import ConnectionError as AwsConnectionError

# InvokeAgentRuntime takes a runtimeSessionId of 33 to 256 characters.
RUNTIME_SESSION_ID_MIN_LENGTH = 33

# What InvokeAgentRuntime answers, with a 402, when the account is over a
# quota, such as the sessions it may have at once.
QUOTA_EXCEEDED_CODE = "ServiceQuotaExceededException"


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


def build_runtime_session_id(
    *, team_id: str | None, channel_id: str, thread_ts: str
) -> str:
    """
    Build the AgentCore runtimeSessionId for a Slack conversation.

    The session key is the reply thread — one thread is one conversation, in
    channels and DMs alike — so an agent using AgentCore Memory continues the
    right conversation. The format is "slack_<team>_<channel>_<thread_ts>"
    ("-" when the team is unknown, the timestamp's dot flattened to "-").
    Padded with "_" to the 33-character minimum InvokeAgentRuntime takes, in
    case Slack IDs run shorter than usual.

    Args:
        team_id (str | None): The Slack team ID.
        channel_id (str): The Slack channel ID.
        thread_ts (str): The thread timestamp Welt replies into.

    Returns:
        str: A deterministic session ID at least 33 characters long.
    """
    joined = "_".join(
        ["slack", team_id or "-", channel_id, thread_ts.replace(".", "-")]
    )
    return joined.ljust(RUNTIME_SESSION_ID_MIN_LENGTH, "_")


def build_runtime_user_id(*, team_id: str | None, user_id: str) -> str:
    """
    Build the AgentCore runtimeUserId for a verified Slack user.

    Welt has authenticated the Slack connection, so the agent may trust this
    identity (e.g. as an AgentCore Memory actor key) as long as only Welt's
    IAM role can invoke it.

    Args:
        team_id (str | None): The Slack team ID.
        user_id (str): The verified Slack user ID.

    Returns:
        str: The identity string, e.g. ``slack:T0123456:U0123456``.
    """
    return f"slack:{team_id or '-'}:{user_id}"


def parse_arn_region(arn: str) -> str | None:
    """
    Extract the region from an AgentCore ARN.

    The ARN already names the region the bedrock-agentcore client must call,
    so Welt derives it from AGENT_ARN instead of asking for a separate region
    setting — a separately configured region could only repeat the ARN or
    contradict it.

    Args:
        arn (str): The ARN configured as the agent target.

    Returns:
        str | None: The region, or None if the ARN does not carry one.
    """
    parts = arn.split(":", 5)
    if len(parts) == 6 and parts[3]:
        return parts[3]
    return None


def classify_refusal(status: int | None) -> Literal["busy", "unreachable"] | None:
    """
    Say why an agent refused an invocation, where its status settles that.

    Neither kind comes from the conversation, so no shorter one avoids it.
    Any other status may: a conversation too long to start on fails as a
    server error, for one.

    Args:
        status (int | None): The HTTP status of the refusal, if it had one.

    Returns:
        Literal["busy", "unreachable"] | None: "busy" when a later try may
            pass, "unreachable" when Welt may not call the agent or it is not
            there, and None otherwise.
    """
    if status in (409, 429):
        return "busy"
    if status in (401, 403, 404):
        return "unreachable"
    return None


def name_failure(error: Exception) -> Exception | None:
    """
    Name what ended the agent's stream, where a caller can act on it.

    A read timeout means the stream went quiet, which is not always a
    stalled connection: a model that thinks before it speaks sends nothing
    while it does. Naming that case is what lets a caller say so instead of
    reporting a broken reply. The timeout comes in two flavours, boto3's and
    the socket's.

    A connection that was never made means the agent is not there: refused,
    unanswered, or stopped at the name, the proxy or the certificate. boto3
    raises one kind of error for all of those, and another for a connection
    lost later.

    An account over a Runtime quota is told by its error code: from an agent
    served elsewhere, the same status can mean something a wait does not mend.

    Args:
        error (Exception): What reading the agent's stream raised.

    Returns:
        Exception | None: `AgentSilenceTimeout`, `AgentBusy`, or
            `AgentUnreachable`, to raise from the error; None for any other
            failure, which stays what it is.
    """
    if isinstance(error, (ReadTimeoutError, TimeoutError)):
        return AgentSilenceTimeout()
    if isinstance(error, (AwsConnectionError, ConnectionRefusedError)):
        return AgentUnreachable()
    if isinstance(error, LocalAgentError):
        status = error.status
    elif isinstance(error, ClientError):
        if error.response.get("Error", {}).get("Code") == QUOTA_EXCEEDED_CODE:
            return AgentBusy()
        status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    else:
        return None
    match classify_refusal(status):
        case "busy":
            return AgentBusy()
        case "unreachable":
            return AgentUnreachable()
    return None


def read_refusal_body(body: bytes) -> bytes:
    """
    Give a refusal's body in a form botocore's parser takes.

    The parser reads UTF-8, and takes any JSON in it for an object, as AWS
    sends. An agent served elsewhere, or a proxy in front of it, may answer
    with a JSON string or a page in another encoding, which becomes the
    message here.

    Args:
        body (bytes): The body, as it came.

    Returns:
        bytes: The body, as UTF-8 that is a JSON object or no JSON at all.
    """
    text = body.decode("utf-8", errors="replace")
    try:
        parsed = json.loads(text)
    except ValueError:
        return text.encode()
    if isinstance(parsed, dict):
        return text.encode()
    return json.dumps({"message": text}).encode()


def build_invoke_headers(
    payload: bytes, *, session_id: str, user_id: str | None
) -> dict[str, str]:
    """
    Build the headers of an invocation sent over HTTP.

    Lambda Web Functions take the payload hash from its header rather than
    reading the body, and reject a signed request without it; to any other
    SigV4 service it is the hash the signature covers anyway.

    Args:
        payload (bytes): The request body.
        session_id (str): The runtimeSessionId.
        user_id (str | None): The runtimeUserId, or None for a turn on
            nobody's behalf, which names no user.

    Returns:
        dict[str, str]: The headers, before any signing.
    """
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": session_id,
        "X-Amz-Content-SHA256": hashlib.sha256(payload).hexdigest(),
    }
    if user_id is None:
        return headers
    return {**headers, "X-Amzn-Bedrock-AgentCore-Runtime-User-Id": user_id}


def build_user_kwargs(user_id: str | None) -> dict[str, str]:
    """
    Build the caller argument InvokeAgentRuntime takes.

    InvokeAgentRuntime accepts the caller as an optional `runtimeUserId`,
    and does not accept None for it: a turn on
    nobody's behalf, such as a request from outside Slack, leaves it out.

    Args:
        user_id (str | None): The runtimeUserId, or None for nobody.

    Returns:
        dict[str, str]: Keyword arguments to spread into the invoke call.
    """
    return {} if user_id is None else {"runtimeUserId": user_id}


def build_qualifier_kwargs(qualifier: str | None) -> dict[str, str]:
    """
    Build the endpoint argument InvokeAgentRuntime takes.

    InvokeAgentRuntime accepts the target endpoint as an optional
    `qualifier`, and does not accept None for it: no endpoint
    means leaving the argument out, which AgentCore resolves to the DEFAULT
    endpoint.

    Args:
        qualifier (str | None): The configured endpoint name
            (`Env.agent_qualifier`), or None for the DEFAULT endpoint.

    Returns:
        dict[str, str]: Keyword arguments to spread into the invoke call.
    """
    return {} if qualifier is None else {"qualifier": qualifier}


def split_endpoint_arn(arn: str) -> tuple[str, str | None]:
    """
    Split an endpoint ARN into the resource ARN and the endpoint name.

    The console shows a Runtime under two ARNs: its own (`...:runtime/<id>`)
    and its endpoint's (`.../runtime-endpoint/<name>`). InvokeAgentRuntime
    does not take the endpoint ARN — it names the endpoint through its
    `qualifier` argument instead, and rejects an endpoint ARN passed as the
    resource as one that does not exist — so a configured endpoint ARN is
    split into the two.

    Args:
        arn (str): A Runtime ARN, with or without an endpoint.

    Returns:
        tuple[str, str | None]: The resource ARN and the endpoint name, or
            the ARN unchanged and None when it names no endpoint.
    """
    resource_arn, separator, endpoint = arn.partition("/runtime-endpoint/")
    if separator and endpoint:
        return resource_arn, endpoint
    return arn, None


def is_harness_arn(arn: str) -> bool:
    """
    Check whether an AgentCore ARN points at a managed harness.

    Welt invokes Runtime agents only, and refuses a harness ARN at startup
    rather than send it a request it cannot take.

    Args:
        arn (str): The ARN configured as the agent target.

    Returns:
        bool: True if the ARN's resource is a harness.
    """
    parts = arn.split(":", 5)
    return len(parts) == 6 and parts[5].startswith("harness/")
