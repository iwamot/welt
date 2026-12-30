"""Environment configuration for the Welt frontend.

All environment variables are read and validated in one place, at startup:
`load_env` turns the process environment into a fully validated `Env`, so a
missing or inconsistent setting fails at boot instead of on the first
message, and the rest of the app never touches `os.environ`.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass

from cobito import Modality, parse_file_input_modalities, queue_region

from app.agent_logic import is_harness_arn, parse_arn_region, split_endpoint_arn


@dataclass(frozen=True)
class RuntimeAgent:
    """An agent on AgentCore Runtime, from AGENT_ARN."""

    # The Runtime's own ARN. An endpoint ARN is split into this and the
    # `qualifier`, the way InvokeAgentRuntime takes them.
    arn: str
    region: str
    # The endpoint the ARN named, sent as InvokeAgentRuntime's `qualifier`.
    # None sends no qualifier at all, which AgentCore resolves to the DEFAULT
    # endpoint.
    qualifier: str | None = None


@dataclass(frozen=True)
class Signing:
    """What requests are signed for with SigV4."""

    service: str
    region: str


@dataclass(frozen=True)
class UrlAgent:
    """
    An agent served over HTTP anywhere, from AGENT_URL.

    It may be reached through an AgentCore Gateway, or run on AWS Lambda, in a
    container, or on another host.
    """

    # The base URL, which Welt POSTs to at `/invocations`.
    url: str
    # None sends the requests unsigned.
    signing: Signing | None = None


@dataclass(frozen=True)
class LocalAgent:
    """The agent on this machine, with neither AGENT_ARN nor AGENT_URL set."""


AgentAddress = RuntimeAgent | UrlAgent | LocalAgent


@dataclass(frozen=True)
class Env:
    """Validated configuration read from environment variables."""

    agent: AgentAddress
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


def load_env(
    environ: Mapping[str, str], *, log_levels: Collection[str]
) -> Env | ValueError:
    """
    Read and validate Welt's configuration from environment variables.

    With AGENT_ARN, Welt invokes that AgentCore Runtime agent. With AGENT_URL
    instead, Welt POSTs to that agent over HTTP, signed with SigV4 when
    AGENT_SIGV4_SERVICE and AGENT_SIGV4_REGION name what to sign for. With
    neither set, Welt invokes the local agent over HTTP.

    AGENT_ARN carries the endpoint too: an ARN that names one
    (`.../runtime-endpoint/<name>`) is split into the Runtime ARN the invoke
    call takes and the qualifier that selects the endpoint, and an ARN that
    names none resolves to DEFAULT.

    Settings nothing reads in the configuration are ignored, each reported
    as a `boot_warnings` entry instead of failing the boot. Settings Welt no
    longer has fail the boot when ignoring them would send the conversation
    somewhere else or in a form the agent does not take.

    Args:
        environ (Mapping[str, str]): The process environment (`os.environ`).
        log_levels (Collection[str]): The names `logging` takes for a level, so
            a typo fails here rather than in `logging.basicConfig`.

    Returns:
        Env | ValueError: The validated configuration; or why there is none,
            as an error returned rather than raised.
    """
    removed = _removed_setting(environ)
    if removed is not None:
        return removed
    agent = _read_agent(environ)
    if isinstance(agent, ValueError):
        return agent
    slack_bot_token = require_env(environ, "SLACK_BOT_TOKEN")
    if isinstance(slack_bot_token, ValueError):
        return slack_bot_token
    log_level = _read_log_level(environ, "LOG_LEVEL", log_levels)
    if isinstance(log_level, ValueError):
        return log_level
    deps_log_level = _read_log_level(environ, "DEPS_LOG_LEVEL", log_levels)
    if isinstance(deps_log_level, ValueError):
        return deps_log_level
    buffer_size = _read_count(environ, "SLACK_STREAM_BUFFER_SIZE", 256)
    if isinstance(buffer_size, ValueError):
        return buffer_size
    modalities = parse_file_input_modalities(environ.get("FILE_INPUT_MODALITIES", ""))
    if isinstance(modalities, ValueError):
        return modalities
    queue_url = _read_queue_url(environ, "SQS_QUEUE_URL")
    if isinstance(queue_url, ValueError):
        return queue_url
    return Env(
        agent=agent,
        slack_bot_token=slack_bot_token,
        log_level=log_level,
        deps_log_level=deps_log_level,
        slack_stream_buffer_size=buffer_size,
        file_input_modalities=modalities,
        sqs_queue_url=queue_url,
        paused_run_bucket=environ.get("PAUSED_RUN_BUCKET") or None,
        file_bucket=environ.get("FILE_BUCKET") or None,
        boot_warnings=_ignored_settings(environ),
    )


def _removed_setting(environ: Mapping[str, str]) -> ValueError | None:
    """
    Find a setting of an earlier release that Welt can no longer honor.

    Ignored, each would send the conversation where the operator did not mean
    it to go, or in a form the agent does not take.
    """
    if environ.get("AGENT_GATEWAY_URL"):
        return ValueError(
            "AGENT_GATEWAY_URL is no longer supported: set AGENT_URL to the "
            "Gateway URL, AGENT_SIGV4_SERVICE to bedrock-agentcore and "
            "AGENT_SIGV4_REGION to its region"
        )
    if (environ.get("AGENT_PROTOCOL") or "ag-ui") != "ag-ui":
        return ValueError(
            "AGENT_PROTOCOL is no longer supported: Welt speaks AG-UI only"
        )
    if (environ.get("AGENT_MANAGES_HISTORY") or "false").lower() != "false":
        return ValueError(
            "AGENT_MANAGES_HISTORY is no longer supported: Welt sends the "
            "whole conversation on every turn"
        )
    return None


def _read_agent(environ: Mapping[str, str]) -> AgentAddress | ValueError:
    """Read where the agent is."""
    arn = environ.get("AGENT_ARN")
    url = environ.get("AGENT_URL")
    if arn and url:
        return ValueError("AGENT_URL cannot be combined with AGENT_ARN")
    if url:
        return _read_url_agent(
            url,
            service=environ.get("AGENT_SIGV4_SERVICE"),
            region=environ.get("AGENT_SIGV4_REGION"),
        )
    return _read_runtime_agent(arn) if arn else LocalAgent()


def _read_url_agent(
    url: str, *, service: str | None, region: str | None
) -> UrlAgent | ValueError:
    """Read an agent's URL, and what the requests to it are signed for."""
    if not url.startswith(("http://", "https://")):
        return ValueError(f"AGENT_URL must be an HTTP or HTTPS URL, got {url!r}")
    if service and region:
        return UrlAgent(url, Signing(service, region))
    if service or region:
        return ValueError(
            "AGENT_SIGV4_SERVICE and AGENT_SIGV4_REGION must be set together"
        )
    return UrlAgent(url)


