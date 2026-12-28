from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import replace
from itertools import combinations, product

import pytest

from app.env import (
    SLACK_SECRET_KEYS,
    Env,
    _get_int,
    _get_log_level,
    _get_queue_url,
    _refuse_removed_settings,
    apply_slack_secret,
    load_env,
    require_env,
)

RUNTIME_ARN = (
    "arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/my_agent-abcdefghij"
)
HARNESS_ARN = (
    "arn:aws:bedrock-agentcore:us-west-2:123456789012:harness/MyHarness-XyZ1234567"
)
AGENT_URL = "https://abcdefghij.example.lambda-web.us-east-1.on.aws"
QUEUE_URL = "https://sqs.ap-northeast-1.amazonaws.com/123456789012/welt.fifo"
GATEWAY_URL = (
    "https://my-gateway-abcdefghij.gateway.bedrock-agentcore.us-west-2"
    ".amazonaws.com/agent"
)
# What Welt starts with when nothing but the token is set.
TOKEN = {"SLACK_BOT_TOKEN": "xoxb-test"}
DEFAULTS = Env(
    agent_arn=None,
    agent_region=None,
    agent_qualifier=None,
    agent_url=None,
    agent_sigv4=None,
    slack_bot_token=TOKEN["SLACK_BOT_TOKEN"],
    log_level="INFO",
    deps_log_level="INFO",
    slack_stream_buffer_size=256,
    file_input_modalities=(),
    sqs_queue_url=None,
    paused_run_bucket=None,
    file_bucket=None,
    boot_warnings=(),
)
# Where the agent is, by settings that say so.
AGENTS: list[tuple[dict[str, str], dict[str, str]]] = [
    ({}, {}),
    ({"AGENT_ARN": RUNTIME_ARN}, {"agent_arn": RUNTIME_ARN}),
    ({"AGENT_URL": AGENT_URL}, {"agent_url": AGENT_URL}),
]
# Settings read on their own: what sets each, and to what.
SETTINGS: dict[str, dict[str, object]] = {
    "LOG_LEVEL": {
        name: name for name in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
    },
    "DEPS_LOG_LEVEL": {"DEBUG": "DEBUG", "WARNING": "WARNING"},
    "SLACK_STREAM_BUFFER_SIZE": {"1": 1, "1024": 1024},
    "FILE_INPUT_MODALITIES": {
        "image": ("image",),
        "image,document": ("image", "document"),
    },
    "SQS_QUEUE_URL": {QUEUE_URL: QUEUE_URL},
    "PAUSED_RUN_BUCKET": {"runs": "runs"},
    "FILE_BUCKET": {"files": "files"},
}
# What each setting does not take, and what the refusal says of it.
REFUSED: dict[str, tuple[tuple[str, ...], str]] = {
    "AGENT_ARN": (("runtime/my_agent-abcdefghij", "arn"), "must be a full"),
    "LOG_LEVEL": (("INF0", "debug", "10"), "must be a logging level"),
    "DEPS_LOG_LEVEL": (("INF0", "info"), "must be a logging level"),
    "SLACK_STREAM_BUFFER_SIZE": (("many", "1.5", "0", "-1"), "must be a"),
    "SQS_QUEUE_URL": (
        ("<queue-url>", "welt.fifo", "arn:aws:sqs:ap-northeast-1:123456789012:q.fifo"),
        "",
    ),
}
# Settings of earlier releases: what still means what Welt does, and what
# does not any more.
REMOVED: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "AGENT_GATEWAY_URL": (("",), (GATEWAY_URL,)),
    "AGENT_PROTOCOL": (("", "ag-ui"), ("welt-io", "AG-UI")),
    "AGENT_MANAGES_HISTORY": (("", "false", "False"), ("true", "yes")),
}


def refusal(environ: Mapping[str, str]) -> str:
    """What the refusal to start with these settings says."""
    with pytest.raises(ValueError) as refused:
        load_env(environ)
    return str(refused.value)


def loaded(changes: Mapping[str, object]) -> Env:
    """The defaults with some fields set."""
    arn = changes.get("agent_arn")
    region = {"agent_region": "us-west-2"} if arn is not None else {}
    return replace(DEFAULTS, **{**region, **changes})


