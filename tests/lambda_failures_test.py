"""What the functions of the Lambda entry give when a call they make fails.

A request comes as a Function URL hands it over: a post in a DM, signed by
Slack or by someone guessing its secret. The function reads its credentials
from Secrets Manager, asks Slack who its bot is, and hands the post to an
invocation of its own.
"""

from __future__ import annotations

import json
import logging
import time
from types import SimpleNamespace

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError, ProfileNotFound
from footfault import Failure, Patch, Result, check, run
from slack_bolt import App
from slack_bolt.adapter.aws_lambda import SlackRequestHandler
from slack_bolt.error import BoltError
from slack_sdk import WebClient
from slack_sdk.signature import SignatureVerifier
from slack_sdk.web import SlackResponse

import lambda_function
from app import agent_service, secret_service
from app.env import load_env
from lambda_function import (
    _get_env,
    _get_handler,
    _slack_environ,
    create_bolt_app,
    just_ack,
    lambda_handler,
)
from tests.reply_failures_test import (
    AGENT_ARN,
    BOT,
    CHANNEL,
    PERSON,
    POST,
    TEAM,
    slack_error,
)

SLACK_CREDENTIALS = "arn:aws:secretsmanager:us-west-2:123456789012:secret:slack-AbCdEf"
SLACK_KEY = "shh"
FUNCTION_ARN = "arn:aws:lambda:us-west-2:123456789012:function:welt"
CONTEXT = SimpleNamespace(
    function_name="welt",
    invoked_function_arn=FUNCTION_ARN,
    aws_request_id="r-1",
    log_stream_name="s-1",
)
AWS_FAILURES = [
    Failure(
        ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "Call")
    ),
    Failure(EndpointConnectionError(endpoint_url="https://aws")),
]


class Aws:
    """Secrets Manager with the secret, and Lambda with what it was handed."""

    def __init__(self) -> None:
        self.handed: list[str] = []

    def client(self, service: str, **_: object) -> Aws:
        assert service in ("secretsmanager", "lambda")
        return self

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        assert SecretId == SLACK_CREDENTIALS
        secret = {
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_SIGNING_SECRET": SLACK_KEY,
        }
        return {"SecretString": json.dumps(secret)}

    def invoke(self, **kwargs: str) -> dict[str, int]:
        assert kwargs["FunctionName"] == FUNCTION_ARN
        self.handed.append(kwargs["Payload"])
        return {"StatusCode": 202}


def request_signed_with(secret: str) -> dict:
    body = json.dumps(
        {
            "type": "event_callback",
            "team_id": TEAM,
            "event": {
                "type": "message",
                "channel_type": "im",
                "channel": CHANNEL,
                "user": PERSON,
                "text": "What time is it?",
                "ts": POST,
            },
        }
    )
    now = str(int(time.time()))
    return {
        "requestContext": {"http": {"method": "POST"}},
        "headers": {
            "content-type": "application/json",
            "x-slack-request-timestamp": now,
            "x-slack-signature": SignatureVerifier(secret).generate_signature(
                timestamp=now, body=body
            ),
        },
        "body": body,
        "isBase64Encoded": False,
    }


def auth_test(client: WebClient, **_: object) -> SlackResponse:
    return SlackResponse(
        client=client,
        http_verb="POST",
        api_url="https://slack.com/api/",
        req_args={},
        data={"ok": True, "bot_id": "B1", "user_id": BOT, "team_id": TEAM},
        headers={},
        status_code=200,
    )


ASK_SLACK = Patch(
    WebClient.auth_test,
    fake=auth_test,
    failures=[Failure(slack_error("invalid_auth")), Failure(TimeoutError)],
)
CREDENTIALS = (("SLACK_BOT_TOKEN", "xoxb-test"), ("SLACK_SIGNING_SECRET", SLACK_KEY))


@pytest.fixture
def aws(monkeypatch: pytest.MonkeyPatch) -> Aws:
    """AWS for a function that has its Slack credentials in a secret."""
    monkeypatch.setenv("SLACK_SECRET_ARN", SLACK_CREDENTIALS)
    for name in ("SLACK_BOT_TOKEN", "SLACK_SIGNING_SECRET", "AGENT_ARN", "AGENT_URL"):
        monkeypatch.delenv(name, raising=False)
    aws = Aws()
    monkeypatch.setattr(boto3, "client", aws.client)
    # The function sets up logging for the whole process.
    monkeypatch.setattr(logging.root, "handlers", list(logging.root.handlers))
    return aws


