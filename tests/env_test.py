from __future__ import annotations

import pytest

from app.env import apply_slack_secret, load_env, require_env

_RUNTIME_ARN = (
    "arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/my_agent-abcdefghij"
)
_HARNESS_ARN = (
    "arn:aws:bedrock-agentcore:us-west-2:123456789012:harness/MyHarness-XyZ1234567"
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
    assert result.agent_manages_history is False
    assert result.boot_warnings == ()


def test_overrides_are_applied():
    result = load_env(
        {
            **_REQUIRED,
            "LOG_LEVEL": "DEBUG",
            "DEPS_LOG_LEVEL": "WARNING",
            "SLACK_STREAM_BUFFER_SIZE": "1024",
            "FILE_INPUT_MODALITIES": "image,document",
            "AGENT_MANAGES_HISTORY": "true",
        }
    )

    assert result.log_level == "DEBUG"
    assert result.deps_log_level == "WARNING"
    assert result.slack_stream_buffer_size == 1024
    assert result.file_input_modalities == ("image", "document")
    assert result.agent_manages_history is True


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


def test_local_mode_keeps_runtime_only_settings():
    result = load_env(
        {
            "SLACK_BOT_TOKEN": "xoxb-test",
            "FILE_INPUT_MODALITIES": "image",
            "AGENT_MANAGES_HISTORY": "true",
        }
    )

    assert result.file_input_modalities == ("image",)
    assert result.agent_manages_history is True
    assert result.boot_warnings == ()


def test_harness_endpoint_arn_becomes_harness_arn_and_qualifier():
    environ = {**_REQUIRED, "AGENT_ARN": f"{_HARNESS_ARN}/harness-endpoint/prod"}

    result = load_env(environ)

    assert result.agent_arn == _HARNESS_ARN
    assert result.agent_qualifier == "prod"
    assert result.agent_region == "us-west-2"
    assert result.agent_manages_history is True
    assert result.boot_warnings == ()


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


def test_harness_arn_ignores_file_input_with_a_warning():
    environ = {
        **_REQUIRED,
        "AGENT_ARN": _HARNESS_ARN,
        "FILE_INPUT_MODALITIES": "image",
    }

    result = load_env(environ)

    assert result.file_input_modalities == ()
    assert result.boot_warnings == (
        (
            "Ignoring FILE_INPUT_MODALITIES: AGENT_ARN is a harness ARN, "
            "and InvokeHarness accepts text content only"
        ),
    )


def test_harness_arn_without_runtime_only_settings_boots_quietly():
    result = load_env({**_REQUIRED, "AGENT_ARN": _HARNESS_ARN})

    assert result.agent_arn == _HARNESS_ARN
    assert result.file_input_modalities == ()
    assert result.boot_warnings == ()


def test_harness_arn_defaults_to_agent_managed_history():
    result = load_env({**_REQUIRED, "AGENT_ARN": _HARNESS_ARN})

    assert result.agent_manages_history is True


@pytest.mark.parametrize("value", ["false", "False"])
def test_explicit_false_agent_manages_history_is_applied(value: str):
    result = load_env({**_REQUIRED, "AGENT_MANAGES_HISTORY": value})

    assert result.agent_manages_history is False


def test_empty_agent_manages_history_falls_back_to_the_default():
    result = load_env({**_REQUIRED, "AGENT_MANAGES_HISTORY": ""})

    assert result.agent_manages_history is False


def test_harness_arn_ignores_disabled_history_management_with_a_warning():
    environ = {
        **_REQUIRED,
        "AGENT_ARN": _HARNESS_ARN,
        "AGENT_MANAGES_HISTORY": "false",
    }

    result = load_env(environ)

    assert result.agent_manages_history is True
    assert result.boot_warnings == (
        (
            "Ignoring AGENT_MANAGES_HISTORY: AGENT_ARN is a harness "
            "ARN, and the harness keeps the conversation history itself"
        ),
    )


def test_boot_warnings_are_in_ascending_variable_name_order():
    environ = {
        **_REQUIRED,
        "AGENT_ARN": _HARNESS_ARN,
        "AGENT_MANAGES_HISTORY": "false",
        "FILE_INPUT_MODALITIES": "image",
    }

    result = load_env(environ)

    assert result.boot_warnings == (
        (
            "Ignoring AGENT_MANAGES_HISTORY: AGENT_ARN is a harness "
            "ARN, and the harness keeps the conversation history itself"
        ),
        (
            "Ignoring FILE_INPUT_MODALITIES: AGENT_ARN is a harness ARN, "
            "and InvokeHarness accepts text content only"
        ),
    )


def test_non_boolean_agent_manages_history_is_rejected():
    environ = {**_REQUIRED, "AGENT_MANAGES_HISTORY": "yes"}

    with pytest.raises(ValueError, match="AGENT_MANAGES_HISTORY must be"):
        load_env(environ)


def test_an_arn_naming_no_endpoint_sends_no_qualifier():
    runtime = load_env({**_REQUIRED, "AGENT_ARN": _RUNTIME_ARN})
    harness = load_env({**_REQUIRED, "AGENT_ARN": _HARNESS_ARN})

    assert runtime.agent_qualifier is None
    assert harness.agent_qualifier is None
    assert runtime.boot_warnings == ()
    assert harness.boot_warnings == ()


_GATEWAY_URL = "https://my-gateway-abcdefghij.gateway.bedrock-agentcore.us-west-2.amazonaws.com/agent"


def test_runtime_can_be_invoked_through_a_gateway():
    result = load_env({**_REQUIRED, "AGENT_GATEWAY_URL": _GATEWAY_URL})

    assert result.agent_gateway_url == _GATEWAY_URL
    assert result.agent_arn == _RUNTIME_ARN
    assert result.agent_region == "us-west-2"
    assert result.boot_warnings == ()


@pytest.mark.parametrize("extra", [{}, {"AGENT_GATEWAY_URL": ""}])
def test_unset_or_empty_gateway_keeps_direct_runtime_invocation(extra):
    assert load_env({**_REQUIRED, **extra}).agent_gateway_url is None


@pytest.mark.parametrize("extra", [{}, {"AGENT_ARN": ""}])
def test_a_gateway_can_be_invoked_without_a_runtime_arn(extra):
    result = load_env(
        {"SLACK_BOT_TOKEN": "xoxb-test", "AGENT_GATEWAY_URL": _GATEWAY_URL, **extra}
    )

    assert result.agent_gateway_url == _GATEWAY_URL
    assert result.agent_arn is None
    assert result.agent_region == "us-west-2"
    assert result.agent_qualifier is None
    assert result.agent_manages_history is False
    assert result.boot_warnings == ()


def test_a_gateway_without_an_arn_requires_a_signing_region_in_its_url():
    with pytest.raises(ValueError, match="AGENT_GATEWAY_URL must be"):
        load_env(
            {
                "SLACK_BOT_TOKEN": "xoxb-test",
                "AGENT_GATEWAY_URL": "https://example.com/agent",
            }
        )


def test_a_gateway_keeps_history_and_file_settings_without_an_arn():
    result = load_env(
        {
            "SLACK_BOT_TOKEN": "xoxb-test",
            "AGENT_GATEWAY_URL": _GATEWAY_URL,
            "AGENT_MANAGES_HISTORY": "true",
            "FILE_INPUT_MODALITIES": "image,document",
        }
    )

    assert result.agent_manages_history is True
    assert result.file_input_modalities == ("image", "document")
    assert result.boot_warnings == ()


def test_sdk_gateway_mode_keeps_the_endpoint_selected_by_the_arn():
    result = load_env(
        {
            **_REQUIRED,
            "AGENT_ARN": f"{_RUNTIME_ARN}/runtime-endpoint/prod",
            "AGENT_GATEWAY_URL": _GATEWAY_URL,
        }
    )

    assert result.agent_arn == _RUNTIME_ARN
    assert result.agent_qualifier == "prod"
    assert result.agent_gateway_url == _GATEWAY_URL


def test_a_harness_ignores_the_runtime_gateway_with_a_warning():
    result = load_env(
        {**_REQUIRED, "AGENT_ARN": _HARNESS_ARN, "AGENT_GATEWAY_URL": _GATEWAY_URL}
    )

    assert result.agent_gateway_url is None
    assert result.boot_warnings == (
        "Ignoring AGENT_GATEWAY_URL: Gateway routing is for Runtime agents",
    )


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
    secret = {"SLACK_BOT_TOKEN": "xoxb-secret", "AGENT_ARN": _HARNESS_ARN}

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
    assert result.agent_gateway_url is None
    assert result.boot_warnings == ()


def test_an_agent_url_is_signed_for_the_service_and_region_given():
    result = load_env(
        {
            "SLACK_BOT_TOKEN": "xoxb-test",
            "AGENT_URL": _AGENT_URL,
            "AGENT_SIGV4_SERVICE": "lambda",
            "AGENT_SIGV4_REGION": "us-east-1",
            "AGENT_MANAGES_HISTORY": "true",
            "FILE_INPUT_MODALITIES": "image",
        }
    )

    assert result.agent_url == _AGENT_URL
    assert result.agent_sigv4 == ("lambda", "us-east-1")
    assert result.agent_manages_history is True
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
        ({"AGENT_GATEWAY_URL": _GATEWAY_URL}, "AGENT_URL cannot be combined"),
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
            "AGENT_ARN": _HARNESS_ARN,
            "AGENT_GATEWAY_URL": _GATEWAY_URL,
            "AGENT_SIGV4_SERVICE": "lambda",
            "AGENT_SIGV4_REGION": "us-east-1",
        }
    )

    assert result.agent_sigv4 is None
    assert result.boot_warnings == (
        "Ignoring AGENT_GATEWAY_URL: Gateway routing is for Runtime agents",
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


def test_the_protocol_is_welt_io_unless_ag_ui_is_asked_for():
    for value, protocol in (
        ({}, "welt-io"),
        ({"AGENT_PROTOCOL": ""}, "welt-io"),
        ({"AGENT_PROTOCOL": "welt-io"}, "welt-io"),
        ({"AGENT_PROTOCOL": "ag-ui"}, "ag-ui"),
    ):
        assert load_env({**_REQUIRED, **value}).agent_protocol == protocol


def test_an_unknown_protocol_stops_at_startup():
    with pytest.raises(ValueError, match="AGENT_PROTOCOL"):
        load_env({**_REQUIRED, "AGENT_PROTOCOL": "AG-UI"})


def test_the_bucket_for_paused_runs_is_optional():
    assert load_env(_REQUIRED).paused_run_bucket is None
    assert load_env({**_REQUIRED, "PAUSED_RUN_BUCKET": ""}).paused_run_bucket is None
    env = load_env({**_REQUIRED, "PAUSED_RUN_BUCKET": "runs"})
    assert env.paused_run_bucket == "runs"


def test_a_harness_ignores_ag_ui_with_a_warning():
    env = load_env({**_REQUIRED, "AGENT_ARN": _HARNESS_ARN, "AGENT_PROTOCOL": "ag-ui"})

    assert env.agent_protocol == "welt-io"
    [warning] = env.boot_warnings
    assert warning.startswith("Ignoring AGENT_PROTOCOL:")