def _read_runtime_agent(arn: str) -> RuntimeAgent | ValueError:
    """Read the ARN of an agent on AgentCore Runtime."""
    region = parse_arn_region(arn)
    if region is None:
        return ValueError(
            f"AGENT_ARN must be a full AgentCore ARN including a region, got {arn!r}"
        )
    if is_harness_arn(arn):
        return ValueError(
            "AGENT_ARN is a harness ARN, and Welt invokes AgentCore Runtime agents only"
        )
    runtime_arn, qualifier = split_endpoint_arn(arn)
    return RuntimeAgent(runtime_arn, region, qualifier)


def _ignored_settings(environ: Mapping[str, str]) -> tuple[str, ...]:
    """Word a warning for each setting that nothing reads, by variable name."""
    if environ.get("AGENT_URL"):
        return ()
    return tuple(
        f"Ignoring {name}: it signs requests to AGENT_URL, which is unset"
        for name in ("AGENT_SIGV4_REGION", "AGENT_SIGV4_SERVICE")
        if environ.get(name)
    )


def _read_queue_url(environ: Mapping[str, str], name: str) -> str | ValueError | None:
    """Read a queue's URL, which names the queue's region."""
    value = environ.get(name)
    if not value:
        return None
    region = queue_region(value)
    return ValueError(f"{name}: {region}") if isinstance(region, ValueError) else value


