"""Pure logic for addressing the agent behind an AgentCore invoke call.

This module decides *where* a conversation goes and *as whom*: the Runtime
and endpoint the configured ARN names, the runtimeSessionId that keys the
conversation (one Slack thread = one session), and the runtimeUserId that
carries the verified Slack identity. The request payload lives in
`agui_logic`, built from the conversation `converse_logic` reads.
"""

from __future__ import annotations

from typing import Literal

# InvokeAgentRuntime takes a runtimeSessionId of 33 to 256 characters.
RUNTIME_SESSION_ID_MIN_LENGTH = 33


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
