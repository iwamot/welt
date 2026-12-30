from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

import pytest

from app.env_logic import (
    AgentAddress,
    Env,
    LocalAgent,
    RuntimeAgent,
    Signing,
    UrlAgent,
    _ignored_settings,
    _read_agent,
    _read_count,
    _read_log_level,
    _read_queue_url,
    _read_runtime_agent,
    _read_url_agent,
    _removed_setting,
    apply_slack_secret,
    credentials_in,
    find_slack_secret,
    load_env,
    require_env,
    with_credentials,
)

ARN = "arn:aws:bedrock-agentcore:us-west-2:123456789012:"
RUNTIME_ARN = f"{ARN}runtime/my_agent-abcdefghij"
HARNESS_ARN = f"{ARN}harness/MyHarness-XyZ1234567"
AGENT_URL = "https://abcdefghij.example.lambda-web.us-east-1.on.aws"
QUEUE_URL = "https://sqs.ap-northeast-1.amazonaws.com/123456789012/welt.fifo"
CREDENTIALS_ARN = "arn:aws:secretsmanager:us-east-1:123456789012:secret:s"
XOXB = "xoxb-test"
LOG_LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")

# What Welt starts with when nothing but the token is set.
DEFAULTS = Env(
    agent=LocalAgent(),
    slack_bot_token=XOXB,
    log_level="INFO",
    deps_log_level="INFO",
    slack_stream_buffer_size=256,
    file_input_modalities=(),
    sqs_queue_url=None,
    paused_run_bucket=None,
    file_bucket=None,
    boot_warnings=(),
)


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({"SLACK_BOT_TOKEN": XOXB}, DEFAULTS),
        (
            {
                "SLACK_BOT_TOKEN": XOXB,
                "AGENT_ARN": f"{RUNTIME_ARN}/runtime-endpoint/prod",
            },
            replace(DEFAULTS, agent=RuntimeAgent(RUNTIME_ARN, "us-west-2", "prod")),
        ),
        (
            {
                "SLACK_BOT_TOKEN": XOXB,
                "AGENT_URL": AGENT_URL,
                "AGENT_SIGV4_SERVICE": "lambda",
                "AGENT_SIGV4_REGION": "us-east-1",
            },
            replace(
                DEFAULTS, agent=UrlAgent(AGENT_URL, Signing("lambda", "us-east-1"))
            ),
        ),
        (
            {"SLACK_BOT_TOKEN": XOXB, "LOG_LEVEL": "DEBUG"},
            replace(DEFAULTS, log_level="DEBUG"),
        ),
        (
            {"SLACK_BOT_TOKEN": XOXB, "DEPS_LOG_LEVEL": "ERROR"},
            replace(DEFAULTS, deps_log_level="ERROR"),
        ),
        (
            {"SLACK_BOT_TOKEN": XOXB, "SLACK_STREAM_BUFFER_SIZE": "1024"},
            replace(DEFAULTS, slack_stream_buffer_size=1024),
        ),
        (
            {"SLACK_BOT_TOKEN": XOXB, "FILE_INPUT_MODALITIES": "image,document"},
            replace(DEFAULTS, file_input_modalities=("image", "document")),
        ),
        (
            {"SLACK_BOT_TOKEN": XOXB, "SQS_QUEUE_URL": QUEUE_URL},
            replace(DEFAULTS, sqs_queue_url=QUEUE_URL),
        ),
        (
            {"SLACK_BOT_TOKEN": XOXB, "PAUSED_RUN_BUCKET": "runs"},
            replace(DEFAULTS, paused_run_bucket="runs"),
        ),
        (
            {"SLACK_BOT_TOKEN": XOXB, "FILE_BUCKET": "files"},
            replace(DEFAULTS, file_bucket="files"),
        ),
        # Nothing reads this one, which is no reason not to start.
        (
            {"SLACK_BOT_TOKEN": XOXB, "AGENT_SIGV4_REGION": "us-east-1"},
            replace(
                DEFAULTS,
                boot_warnings=(
                    (
                        "Ignoring AGENT_SIGV4_REGION: it signs requests to AGENT_URL, "
                        "which is unset"
                    ),
                ),
            ),
        ),
        # An empty setting is one that is not set.
        (
            {
                "SLACK_BOT_TOKEN": XOXB,
                "AGENT_ARN": "",
                "AGENT_URL": "",
                "LOG_LEVEL": "",
                "DEPS_LOG_LEVEL": "",
                "SLACK_STREAM_BUFFER_SIZE": "",
                "FILE_INPUT_MODALITIES": "",
                "SQS_QUEUE_URL": "",
                "PAUSED_RUN_BUCKET": "",
                "FILE_BUCKET": "",
                "AGENT_PROTOCOL": "",
            },
            DEFAULTS,
        ),
        # Each is read whatever the others say.
        (
            {
                "SLACK_BOT_TOKEN": XOXB,
                "AGENT_URL": AGENT_URL,
                "LOG_LEVEL": "WARNING",
                "DEPS_LOG_LEVEL": "CRITICAL",
                "SLACK_STREAM_BUFFER_SIZE": "1",
                "FILE_INPUT_MODALITIES": "video",
                "SQS_QUEUE_URL": QUEUE_URL,
                "PAUSED_RUN_BUCKET": "runs",
                "FILE_BUCKET": "files",
            },
            Env(
                agent=UrlAgent(AGENT_URL),
                slack_bot_token=XOXB,
                log_level="WARNING",
                deps_log_level="CRITICAL",
                slack_stream_buffer_size=1,
                file_input_modalities=("video",),
                sqs_queue_url=QUEUE_URL,
                paused_run_bucket="runs",
                file_bucket="files",
                boot_warnings=(),
            ),
        ),
    ],
)
def test_load_env(environ: dict[str, str], expected: Env):
    assert load_env(environ, log_levels=LOG_LEVELS) == expected


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({}, "SLACK_BOT_TOKEN must be set"),
        ({"SLACK_BOT_TOKEN": ""}, "SLACK_BOT_TOKEN must be set"),
        (
            {"SLACK_BOT_TOKEN": XOXB, "AGENT_PROTOCOL": "welt-io"},
            "AGENT_PROTOCOL is no longer supported: Welt speaks AG-UI only",
        ),
        (
            {"SLACK_BOT_TOKEN": XOXB, "AGENT_ARN": "arn"},
            "AGENT_ARN must be a full AgentCore ARN including a region, got 'arn'",
        ),
        (
            {"SLACK_BOT_TOKEN": XOXB, "LOG_LEVEL": "INF0"},
            "LOG_LEVEL must be a logging level name, got 'INF0'",
        ),
        (
            {"SLACK_BOT_TOKEN": XOXB, "DEPS_LOG_LEVEL": "info"},
            "DEPS_LOG_LEVEL must be a logging level name, got 'info'",
        ),
        (
            {"SLACK_BOT_TOKEN": XOXB, "SLACK_STREAM_BUFFER_SIZE": "0"},
            "SLACK_STREAM_BUFFER_SIZE must be at least 1, got 0",
        ),
        (
            {"SLACK_BOT_TOKEN": XOXB, "FILE_INPUT_MODALITIES": "audio"},
            (
                "FILE_INPUT_MODALITIES contains an unsupported modality 'audio' "
                "(supported: image, document, video)"
            ),
        ),
        (
            {"SLACK_BOT_TOKEN": XOXB, "SQS_QUEUE_URL": "welt.fifo"},
            (
                "SQS_QUEUE_URL: not an SQS queue URL "
                "(https://sqs.<region>.amazonaws.com/...): 'welt.fifo'"
            ),
        ),
    ],
)
def test_load_env_refuses(environ: dict[str, str], message: str):
    refused = load_env(environ, log_levels=LOG_LEVELS)

    assert isinstance(refused, ValueError)
    assert str(refused) == message


