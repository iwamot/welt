"""A changed Slack secret takes effect within five minutes, read no oftener."""

import json

import pytest

from app import secret_service
from app.secret_service import fetch_slack_secret

ARN = "arn:aws:secretsmanager:us-west-2:123456789012:secret:slack-AbCdEf"


class Clock:
    now = 1000.0

    def monotonic(self) -> float:
        return self.now


class Secrets:
    """Secrets Manager holding one secret, counting how often it is read."""

    def __init__(self) -> None:
        self.held = {"SLACK_BOT_TOKEN": "xoxb-old"}
        self.reads = 0

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        assert SecretId == ARN
        self.reads += 1
        return {"SecretString": json.dumps(self.held)}


def test_a_secret_is_read_again_once_five_minutes_old(monkeypatch: pytest.MonkeyPatch):
    clock, secrets = Clock(), Secrets()
    monkeypatch.setattr(secret_service, "time", clock)
    monkeypatch.setattr(secret_service, "_client", lambda _: secrets)
    monkeypatch.setattr(secret_service, "_cache", {})

    def token() -> str:
        return fetch_slack_secret(ARN)["SLACK_BOT_TOKEN"]

    assert token() == "xoxb-old"
    secrets.held = {"SLACK_BOT_TOKEN": "xoxb-new"}
    clock.now += 299
    assert token() == "xoxb-old"
    assert secrets.reads == 1
    clock.now += 1
    assert token() == "xoxb-new"
    assert secrets.reads == 2
