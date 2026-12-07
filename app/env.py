"""Environment configuration for the Welt frontend.

All environment variables are read and validated in one place, at startup:
`load_env` turns the process environment into a fully validated `Env`, so a
missing or inconsistent setting fails at boot instead of on the first
message, and the rest of the app never touches `os.environ`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass

from cobito import Modality, parse_file_input_modalities, queue_region

from app.agent_logic import is_harness_arn, parse_arn_region, split_endpoint_arn


@dataclass(frozen=True)
class Env:
    """Validated configuration read from environment variables."""

    # An AgentCore Runtime agent ARN. An endpoint ARN is split on load: the
    # Runtime ARN stays here and the endpoint name goes to `agent_qualifier`,
    # the way InvokeAgentRuntime takes them. None selects `agent_url`, or
    # local HTTP mode when that is unset too.
    agent_arn: str | None
    # The region of `agent_arn`. None whenever `agent_arn` is.
    agent_region: str | None
    # The endpoint `agent_arn` named, sent as InvokeAgentRuntime's
    # `qualifier`. None sends no qualifier at all, which AgentCore resolves to
    # the DEFAULT endpoint — so an ARN that names no endpoint gets DEFAULT.
    # Only a Runtime has endpoints, so this is None whenever `agent_arn` is.
    agent_qualifier: str | None
    # The base URL of an agent served over HTTP anywhere — through an
    # AgentCore Gateway, on AWS Lambda, in a container, on another host —
    # that Welt POSTs to at `/invocations`. Set only when `agent_arn` is not.
    agent_url: str | None
    # The service name and region Welt signs `agent_url` requests for with
    # SigV4, from AGENT_SIGV4_SERVICE and AGENT_SIGV4_REGION; None sends the
    # requests unsigned.
    agent_sigv4: tuple[str, str] | None
    # The Slack bot token (xoxb) for Web API calls. Transport credentials
    # (the Socket Mode xapp token, the HTTP signing secret) belong to the
    # entry points, which read them with `require_env`.
    slack_bot_token: str
    # Logging level for Welt's own loggers: the `app` package, the entry
    # points, and `cobito`, which holds Welt's Slack side. Dependencies
    # follow `deps_log_level` instead.
    log_level: str
    # Logging level for everything else — the root logger, which dependency
    # libraries (botocore, slack_bolt, ...) inherit. Separate from
    # `log_level` because botocore's DEBUG output includes credential
    # material (the Authorization header, the string to sign), so raising
    # Welt's verbosity must not drag the dependencies along.
    deps_log_level: str
    # Markdown characters buffered in memory before each chat.appendStream
    # call; larger values mean fewer API calls (chat.appendStream is
    # rate-limit Tier 4).
    slack_stream_buffer_size: int
    # Converse content-block modalities ("image", "document", "video") to
    # accept from Slack. Empty disables file input entirely.
    file_input_modalities: tuple[Modality, ...]
    # The SQS queue Socket Mode answers requests from outside Slack from,
    # checked to be a queue URL; None when Welt reads no queue. On Lambda the
    # requests come from the queue's trigger instead, which needs no URL.
    sqs_queue_url: str | None
    # The S3 bucket for paused AG-UI runs too large for a Slack message's
    # metadata; None keeps only what fits.
    paused_run_bucket: str | None
    # The S3 bucket Welt keeps copies of Slack files in, so a file is
    # downloaded once rather than on every reply; None downloads each time.
    file_bucket: str | None
    # Warnings collected during validation: settings Welt ignores because
    # nothing reads them in this configuration. The entry points log
    # these once logging is configured (load_env runs before that, because
    # the logging level itself comes from the environment).
    boot_warnings: tuple[str, ...]


def load_env(environ: Mapping[str, str]) -> Env:
    """
    Read and validate Welt's configuration from environment variables.

    Args:
        environ (Mapping[str, str]): The process environment (`os.environ`).

    With AGENT_ARN, Welt invokes that AgentCore Runtime agent. With AGENT_URL
    instead, Welt POSTs to that agent over HTTP, signed with SigV4 when
    AGENT_SIGV4_SERVICE and AGENT_SIGV4_REGION name what to sign for. With
    neither set, Welt invokes the local agent over HTTP;
    `agent_service.log_local_mode` names that target URL in the log.

    AGENT_ARN carries the endpoint too: an ARN that names one
    (`.../runtime-endpoint/<name>`) is split into the Runtime ARN the invoke
    call takes and the qualifier that selects the endpoint, and an ARN that
    names none resolves to DEFAULT.

    Settings nothing reads in the configuration are ignored, each reported
    as a `boot_warnings` entry instead of failing the boot. Settings Welt no
    longer has fail the boot when ignoring them would send the conversation
    somewhere else or in a form the agent does not take.

    Returns:
        Env: The validated configuration.

    Raises:
        ValueError: If a required variable is missing or a value is
            malformed.
    """
    agent_arn = environ.get("AGENT_ARN") or None
    agent_url = environ.get("AGENT_URL") or None
    agent_sigv4_service = environ.get("AGENT_SIGV4_SERVICE") or None
    agent_sigv4_region = environ.get("AGENT_SIGV4_REGION") or None
    _refuse_removed_settings(environ)
    if agent_url is not None:
        if agent_arn is not None:
            raise ValueError("AGENT_URL cannot be combined with AGENT_ARN")
        if not agent_url.startswith(("http://", "https://")):
            raise ValueError(
                f"AGENT_URL must be an HTTP or HTTPS URL, got {agent_url!r}"
            )
        if (agent_sigv4_service is None) != (agent_sigv4_region is None):
            raise ValueError(
                "AGENT_SIGV4_SERVICE and AGENT_SIGV4_REGION must be set together"
            )
    arn_endpoint: str | None = None
    agent_region: str | None = None
    if agent_arn is not None:
        agent_region = parse_arn_region(agent_arn)
        if agent_region is None:
            raise ValueError(
                "AGENT_ARN must be a full AgentCore ARN including a "
                f"region, got {agent_arn!r}"
            )
        if is_harness_arn(agent_arn):
            raise ValueError(
                "AGENT_ARN is a harness ARN, and Welt invokes AgentCore Runtime "
                "agents only"
            )
        agent_arn, arn_endpoint = split_endpoint_arn(agent_arn)
    slack_stream_buffer_size = _get_int(environ, "SLACK_STREAM_BUFFER_SIZE", 256)
    if slack_stream_buffer_size < 1:
        raise ValueError(
            "SLACK_STREAM_BUFFER_SIZE must be at least 1, "
            f"got {slack_stream_buffer_size}"
        )
    # boot_warnings stays in ascending variable-name order.
    boot_warnings: list[str] = []
    if agent_url is None:
        for name, value in (
            ("AGENT_SIGV4_REGION", agent_sigv4_region),
            ("AGENT_SIGV4_SERVICE", agent_sigv4_service),
        ):
            if value is not None:
                boot_warnings.append(
                    f"Ignoring {name}: it signs requests to AGENT_URL, which is unset"
                )
        agent_sigv4_service = agent_sigv4_region = None
    file_input_modalities = parse_file_input_modalities(
        environ.get("FILE_INPUT_MODALITIES", "")
    )
    return Env(
        agent_arn=agent_arn,
        agent_region=agent_region,
        agent_qualifier=arn_endpoint,
        agent_url=agent_url,
        agent_sigv4=(
            (agent_sigv4_service, agent_sigv4_region)
            if agent_sigv4_service is not None and agent_sigv4_region is not None
            else None
        ),
        slack_bot_token=require_env(environ, "SLACK_BOT_TOKEN"),
        log_level=_get_log_level(environ, "LOG_LEVEL"),
        deps_log_level=_get_log_level(environ, "DEPS_LOG_LEVEL"),
        slack_stream_buffer_size=slack_stream_buffer_size,
        file_input_modalities=file_input_modalities,
        sqs_queue_url=_get_queue_url(environ, "SQS_QUEUE_URL"),
        paused_run_bucket=environ.get("PAUSED_RUN_BUCKET") or None,
        file_bucket=environ.get("FILE_BUCKET") or None,
        boot_warnings=tuple(boot_warnings),
    )


def _refuse_removed_settings(environ: Mapping[str, str]) -> None:
    # Settings of earlier releases whose meaning Welt can no longer honor:
    # ignored, each would send the conversation where the operator did not
    # mean it to go, or in a form the agent does not take.
    if environ.get("AGENT_GATEWAY_URL"):
        raise ValueError(
            "AGENT_GATEWAY_URL is no longer supported: set AGENT_URL to the "
            "Gateway URL, AGENT_SIGV4_SERVICE to bedrock-agentcore and "
            "AGENT_SIGV4_REGION to its region"
        )
    if (environ.get("AGENT_PROTOCOL") or "ag-ui") != "ag-ui":
        raise ValueError(
            "AGENT_PROTOCOL is no longer supported: Welt speaks AG-UI only"
        )
    if (environ.get("AGENT_MANAGES_HISTORY") or "false").lower() != "false":
        raise ValueError(
            "AGENT_MANAGES_HISTORY is no longer supported: Welt sends the "
            "whole conversation on every turn"
        )


def _get_queue_url(environ: Mapping[str, str], name: str) -> str | None:
    value = environ.get(name)
    if not value:
        return None
    try:
        queue_region(value)
    except ValueError as error:
        raise ValueError(f"{name}: {error}") from None
    return value


# The Slack credentials Welt reads from the Secrets Manager secret that
# SLACK_SECRET_ARN names, keyed like the environment variables they replace.
SLACK_SECRET_KEYS = ("SLACK_BOT_TOKEN", "SLACK_SIGNING_SECRET", "SLACK_APP_TOKEN")


def apply_slack_secret(
    environ: Mapping[str, str], secret: Mapping[str, str]
) -> tuple[dict[str, str], tuple[str, ...]]:
    """
    Layer the Slack credentials in a secret over the process environment.

    The secret is a JSON object keyed like the environment variables. A key it
    carries replaces the environment's value; a non-empty value it replaces
    becomes a boot warning, the way other conflicting settings do. Keys it
    leaves out keep their environment values.

    Args:
        environ (Mapping[str, str]): The process environment (`os.environ`).
        secret (Mapping[str, str]): The secret's JSON object.

    Returns:
        tuple[dict[str, str], tuple[str, ...]]: The environment with the
            secret's credentials applied, and the boot warnings.
    """
    merged = dict(environ)
    warnings: list[str] = []
    for name in SLACK_SECRET_KEYS:
        if name in secret:
            if environ.get(name):
                warnings.append(f"Ignoring {name}: SLACK_SECRET_ARN supplies it")
            merged[name] = secret[name]
    return merged, tuple(warnings)


def require_env(environ: Mapping[str, str], name: str) -> str:
    """
    Read a required environment variable, rejecting missing or empty values.

    Entry points use this for their transport credentials (`SLACK_APP_TOKEN`
    for Socket Mode, `SLACK_SIGNING_SECRET` for HTTP), which vary by entry
    and so stay out of the shared `Env`.

    Args:
        environ (Mapping[str, str]): The process environment (`os.environ`).
        name (str): The name of the environment variable.

    Returns:
        str: The non-empty value.

    Raises:
        ValueError: If the variable is missing or empty.
    """
    value = environ.get(name)
    if not value:
        raise ValueError(f"{name} must be set")
    return value


def _get_int(environ: Mapping[str, str], name: str, default: int) -> int:
    value = environ.get(name)
    if not value:
        return default
    try:
        return int(value)
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {value!r}") from None


def _get_log_level(environ: Mapping[str, str], name: str) -> str:
    # The names `logging` itself accepts, so a typo fails here rather than
    # in logging.basicConfig after load_env has returned.
    value = environ.get(name) or "INFO"
    if value not in logging.getLevelNamesMapping():
        raise ValueError(f"{name} must be a logging level name, got {value!r}")
    return value