@pytest.mark.parametrize(
    "environ",
    [
        {},
        {"AGENT_URL": AGENT_URL},
        # What Welt does anyway.
        {"AGENT_GATEWAY_URL": ""},
        {"AGENT_PROTOCOL": ""},
        {"AGENT_PROTOCOL": "ag-ui"},
        {"AGENT_MANAGES_HISTORY": ""},
        {"AGENT_MANAGES_HISTORY": "false"},
        {"AGENT_MANAGES_HISTORY": "False"},
    ],
)
def test_removed_setting_that_changes_nothing(environ: dict[str, str]):
    assert _removed_setting(environ) is None


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        (
            {"AGENT_GATEWAY_URL": "https://gateway"},
            (
                "AGENT_GATEWAY_URL is no longer supported: set AGENT_URL to the "
                "Gateway URL, AGENT_SIGV4_SERVICE to bedrock-agentcore and "
                "AGENT_SIGV4_REGION to its region"
            ),
        ),
        (
            {"AGENT_PROTOCOL": "welt-io"},
            "AGENT_PROTOCOL is no longer supported: Welt speaks AG-UI only",
        ),
        (
            {"AGENT_PROTOCOL": "AG-UI"},
            "AGENT_PROTOCOL is no longer supported: Welt speaks AG-UI only",
        ),
        (
            {"AGENT_MANAGES_HISTORY": "true"},
            (
                "AGENT_MANAGES_HISTORY is no longer supported: Welt sends the "
                "whole conversation on every turn"
            ),
        ),
        (
            {"AGENT_MANAGES_HISTORY": "yes"},
            (
                "AGENT_MANAGES_HISTORY is no longer supported: Welt sends the "
                "whole conversation on every turn"
            ),
        ),
    ],
)
def test_removed_setting(environ: dict[str, str], message: str):
    refused = _removed_setting(environ)

    assert isinstance(refused, ValueError)
    assert str(refused) == message


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, LocalAgent()),
        ({"AGENT_ARN": "", "AGENT_URL": ""}, LocalAgent()),
        ({"AGENT_ARN": RUNTIME_ARN}, RuntimeAgent(RUNTIME_ARN, "us-west-2")),
        (
            {"AGENT_ARN": RUNTIME_ARN, "AGENT_URL": ""},
            RuntimeAgent(RUNTIME_ARN, "us-west-2"),
        ),
        ({"AGENT_URL": AGENT_URL}, UrlAgent(AGENT_URL)),
        ({"AGENT_ARN": "", "AGENT_URL": AGENT_URL}, UrlAgent(AGENT_URL)),
        (
            {
                "AGENT_URL": AGENT_URL,
                "AGENT_SIGV4_SERVICE": "lambda",
                "AGENT_SIGV4_REGION": "us-east-1",
            },
            UrlAgent(AGENT_URL, Signing("lambda", "us-east-1")),
        ),
    ],
)
def test_read_agent(environ: dict[str, str], expected: AgentAddress):
    assert _read_agent(environ) == expected


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        (
            {"AGENT_ARN": RUNTIME_ARN, "AGENT_URL": AGENT_URL},
            "AGENT_URL cannot be combined with AGENT_ARN",
        ),
        (
            {"AGENT_ARN": HARNESS_ARN},
            (
                "AGENT_ARN is a harness ARN, and Welt invokes AgentCore Runtime "
                "agents only"
            ),
        ),
        (
            {"AGENT_URL": AGENT_URL, "AGENT_SIGV4_SERVICE": "lambda"},
            "AGENT_SIGV4_SERVICE and AGENT_SIGV4_REGION must be set together",
        ),
    ],
)
def test_read_agent_refuses(environ: dict[str, str], message: str):
    refused = _read_agent(environ)

    assert isinstance(refused, ValueError)
    assert str(refused) == message