def cold_start() -> None:
    lambda_function._get_handler.cache_clear()
    lambda_function._get_env.cache_clear()
    secret_service._client.cache_clear()
    secret_service._cache.clear()


@pytest.mark.parametrize("secret", [SLACK_KEY, "a guess"])
def test_lambda_handler_takes_a_post_only_when_signed_and_handed_over(
    secret: str, aws: Aws
):
    runs = run(
        lambda_handler,
        args=lambda: [request_signed_with(secret), CONTEXT],
        patches=[
            Patch(aws.get_secret_value, failures=AWS_FAILURES),
            ASK_SLACK,
            Patch(aws.invoke, failures=AWS_FAILURES),
        ],
        reset=[aws, cold_start],
    )
    happy = next(runs)
    signed = secret == SLACK_KEY
    assert happy.return_value["statusCode"] == (200 if signed else 401)
    assert len(aws.handed) == signed

    # Lambda answers for a function that raised, with an error.
    def a_failure_is_no_success_and_hands_nothing_over(result: Result) -> None:
        assert result.raised is not None or result.return_value["statusCode"] != 200
        assert not aws.handed

    check(runs, a_failure_is_no_success_and_hands_nothing_over)


def test_slack_environ_gives_the_secrets_credentials_or_raises(aws: Aws):
    for result in run(
        _slack_environ,
        args=[{"SLACK_SECRET_ARN": SLACK_CREDENTIALS}],
        patches=[Patch(aws.get_secret_value, failures=AWS_FAILURES)],
        reset=[cold_start],
    ):
        if result.failures():
            assert [result.raised] == [f.effect for f in result.failures()]
        else:
            environ, _ = result.return_value
            assert environ["SLACK_SIGNING_SECRET"] == SLACK_KEY


def slack_not_knowing_the_bot_is_raised(result: Result) -> None:
    # Bolt has an error of its own for what Slack answers.
    assert isinstance(result.raised, BoltError | TimeoutError)


def test_get_handler_keeps_only_a_handler_that_was_built(aws: Aws):
    runs = run(
        _get_handler,
        args=[CREDENTIALS, ()],
        patches=[ASK_SLACK],
        reset=[cold_start],
    )
    handler = next(runs).return_value
    assert isinstance(handler, SlackRequestHandler)
    assert _get_handler(CREDENTIALS, ()) is handler

    def nothing_is_kept(result: Result) -> None:
        assert _get_handler.cache_info().currsize == 0

    check(runs, slack_not_knowing_the_bot_is_raised, nothing_is_kept)


def test_get_env_keeps_only_a_configuration_that_reaches_the_agent(
    aws: Aws, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("AGENT_ARN", AGENT_ARN)
    monkeypatch.setattr(agent_service, "_client", None)
    monkeypatch.setattr(agent_service, "_http_client", None)
    made: list[tuple[str, str]] = []

    def client(service: str, *, region_name: str, **_: object) -> object:
        made.append((service, region_name))
        return object()

    wrong = Failure(ProfileNotFound(profile="welt"))
    for result in run(
        _get_env,
        args=[CREDENTIALS, ()],
        patches=[Patch(boto3.client, fake=client, failures=[wrong])],
        reset=[made, cold_start],
    ):
        if result.failures():
            assert result.raised is wrong.effect
            assert _get_env.cache_info().currsize == 0
        else:
            env = result.return_value
            assert (env.slack_bot_token, env.agent_arn) == ("xoxb-test", AGENT_ARN)
            assert made == [("bedrock-agentcore", "us-west-2")]
            assert _get_env(CREDENTIALS, ()) is env


def test_create_bolt_app_raises_when_slack_does_not_know_the_bot():
    env = load_env({"SLACK_BOT_TOKEN": "xoxb-test"})
    runs = run(create_bolt_app, args=[env, SLACK_KEY], patches=[ASK_SLACK])
    assert isinstance(next(runs).return_value, App)
    check(runs, slack_not_knowing_the_bot_is_raised)


def test_a_request_is_acknowledged_or_the_failure_comes_out():
    class Bolt:
        def ack(self) -> None:
            pass

    bolt = Bolt()
    runs = run(
        just_ack,
        args=lambda: [bolt.ack],
        patches=[Patch(bolt.ack, failures=[Failure(BoltError("not acknowledged"))])],
    )
    assert len(next(runs).calls()) == 1

    def the_failure_comes_out(result: Result) -> None:
        assert [result.raised] == [failure.effect for failure in result.failures()]

    check(runs, the_failure_comes_out)