# The Slack credentials Welt reads from the Secrets Manager secret that
# SLACK_SECRET_ARN names, keyed like the environment variables they replace.
SLACK_SECRET_KEYS = ("SLACK_BOT_TOKEN", "SLACK_SIGNING_SECRET", "SLACK_APP_TOKEN")


def find_slack_secret(environ: Mapping[str, str]) -> str | None:
    """
    Find the secret the Slack credentials are in.

    Args:
        environ (Mapping[str, str]): The process environment (`os.environ`).

    Returns:
        str | None: Its ARN, which SLACK_SECRET_ARN holds; None when that is
            missing or empty, and the environment holds the credentials.
    """
    return environ.get("SLACK_SECRET_ARN") or None


def apply_slack_secret(
    environ: Mapping[str, str], secret: Mapping[str, str] | None
) -> tuple[dict[str, str], tuple[str, ...]]:
    """
    Layer the Slack credentials in a secret over the process environment.

    The secret is a JSON object keyed like the environment variables. A key it
    carries replaces the environment's value; a non-empty value it replaces
    becomes a boot warning, the way other conflicting settings do. Keys it
    leaves out keep their environment values.

    Args:
        environ (Mapping[str, str]): The process environment (`os.environ`).
        secret (Mapping[str, str] | None): The secret's JSON object, or None
            when no secret is set.

    Returns:
        tuple[dict[str, str], tuple[str, ...]]: The environment with the
            secret's credentials applied, and the boot warnings.
    """
    merged = dict(environ)
    warnings: list[str] = []
    if secret is None:
        return merged, ()
    for name in SLACK_SECRET_KEYS:
        if name in secret:
            if environ.get(name):
                warnings.append(f"Ignoring {name}: SLACK_SECRET_ARN supplies it")
            merged[name] = secret[name]
    return merged, tuple(warnings)


def credentials_in(environ: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    """
    Pick the Slack credentials out of an environment.

    Args:
        environ (Mapping[str, str]): The environment.

    Returns:
        tuple[tuple[str, str], ...]: Those that are there, as (name, value)
            pairs, always in one order, so that two of these are equal just
            when the credentials are.
    """
    return tuple((name, environ[name]) for name in SLACK_SECRET_KEYS if name in environ)


def with_credentials(
    environ: Mapping[str, str], credentials: Iterable[tuple[str, str]]
) -> dict[str, str]:
    """
    Put Slack credentials over those of an environment.

    Args:
        environ (Mapping[str, str]): The environment.
        credentials (Iterable[tuple[str, str]]): The credentials, as
            `credentials_in` gives them.

    Returns:
        dict[str, str]: The environment with them.
    """
    return {**environ, **dict(credentials)}


def require_env(environ: Mapping[str, str], name: str) -> str | ValueError:
    """
    Read a required environment variable, rejecting missing or empty values.

    Entry points use this for their transport credentials (`SLACK_APP_TOKEN`
    for Socket Mode, `SLACK_SIGNING_SECRET` for HTTP), which vary by entry
    and so stay out of the shared `Env`.

    Args:
        environ (Mapping[str, str]): The process environment (`os.environ`).
        name (str): The name of the environment variable.

    Returns:
        str | ValueError: The non-empty value; or that it is missing or empty,
            as an error returned rather than raised.
    """
    return environ.get(name) or ValueError(f"{name} must be set")


def _read_count(
    environ: Mapping[str, str], name: str, default: int
) -> int | ValueError:
    """Read a number of one or more."""
    value = environ.get(name)
    if not value:
        return default
    try:
        number = int(value)
    except ValueError:
        return ValueError(f"{name} must be an integer, got {value!r}")
    if number < 1:
        return ValueError(f"{name} must be at least 1, got {number}")
    return number


def _read_log_level(
    environ: Mapping[str, str], name: str, log_levels: Collection[str]
) -> str | ValueError:
    """Read the name of a logging level."""
    value = environ.get(name) or "INFO"
    if value not in log_levels:
        return ValueError(f"{name} must be a logging level name, got {value!r}")
    return value