@pytest.mark.parametrize(
    ("url", "service", "region", "expected"),
    [
        (
            AGENT_URL,
            "lambda",
            "us-east-1",
            UrlAgent(AGENT_URL, Signing("lambda", "us-east-1")),
        ),
        (AGENT_URL, None, None, UrlAgent(AGENT_URL)),
        (AGENT_URL, "", "", UrlAgent(AGENT_URL)),
        ("http://localhost:9000", None, None, UrlAgent("http://localhost:9000")),
    ],
)
def test_read_url_agent(
    url: str, service: str | None, region: str | None, expected: UrlAgent
):
    assert _read_url_agent(url, service=service, region=region) == expected


@pytest.mark.parametrize(
    ("url", "service", "region", "message"),
    [
        (
            AGENT_URL,
            "lambda",
            None,
            "AGENT_SIGV4_SERVICE and AGENT_SIGV4_REGION must be set together",
        ),
        (
            AGENT_URL,
            "",
            "us-east-1",
            "AGENT_SIGV4_SERVICE and AGENT_SIGV4_REGION must be set together",
        ),
        (
            "example.com/agent",
            None,
            None,
            "AGENT_URL must be an HTTP or HTTPS URL, got 'example.com/agent'",
        ),
        (
            "localhost:9000",
            None,
            None,
            "AGENT_URL must be an HTTP or HTTPS URL, got 'localhost:9000'",
        ),
        (
            "ftp://example.com",
            "lambda",
            "us-east-1",
            "AGENT_URL must be an HTTP or HTTPS URL, got 'ftp://example.com'",
        ),
        (
            "https:/x",
            None,
            None,
            "AGENT_URL must be an HTTP or HTTPS URL, got 'https:/x'",
        ),
        ("", None, None, "AGENT_URL must be an HTTP or HTTPS URL, got ''"),
    ],
)
def test_read_url_agent_refuses(
    url: str, service: str | None, region: str | None, message: str
):
    refused = _read_url_agent(url, service=service, region=region)

    assert isinstance(refused, ValueError)
    assert str(refused) == message


