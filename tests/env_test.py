from __future__ import annotations

import pytest

from app.env import apply_slack_secret, load_env, require_env

_RUNTIME_ARN = (
    "arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/my_agent-abcdefghij"
)

_REQUIRED = {
    "AGENT_ARN": _RUNTIME_ARN,
    "SLACK_BOT_TOKEN": "xoxb-test",
}


def test_required_variables_and_defaults():
    result = load_env(_REQUIRED)

    assert result.agent_arn == _RUNTIME_ARN
    assert result.agent_region == "us-west-2"
    assert result.agent_qualifier is None
    assert result.slack_bot_token == _REQUIRED["SLACK_BOT_TOKEN"]
    assert result.log_level == "INFO"
    assert result.deps_log_level == "INFO"
    assert result.slack_stream_buffer_size == 256
    assert result.file_input_modalities == ()
    assert result.agent_url is None
    assert result.agent_sigv4 is None
    assert result.sqs_queue_url is None
    assert result.paused_run_bucket is None
    assert result.boot_warnings == ()


def test_overrides_are_applied():
    result = load_env(
        {
            **_REQUIRED,
            "LOG_LEVEL": "DEBUG",
            "DEPS_LOG_LEVEL": "WARNING",
            "SLACK_STREAM_BUFFER_SIZE": "1024",
            "FILE_INPUT_MODALITIES": "image,document",
        }
    )

    assert result.log_level == "DEBUG"
    assert result.deps_log_level == "WARNING"
    assert result.slack_stream_buffer_size == 1024
    assert result.file_input_modalities == ("image", "document")


def test_missing_bot_token_is_rejected():
    with pytest.raises(ValueError, match="SLACK_BOT_TOKEN must be set"):
        load_env({"AGENT_ARN": _RUNTIME_ARN})


@pytest.mark.parametrize("environ", [{}, {"AGENT_ARN": ""}])
def test_unset_agent_arn_is_local_mode(environ: dict[str, str]):
    result = load_env({"SLACK_BOT_TOKEN": "xoxb-test", **environ})

    assert result.agent_arn is None
    assert result.agent_region is None
    assert result.boot_warnings == ()


def test_require_env_returns_the_value():
    assert require_env({"SLACK_APP_TOKEN": "xapp-test"}, "SLACK_APP_TOKEN") == (
        "xapp-test"
    )


@pytest.mark.parametrize("environ", [{}, {"SLACK_SIGNING_SECRET": ""}])
def test_require_env_rejects_missing_or_empty_values(environ: dict[str, str]):
    with pytest.raises(ValueError, match="SLACK_SIGNING_SECRET must be set"):
        require_env(environ, "SLACK_SIGNING_SECRET")


def test_local_mode_keeps_file_input():
    result = load_env(
        {"SLACK_BOT_TOKEN": "xoxb-test", "FILE_INPUT_MODALITIES": "image"}
    )

    assert result.file_input_modalities == ("image",)
    assert result.boot_warnings == ()


@pytest.mark.parametrize(
    "arn",
    [
        "arn:aws:bedrock-agentcore:us-west-2:123456789012:harness/MyHarness-XyZ1234567",
        "arn:aws:bedrock-agentcore:us-west-2:123456789012:harness/MyHarness-XyZ1234567/harness-endpoint/prod",
    ],
)
def test_a_harness_arn_stops_at_startup(arn: str):
    with pytest.raises(ValueError, match="AGENT_ARN is a harness ARN"):
        load_env({**_REQUIRED, "AGENT_ARN": arn})


def test_runtime_endpoint_arn_becomes_runtime_arn_and_qualifier():
    arn = f"{_RUNTIME_ARN}/runtime-endpoint/prod"

    result = load_env({**_REQUIRED, "AGENT_ARN": arn})

    assert result.agent_arn == _RUNTIME_ARN
    assert result.agent_qualifier == "prod"
    assert result.agent_region == "us-west-2"
    assert result.boot_warnings == ()


def test_arn_without_region_is_rejected():
    environ = {**_REQUIRED, "AGENT_ARN": "runtime/my_agent-abcdefghij"}

    with pytest.raises(ValueError, match="AGENT_ARN must be a full"):
        load_env(environ)


def test_non_integer_buffer_size_is_rejected():
    with pytest.raises(ValueError, match="SLACK_STREAM_BUFFER_SIZE must be an"):
        load_env({**_REQUIRED, "SLACK_STREAM_BUFFER_SIZE": "many"})


def test_empty_buffer_size_falls_back_to_the_default():
    env = load_env({**_REQUIRED, "SLACK_STREAM_BUFFER_SIZE": ""})
    assert env.slack_stream_buffer_size == 256