def test_each_setting_sets_its_own_field_and_an_empty_one_nothing():
    for (settings, fields), (name, values) in product(AGENTS, SETTINGS.items()):
        environ = {**TOKEN, **settings}
        assert load_env(environ) == loaded(fields)
        assert load_env({**environ, name: ""}) == loaded(fields)
        for text, value in values.items():
            assert load_env({**environ, name: text}) == loaded(
                {**fields, name.lower(): value}
            )


def test_settings_do_not_change_what_another_sets():
    chosen = {name: next(iter(values.items())) for name, values in SETTINGS.items()}
    for (settings, fields), pair in product(AGENTS, combinations(chosen, 2)):
        environ = {**TOKEN, **settings, **{name: chosen[name][0] for name in pair}}
        assert load_env(environ) == loaded(
            {**fields, **{name.lower(): chosen[name][1] for name in pair}}
        )


def test_every_log_level_python_knows_is_taken():
    for name, level in product(
        ("LOG_LEVEL", "DEPS_LOG_LEVEL"), logging.getLevelNamesMapping()
    ):
        assert load_env({**TOKEN, name: level}) == loaded({name.lower(): level})


def test_a_value_a_setting_does_not_take_stops_at_startup():
    for name, (values, says) in REFUSED.items():
        for value in values:
            said = refusal({**TOKEN, name: value})
            assert name in said
            assert says in said


def test_a_runtime_endpoint_becomes_the_qualifier_and_a_harness_is_refused():
    for endpoint in ("prod", "DEFAULT"):
        arn = f"{RUNTIME_ARN}/runtime-endpoint/{endpoint}"
        assert load_env({**TOKEN, "AGENT_ARN": arn}) == loaded(
            {"agent_arn": RUNTIME_ARN, "agent_qualifier": endpoint}
        )
        harness = f"{HARNESS_ARN}/harness-endpoint/{endpoint}"
        for arn in (HARNESS_ARN, harness):
            assert "harness ARN" in refusal({**TOKEN, "AGENT_ARN": arn})


def test_an_agent_url_is_signed_for_only_with_both_settings():
    values = ("", None)
    for url, service, region in product(
        (AGENT_URL, "http://localhost:9000"),
        ("lambda", *values),
        ("us-east-1", *values),
    ):
        environ = {
            name: value
            for name, value in (
                ("AGENT_URL", url),
                ("AGENT_SIGV4_SERVICE", service),
                ("AGENT_SIGV4_REGION", region),
            )
            if value is not None
        }
        if bool(service) != bool(region):
            assert "must be set together" in refusal({**TOKEN, **environ})
            continue
        assert load_env({**TOKEN, **environ}) == loaded(
            {"agent_url": url} | ({"agent_sigv4": (service, region)} if service else {})
        )


def test_signing_settings_without_an_agent_url_are_ignored_with_a_warning_each():
    names = ("AGENT_SIGV4_REGION", "AGENT_SIGV4_SERVICE")
    for (settings, fields), url in product(AGENTS[:2], ({}, {"AGENT_URL": ""})):
        for count in range(len(names) + 1):
            for given in combinations(names, count):
                environ = {**TOKEN, **settings, **url, **dict.fromkeys(given, "x")}
                result = load_env(environ)
                assert replace(result, boot_warnings=()) == loaded(fields)
                warned = [warning.split(":")[0] for warning in result.boot_warnings]
                assert warned == [f"Ignoring {name}" for name in given]


def test_an_agent_url_is_the_only_address_and_an_http_one():
    both = {**TOKEN, "AGENT_ARN": RUNTIME_ARN, "AGENT_URL": AGENT_URL}
    assert "AGENT_URL cannot be combined" in refusal(both)
    for url in ("example.com/agent", "ftp://example.com", "localhost:9000", "https:/x"):
        assert "HTTP or HTTPS URL" in refusal({**TOKEN, "AGENT_URL": url})


def test_a_removed_setting_stops_at_startup_unless_it_changes_nothing():
    for settings, _ in AGENTS:
        environ = {**TOKEN, **settings}
        for name, (harmless, refused) in REMOVED.items():
            for value in harmless:
                assert load_env({**environ, name: value}) == load_env(environ)
            for value in refused:
                assert f"{name} is no longer" in refusal({**environ, name: value})