@pytest.mark.parametrize(
    ("arn", "expected"),
    [
        (RUNTIME_ARN, RuntimeAgent(RUNTIME_ARN, "us-west-2", None)),
        (
            f"{RUNTIME_ARN}/runtime-endpoint/DEFAULT",
            RuntimeAgent(RUNTIME_ARN, "us-west-2", "DEFAULT"),
        ),
        (
            "arn:aws:bedrock-agentcore:ap-northeast-1:123456789012:runtime/a",
            RuntimeAgent(
                "arn:aws:bedrock-agentcore:ap-northeast-1:123456789012:runtime/a",
                "ap-northeast-1",
                None,
            ),
        ),
    ],
)
def test_read_runtime_agent(arn: str, expected: RuntimeAgent):
    assert _read_runtime_agent(arn) == expected


@pytest.mark.parametrize(
    ("arn", "message"),
    [
        (
            HARNESS_ARN,
            (
                "AGENT_ARN is a harness ARN, and Welt invokes AgentCore Runtime "
                "agents only"
            ),
        ),
        (
            f"{HARNESS_ARN}/harness-endpoint/DEFAULT",
            (
                "AGENT_ARN is a harness ARN, and Welt invokes AgentCore Runtime "
                "agents only"
            ),
        ),
        ("", "AGENT_ARN must be a full AgentCore ARN including a region, got ''"),
        (
            "runtime/my_agent-abcdefghij",
            (
                "AGENT_ARN must be a full AgentCore ARN including a region, got "
                "'runtime/my_agent-abcdefghij'"
            ),
        ),
        (
            "arn:aws:bedrock-agentcore::1:runtime/a",
            (
                "AGENT_ARN must be a full AgentCore ARN including a region, got "
                "'arn:aws:bedrock-agentcore::1:runtime/a'"
            ),
        ),
    ],
)
def test_read_runtime_agent_refuses(arn: str, message: str):
    refused = _read_runtime_agent(arn)

    assert isinstance(refused, ValueError)
    assert str(refused) == message


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, ()),
        ({"AGENT_SIGV4_REGION": "", "AGENT_SIGV4_SERVICE": ""}, ()),
        (
            {"AGENT_SIGV4_SERVICE": "lambda", "AGENT_SIGV4_REGION": "us-east-1"},
            (
                (
                    "Ignoring AGENT_SIGV4_REGION: it signs requests to AGENT_URL, "
                    "which is unset"
                ),
                (
                    "Ignoring AGENT_SIGV4_SERVICE: it signs requests to AGENT_URL, "
                    "which is unset"
                ),
            ),
        ),
        (
            {"AGENT_SIGV4_SERVICE": "lambda", "AGENT_URL": ""},
            (
                (
                    "Ignoring AGENT_SIGV4_SERVICE: it signs requests to AGENT_URL, "
                    "which is unset"
                ),
            ),
        ),
        # They are read.
        (
            {
                "AGENT_SIGV4_SERVICE": "lambda",
                "AGENT_SIGV4_REGION": "us-east-1",
                "AGENT_URL": AGENT_URL,
            },
            (),
        ),
    ],
)
def test_ignored_settings(environ: dict[str, str], expected: tuple[str, ...]):
    assert _ignored_settings(environ) == expected


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({"SQS_QUEUE_URL": QUEUE_URL}, QUEUE_URL),
        ({"SQS_QUEUE_URL": ""}, None),
        ({"OTHER": "not a url"}, None),
        ({}, None),
    ],
)
def test_read_queue_url(environ: dict[str, str], expected: str | None):
    assert _read_queue_url(environ, "SQS_QUEUE_URL") == expected


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        (
            {"MY_QUEUE": "<queue-url>"},
            (
                "MY_QUEUE: not an SQS queue URL "
                "(https://sqs.<region>.amazonaws.com/...): '<queue-url>'"
            ),
        ),
        (
            {"MY_QUEUE": "welt.fifo"},
            (
                "MY_QUEUE: not an SQS queue URL "
                "(https://sqs.<region>.amazonaws.com/...): 'welt.fifo'"
            ),
        ),
        (
            {"MY_QUEUE": "arn:aws:sqs:ap-northeast-1:123456789012:q.fifo"},
            (
                "MY_QUEUE: not an SQS queue URL "
                "(https://sqs.<region>.amazonaws.com/...): 'arn:aws:sqs:ap-northeast-1:123456789012:q.fifo'"
            ),
        ),
    ],
)
def test_read_queue_url_refuses(environ: dict[str, str], message: str):
    refused = _read_queue_url(environ, "MY_QUEUE")

    assert isinstance(refused, ValueError)
    assert str(refused) == message


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({"SLACK_SECRET_ARN": CREDENTIALS_ARN}, CREDENTIALS_ARN),
        (
            {"SLACK_SECRET_ARN": CREDENTIALS_ARN, "SLACK_BOT_TOKEN": XOXB},
            CREDENTIALS_ARN,
        ),
        ({"SLACK_SECRET_ARN": "", "SLACK_BOT_TOKEN": XOXB}, None),
        ({}, None),
    ],
)
def test_find_slack_secret(environ: dict[str, str], expected: str | None):
    assert find_slack_secret(environ) == expected