@pytest.mark.parametrize("value", ["0", "-1"])
def test_buffer_size_below_one_is_rejected(value: str):
    with pytest.raises(ValueError, match="SLACK_STREAM_BUFFER_SIZE must be at"):
        load_env({**_REQUIRED, "SLACK_STREAM_BUFFER_SIZE": value})


@pytest.mark.parametrize("name", ["LOG_LEVEL", "DEPS_LOG_LEVEL"])
def test_unknown_log_level_is_rejected(name: str):
    with pytest.raises(ValueError, match=f"{name} must be a logging level"):
        load_env({**_REQUIRED, name: "INF0"})


@pytest.mark.parametrize("name", ["LOG_LEVEL", "DEPS_LOG_LEVEL"])
def test_empty_log_level_falls_back_to_the_default(name: str):
    assert getattr(load_env({**_REQUIRED, name: ""}), name.lower()) == "INFO"


def test_slack_secret_supplies_credentials_the_environment_lacks():
    secret = {"SLACK_BOT_TOKEN": "xoxb-secret", "SLACK_SIGNING_SECRET": "sign-secret"}

    environ, warnings = apply_slack_secret({"AGENT_ARN": _RUNTIME_ARN}, secret)

    assert environ == {
        "AGENT_ARN": _RUNTIME_ARN,
        "SLACK_BOT_TOKEN": "xoxb-secret",
        "SLACK_SIGNING_SECRET": "sign-secret",
    }
    assert warnings == ()


def test_slack_secret_wins_over_an_environment_value_with_a_warning():
    secret = {"SLACK_BOT_TOKEN": "xoxb-secret"}

    environ, warnings = apply_slack_secret({"SLACK_BOT_TOKEN": "xoxb-env"}, secret)

    assert environ == {"SLACK_BOT_TOKEN": "xoxb-secret"}
    assert warnings == ("Ignoring SLACK_BOT_TOKEN: SLACK_SECRET_ARN supplies it",)


def test_slack_secret_replaces_an_empty_environment_value_quietly():
    secret = {"SLACK_APP_TOKEN": "xapp-secret"}

    environ, warnings = apply_slack_secret({"SLACK_APP_TOKEN": ""}, secret)

    assert environ == {"SLACK_APP_TOKEN": "xapp-secret"}
    assert warnings == ()


def test_slack_secret_keeps_environment_values_for_keys_it_lacks():
    secret = {"SLACK_BOT_TOKEN": "xoxb-secret"}

    environ, warnings = apply_slack_secret({"SLACK_SIGNING_SECRET": "sign-env"}, secret)

    assert environ == {
        "SLACK_BOT_TOKEN": "xoxb-secret",
        "SLACK_SIGNING_SECRET": "sign-env",
    }
    assert warnings == ()


def test_slack_secret_applies_only_slack_credentials():
    secret = {"SLACK_BOT_TOKEN": "xoxb-secret", "AGENT_ARN": "arn:other"}

    environ, warnings = apply_slack_secret({"AGENT_ARN": _RUNTIME_ARN}, secret)

    assert environ == {"AGENT_ARN": _RUNTIME_ARN, "SLACK_BOT_TOKEN": "xoxb-secret"}
    assert warnings == ()


_AGENT_URL = "https://abcdefghij.example.lambda-web.us-east-1.on.aws"


def test_an_agent_can_be_addressed_by_url_without_signing():
    result = load_env(
        {"SLACK_BOT_TOKEN": "xoxb-test", "AGENT_URL": "http://localhost:9000"}
    )

    assert result.agent_url == "http://localhost:9000"
    assert result.agent_sigv4 is None
    assert result.agent_arn is None
    assert result.agent_region is None
    assert result.boot_warnings == ()


def test_an_agent_url_is_signed_for_the_service_and_region_given():
    result = load_env(
        {
            "SLACK_BOT_TOKEN": "xoxb-test",
            "AGENT_URL": _AGENT_URL,
            "AGENT_SIGV4_SERVICE": "lambda",
            "AGENT_SIGV4_REGION": "us-east-1",
            "FILE_INPUT_MODALITIES": "image",
        }
    )

    assert result.agent_url == _AGENT_URL
    assert result.agent_sigv4 == ("lambda", "us-east-1")
    assert result.file_input_modalities == ("image",)
    assert result.boot_warnings == ()