def test_a_required_variable_is_given_or_refused_by_name():
    names = ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_SIGNING_SECRET")
    for name, other in product(names, names):
        for value in ("x", " ", "日本"):
            assert require_env({other: "other", name: value}, name) == value
        empty = {name: ""} if other == name else {other: "other", name: ""}
        for environ in ({}, empty):
            with pytest.raises(ValueError, match=f"^{name} must be set$"):
                require_env(environ, name)
    assert "SLACK_BOT_TOKEN must be set" in refusal({})


def test_a_secret_supplies_only_the_slack_credentials_it_holds():
    for held in product((None, "", "secret"), repeat=len(SLACK_SECRET_KEYS)):
        secret = {
            name: value
            for name, value in zip(SLACK_SECRET_KEYS, held, strict=True)
            if value is not None
        }
        for given in product((None, "", "env"), repeat=len(SLACK_SECRET_KEYS)):
            environ = {"AGENT_ARN": RUNTIME_ARN} | {
                name: value
                for name, value in zip(SLACK_SECRET_KEYS, given, strict=True)
                if value is not None
            }
            before = dict(environ)
            merged, warnings = apply_slack_secret(
                environ, {**secret, "AGENT_ARN": "arn:other"}
            )
            assert environ == before
            assert merged.keys() == environ.keys() | secret.keys()
            assert merged["AGENT_ARN"] == RUNTIME_ARN
            for name in merged.keys() & {*SLACK_SECRET_KEYS}:
                source = secret if name in secret else environ
                assert merged[name] == source[name]
            # Only a value that was there and is not used is worth a warning.
            unused = [
                name
                for name in SLACK_SECRET_KEYS
                if name in secret and environ.get(name)
            ]
            assert [warning.split(":")[0] for warning in warnings] == [
                f"Ignoring {name}" for name in unused
            ]


def test_only_a_setting_of_an_earlier_release_that_still_matters_is_refused():
    _refuse_removed_settings({**TOKEN, "AGENT_URL": AGENT_URL})
    for name, (harmless, refused) in REMOVED.items():
        for value in harmless:
            _refuse_removed_settings({**TOKEN, name: value})
        for value in refused:
            with pytest.raises(ValueError, match=f"^{name} is no longer supported"):
                _refuse_removed_settings({**TOKEN, name: value})


def test_a_queue_url_is_given_as_it_is_or_refused_by_the_settings_name():
    for name in ("SQS_QUEUE_URL", "OTHER_QUEUE"):
        assert _get_queue_url({name: QUEUE_URL}, name) == QUEUE_URL
        for environ in ({}, {name: ""}, {"UNRELATED": "not a url"}):
            assert _get_queue_url(environ, name) is None
        for value in REFUSED["SQS_QUEUE_URL"][0]:
            with pytest.raises(ValueError, match=f"^{name}: "):
                _get_queue_url({name: value}, name)


def test_a_number_reads_as_written_and_the_default_stands_in_for_none():
    for name, default in product(("SIZE", "COUNT"), (0, 256)):
        for number in (-1, 0, 1, 10**20):
            assert _get_int({name: str(number)}, name, default) == number
        for environ in ({}, {name: ""}, {"UNRELATED": "7"}):
            assert _get_int(environ, name, default) == default
        for value in ("many", "1.5", "0x10", "1e3", " "):
            with pytest.raises(ValueError, match=f"^{name} must be an integer"):
                _get_int({name: value}, name, default)


def test_a_log_level_is_one_logging_takes():
    for name in ("LOG_LEVEL", "DEPS_LOG_LEVEL"):
        for level in logging.getLevelNamesMapping():
            assert _get_log_level({name: level}, name) == level
        for environ in ({}, {name: ""}, {"UNRELATED": "DEBUG"}):
            assert _get_log_level(environ, name) == "INFO"
        for value in ("INF0", "debug", "10", " INFO"):
            with pytest.raises(ValueError, match=f"^{name} must be a logging level"):
                _get_log_level({name: value}, name)