@pytest.mark.parametrize(
    ("environ", "secret", "expected"),
    [
        (
            {"AGENT_ARN": RUNTIME_ARN},
            {"SLACK_BOT_TOKEN": "new", "SLACK_SIGNING_SECRET": "s"},
            (
                {
                    "AGENT_ARN": RUNTIME_ARN,
                    "SLACK_BOT_TOKEN": "new",
                    "SLACK_SIGNING_SECRET": "s",
                },
                (),
            ),
        ),
        # Only a value that was there and is not used is worth a warning.
        (
            {"SLACK_BOT_TOKEN": "old", "SLACK_APP_TOKEN": "app"},
            {"SLACK_BOT_TOKEN": "new"},
            (
                {"SLACK_BOT_TOKEN": "new", "SLACK_APP_TOKEN": "app"},
                ("Ignoring SLACK_BOT_TOKEN: SLACK_SECRET_ARN supplies it",),
            ),
        ),
        (
            {"SLACK_BOT_TOKEN": ""},
            {"SLACK_BOT_TOKEN": "new"},
            ({"SLACK_BOT_TOKEN": "new"}, ()),
        ),
        (
            {
                "SLACK_APP_TOKEN": "a",
                "SLACK_BOT_TOKEN": "b",
                "SLACK_SIGNING_SECRET": "c",
            },
            {
                "SLACK_APP_TOKEN": "1",
                "SLACK_BOT_TOKEN": "2",
                "SLACK_SIGNING_SECRET": "3",
            },
            (
                {
                    "SLACK_APP_TOKEN": "1",
                    "SLACK_BOT_TOKEN": "2",
                    "SLACK_SIGNING_SECRET": "3",
                },
                (
                    "Ignoring SLACK_BOT_TOKEN: SLACK_SECRET_ARN supplies it",
                    "Ignoring SLACK_SIGNING_SECRET: SLACK_SECRET_ARN supplies it",
                    "Ignoring SLACK_APP_TOKEN: SLACK_SECRET_ARN supplies it",
                ),
            ),
        ),
        # An empty value in the secret replaces one as well.
        (
            {"SLACK_BOT_TOKEN": "old"},
            {"SLACK_BOT_TOKEN": ""},
            (
                {"SLACK_BOT_TOKEN": ""},
                ("Ignoring SLACK_BOT_TOKEN: SLACK_SECRET_ARN supplies it",),
            ),
        ),
        # The secret sets nothing but the credentials.
        (
            {"AGENT_ARN": RUNTIME_ARN},
            {"AGENT_ARN": "arn:other", "LOG_LEVEL": "DEBUG"},
            ({"AGENT_ARN": RUNTIME_ARN}, ()),
        ),
        ({"SLACK_BOT_TOKEN": "old"}, {}, ({"SLACK_BOT_TOKEN": "old"}, ())),
        # No secret is set.
        ({"SLACK_BOT_TOKEN": "old"}, None, ({"SLACK_BOT_TOKEN": "old"}, ())),
        ({}, None, ({}, ())),
    ],
)
def test_apply_slack_secret(
    environ: dict[str, str],
    secret: dict[str, str] | None,
    expected: tuple[dict[str, str], tuple[str, ...]],
):
    assert apply_slack_secret(environ, secret) == expected


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        # In one order, whatever the environment's.
        (
            {
                "SLACK_APP_TOKEN": "a",
                "AGENT_ARN": RUNTIME_ARN,
                "SLACK_SIGNING_SECRET": "s",
                "SLACK_BOT_TOKEN": "b",
            },
            (
                ("SLACK_BOT_TOKEN", "b"),
                ("SLACK_SIGNING_SECRET", "s"),
                ("SLACK_APP_TOKEN", "a"),
            ),
        ),
        # An empty one is there, and is not one that is missing.
        ({"SLACK_BOT_TOKEN": ""}, (("SLACK_BOT_TOKEN", ""),)),
        ({"AGENT_ARN": RUNTIME_ARN}, ()),
        ({}, ()),
    ],
)
def test_credentials_in(environ: dict[str, str], expected: tuple[tuple[str, str], ...]):
    assert credentials_in(environ) == expected