@pytest.mark.parametrize(
    "extra",
    [
        {"AGENT_URL": ""},
        {"AGENT_URL": "", "AGENT_SIGV4_SERVICE": "", "AGENT_SIGV4_REGION": ""},
    ],
)
def test_empty_agent_url_settings_are_unset(extra):
    result = load_env({**_REQUIRED, **extra})

    assert result.agent_url is None
    assert result.agent_sigv4 is None
    assert result.boot_warnings == ()


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"AGENT_ARN": _RUNTIME_ARN}, "AGENT_URL cannot be combined"),
        ({"AGENT_URL": "example.com/agent"}, "AGENT_URL must be an HTTP or HTTPS URL"),
        ({"AGENT_SIGV4_SERVICE": "lambda"}, "must be set together"),
        ({"AGENT_SIGV4_REGION": "us-east-1"}, "must be set together"),
    ],
)
def test_an_agent_url_rejects_what_it_cannot_honor(extra, message):
    environ = {"SLACK_BOT_TOKEN": "xoxb-test", "AGENT_URL": _AGENT_URL, **extra}

    with pytest.raises(ValueError, match=message):
        load_env(environ)


def test_signing_settings_without_an_agent_url_are_ignored_with_warnings():
    result = load_env(
        {
            **_REQUIRED,
            "AGENT_SIGV4_SERVICE": "lambda",
            "AGENT_SIGV4_REGION": "us-east-1",
        }
    )

    assert result.agent_sigv4 is None
    assert result.boot_warnings == (
        "Ignoring AGENT_SIGV4_REGION: it signs requests to AGENT_URL, which is unset",
        "Ignoring AGENT_SIGV4_SERVICE: it signs requests to AGENT_URL, which is unset",
    )


_QUEUE_URL = "https://sqs.ap-northeast-1.amazonaws.com/123456789012/welt.fifo"


def test_a_queue_url_is_kept():
    assert load_env({**_REQUIRED, "SQS_QUEUE_URL": _QUEUE_URL}).sqs_queue_url == (
        _QUEUE_URL
    )
    assert load_env(_REQUIRED).sqs_queue_url is None
    assert load_env({**_REQUIRED, "SQS_QUEUE_URL": ""}).sqs_queue_url is None


@pytest.mark.parametrize(
    "value",
    [
        "<queue-url>",
        "welt.fifo",
        "arn:aws:sqs:ap-northeast-1:123456789012:welt.fifo",
    ],
)
def test_what_is_not_a_queue_url_stops_at_startup(value: str):
    with pytest.raises(ValueError, match="SQS_QUEUE_URL"):
        load_env({**_REQUIRED, "SQS_QUEUE_URL": value})


def test_the_bucket_for_paused_runs_is_optional():
    assert load_env(_REQUIRED).paused_run_bucket is None
    assert load_env({**_REQUIRED, "PAUSED_RUN_BUCKET": ""}).paused_run_bucket is None
    env = load_env({**_REQUIRED, "PAUSED_RUN_BUCKET": "runs"})
    assert env.paused_run_bucket == "runs"


def test_the_bucket_for_files_is_optional():
    assert load_env(_REQUIRED).file_bucket is None
    assert load_env({**_REQUIRED, "FILE_BUCKET": ""}).file_bucket is None
    assert load_env({**_REQUIRED, "FILE_BUCKET": "files"}).file_bucket == "files"


_GATEWAY_URL = "https://my-gateway-abcdefghij.gateway.bedrock-agentcore.us-west-2.amazonaws.com/agent"


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"AGENT_GATEWAY_URL": _GATEWAY_URL}, "AGENT_GATEWAY_URL is no longer"),
        ({"AGENT_PROTOCOL": "welt-io"}, "AGENT_PROTOCOL is no longer"),
        ({"AGENT_PROTOCOL": "AG-UI"}, "AGENT_PROTOCOL is no longer"),
        ({"AGENT_MANAGES_HISTORY": "true"}, "AGENT_MANAGES_HISTORY is no longer"),
        ({"AGENT_MANAGES_HISTORY": "yes"}, "AGENT_MANAGES_HISTORY is no longer"),
    ],
)
def test_a_removed_setting_that_changes_behavior_stops_at_startup(extra, message):
    with pytest.raises(ValueError, match=message):
        load_env({**_REQUIRED, **extra})


@pytest.mark.parametrize(
    "extra",
    [
        {"AGENT_GATEWAY_URL": ""},
        {"AGENT_PROTOCOL": ""},
        {"AGENT_PROTOCOL": "ag-ui"},
        {"AGENT_MANAGES_HISTORY": ""},
        {"AGENT_MANAGES_HISTORY": "false"},
        {"AGENT_MANAGES_HISTORY": "False"},
    ],
)
def test_a_removed_setting_that_matches_today_boots_quietly(extra):
    assert load_env({**_REQUIRED, **extra}) == load_env(_REQUIRED)
