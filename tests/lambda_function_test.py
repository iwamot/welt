from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace

import pytest
from slack_bolt import Ack
from slack_sdk import WebClient
from slack_sdk.signature import SignatureVerifier

import lambda_function
from lambda_function import _slack_environ, just_ack, lambda_handler

FUNCTION_ARN = "arn:aws:lambda:us-west-2:123456789012:function:welt"


def test_just_ack_answers_at_once():
    ack = Ack()

    just_ack(ack)

    assert ack.response is not None
    assert ack.response.status == 200


def test_slack_environ_passes_the_environment_through_without_a_secret():
    environ = {"SLACK_BOT_TOKEN": "xoxb-env", "SLACK_SIGNING_SECRET": "sign-env"}

    assert _slack_environ(environ) == (environ, ())


@pytest.mark.parametrize(("secret", "status"), [("shh", 200), ("guess", 401)])
def test_only_a_request_slack_signed_is_taken(
    secret: str, status: int, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_SIGNING_SECRET", "shh")
    for name in ("SLACK_SECRET_ARN", "AGENT_ARN", "AGENT_URL"):
        monkeypatch.delenv(name, raising=False)

    def auth_test(_client: WebClient, **_: object) -> dict[str, object]:
        return {"ok": True, "bot_id": "B1", "user_id": "U1", "team_id": "T1"}

    # Bolt checks the bot token as the app is made.
    monkeypatch.setattr(WebClient, "auth_test", auth_test)
    # The handler sets up logging for the whole process.
    monkeypatch.setattr(logging.root, "handlers", list(logging.root.handlers))
    lambda_function._get_handler.cache_clear()
    lambda_function._get_env.cache_clear()
    body = json.dumps({"type": "url_verification", "challenge": "c-1"})
    now = str(int(time.time()))
    signature = SignatureVerifier(secret).generate_signature(timestamp=now, body=body)

    result = lambda_handler(
        {
            "requestContext": {"http": {"method": "POST"}},
            "headers": {
                "content-type": "application/json",
                "x-slack-request-timestamp": now,
                "x-slack-signature": signature,
            },
            "body": body,
            "isBase64Encoded": False,
        },
        SimpleNamespace(
            function_name="welt",
            invoked_function_arn=FUNCTION_ARN,
            aws_request_id="r-1",
            log_stream_name="s-1",
        ),
    )

    assert result["statusCode"] == status
    assert ("c-1" in result["body"]) == (status == 200)