@pytest.mark.parametrize(
    ("environ", "credentials", "expected"),
    [
        (
            {"AGENT_ARN": RUNTIME_ARN, "SLACK_BOT_TOKEN": "old"},
            (("SLACK_BOT_TOKEN", "new"), ("SLACK_APP_TOKEN", "a")),
            {
                "AGENT_ARN": RUNTIME_ARN,
                "SLACK_BOT_TOKEN": "new",
                "SLACK_APP_TOKEN": "a",
            },
        ),
        ({"SLACK_BOT_TOKEN": "old"}, (), {"SLACK_BOT_TOKEN": "old"}),
        ({}, (("SLACK_BOT_TOKEN", ""),), {"SLACK_BOT_TOKEN": ""}),
    ],
)
def test_with_credentials(
    environ: dict[str, str],
    credentials: tuple[tuple[str, str], ...],
    expected: dict[str, str],
):
    assert with_credentials(environ, credentials) == expected


@pytest.mark.parametrize(
    ("environ", "name", "expected"),
    [
        ({"SLACK_APP_TOKEN": "x", "OTHER": "y"}, "SLACK_APP_TOKEN", "x"),
        ({"SLACK_SIGNING_SECRET": " "}, "SLACK_SIGNING_SECRET", " "),
    ],
)
def test_require_env(environ: dict[str, str], name: str, expected: str):
    assert require_env(environ, name) == expected


