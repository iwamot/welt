from __future__ import annotations

from collections.abc import Mapping

import pytest

from app.secret_logic import CachedSecret, read_slack_secret, reusable_secret

SECRET = {"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_SIGNING_SECRET": "s"}


@pytest.mark.parametrize(
    ("cached", "now", "max_age", "expected"),
    [
        (CachedSecret(1000.0, SECRET), 1000.0, 300.0, SECRET),
        (CachedSecret(1000.0, SECRET), 1299.5, 300.0, SECRET),
        # It is as old as it may be, or older.
        (CachedSecret(1000.0, SECRET), 1300.0, 300.0, None),
        (CachedSecret(1000.0, SECRET), 1300.5, 300.0, None),
        # A monotonic clock may start at 0.
        (CachedSecret(0.0, SECRET), 0.0, 0.5, SECRET),
        (CachedSecret(0.0, SECRET), 0.5, 0.5, None),
        # A secret that holds nothing is one too.
        (CachedSecret(1000.0, {}), 1000.0, 300.0, {}),
        (None, 1000.0, 300.0, None),
    ],
)
def test_reusable_secret(
    cached: CachedSecret | None,
    now: float,
    max_age: float,
    expected: Mapping[str, str] | None,
):
    assert reusable_secret(cached, now=now, max_age=max_age) == expected


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (
            {
                "SecretString": '{"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_SIGNING_SECRET": "s"}',
                "Name": "s",
            },
            {"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_SIGNING_SECRET": "s"},
        ),
        (
            {"SecretString": '{"SLACK_APP_TOKEN": "xapp-1"}', "Name": "s"},
            {"SLACK_APP_TOKEN": "xapp-1"},
        ),
        (
            {"SecretString": '{\n  "SLACK_BOT_TOKEN": "日本"\n}', "Name": "s"},
            {"SLACK_BOT_TOKEN": "日本"},
        ),
        (
            {"SecretString": '{"SLACK_BOT_TOKEN": ""}', "Name": "s"},
            {"SLACK_BOT_TOKEN": ""},
        ),
        # Nothing else in it is read.
        (
            {
                "SecretString": '{"SLACK_BOT_TOKEN": "xoxb-1", "AGENT_ARN": 7, "slack_app_token": null}',
                "Name": "s",
            },
            {"SLACK_BOT_TOKEN": "xoxb-1"},
        ),
        ({"SecretString": "{}", "Name": "s"}, {}),
    ],
)
def test_read_slack_secret(response: dict[str, object], expected: dict[str, str]):
    assert read_slack_secret(response) == expected


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"SecretBinary": b"{}"},
        {"SecretString": None},
        {"SecretString": 7},
        {"SecretString": {}},
        {"SecretString": b"{}"},
        {"SecretString": ""},
        # The token itself, or as a line of an env file.
        {"SecretString": "xoxb-hidden"},
        {"SecretString": "SLACK_BOT_TOKEN=xoxb-hidden"},
        {"SecretString": '"xoxb-hidden"'},
        {"SecretString": "{'SLACK_BOT_TOKEN': 'xoxb-hidden'}"},
        {"SecretString": '["xoxb-hidden"]'},
        {"SecretString": '[{"SLACK_BOT_TOKEN": "xoxb-hidden"}]'},
        {"SecretString": "null"},
        {"SecretString": "true"},
        {"SecretString": "7"},
        {"SecretString": "[" * 200_000},
    ],
)
def test_read_slack_secret_refuses_what_is_no_object(response: Mapping[str, object]):
    refused = read_slack_secret(response)

    assert isinstance(refused, ValueError)
    # It shows nothing of the secret.
    assert str(refused) == "SLACK_SECRET_ARN must name a secret holding a JSON object"


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (
            {"SecretString": '{"SLACK_BOT_TOKEN": null}'},
            "SLACK_BOT_TOKEN in SLACK_SECRET_ARN's secret must be text",
        ),
        (
            {"SecretString": '{"SLACK_BOT_TOKEN": ["xoxb-hidden"]}'},
            "SLACK_BOT_TOKEN in SLACK_SECRET_ARN's secret must be text",
        ),
        (
            {
                "SecretString": '{"SLACK_BOT_TOKEN": "xoxb-hidden", "SLACK_SIGNING_SECRET": 7}'
            },
            "SLACK_SIGNING_SECRET in SLACK_SECRET_ARN's secret must be text",
        ),
        (
            {"SecretString": '{"SLACK_APP_TOKEN": {"v": "xapp-hidden"}}'},
            "SLACK_APP_TOKEN in SLACK_SECRET_ARN's secret must be text",
        ),
    ],
)
def test_read_slack_secret_refuses_a_credential_that_is_no_text(
    response: dict[str, object], message: str
):
    refused = read_slack_secret(response)

    assert isinstance(refused, ValueError)
    assert str(refused) == message