@pytest.mark.parametrize(
    ("environ", "name", "message"),
    [
        ({"OTHER": "y"}, "SLACK_APP_TOKEN", "SLACK_APP_TOKEN must be set"),
        (
            {"SLACK_SIGNING_SECRET": ""},
            "SLACK_SIGNING_SECRET",
            "SLACK_SIGNING_SECRET must be set",
        ),
    ],
)
def test_require_env_refuses(environ: dict[str, str], name: str, message: str):
    refused = require_env(environ, name)

    assert isinstance(refused, ValueError)
    assert str(refused) == message


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({"SIZE": "1"}, 1),
        ({"SIZE": "1024"}, 1024),
        ({"SIZE": "100000000000000000000"}, 10**20),
        # The default stands in for none.
        ({"SIZE": ""}, 256),
        ({"OTHER": "7"}, 256),
        ({}, 256),
    ],
)
def test_read_count(environ: Mapping[str, str], expected: int):
    assert _read_count(environ, "SIZE", 256) == expected


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"SIZE": "0"}, "SIZE must be at least 1, got 0"),
        ({"SIZE": "-1"}, "SIZE must be at least 1, got -1"),
        ({"SIZE": "many"}, "SIZE must be an integer, got 'many'"),
        ({"SIZE": "1.5"}, "SIZE must be an integer, got '1.5'"),
        ({"SIZE": "0x10"}, "SIZE must be an integer, got '0x10'"),
        ({"SIZE": "1e3"}, "SIZE must be an integer, got '1e3'"),
        ({"SIZE": " "}, "SIZE must be an integer, got ' '"),
        # More digits than Python reads.
        ({"SIZE": "9" * 5000}, "SIZE must be an integer, got '" + "9" * 5000 + "'"),
    ],
)
def test_read_count_refuses(environ: dict[str, str], message: str):
    refused = _read_count(environ, "SIZE", 256)

    assert isinstance(refused, ValueError)
    assert str(refused) == message


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({"LOG_LEVEL": "DEBUG"}, "DEBUG"),
        ({"LOG_LEVEL": "CRITICAL"}, "CRITICAL"),
        ({"LOG_LEVEL": ""}, "INFO"),
        ({"OTHER": "DEBUG"}, "INFO"),
        ({}, "INFO"),
    ],
)
def test_read_log_level(environ: dict[str, str], expected: str):
    assert _read_log_level(environ, "LOG_LEVEL", LOG_LEVELS) == expected


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"LOG_LEVEL": "INF0"}, "LOG_LEVEL must be a logging level name, got 'INF0'"),
        ({"LOG_LEVEL": "debug"}, "LOG_LEVEL must be a logging level name, got 'debug'"),
        ({"LOG_LEVEL": "10"}, "LOG_LEVEL must be a logging level name, got '10'"),
        ({"LOG_LEVEL": " INFO"}, "LOG_LEVEL must be a logging level name, got ' INFO'"),
    ],
)
def test_read_log_level_refuses(environ: dict[str, str], message: str):
    refused = _read_log_level(environ, "LOG_LEVEL", LOG_LEVELS)

    assert isinstance(refused, ValueError)
    assert str(refused) == message
