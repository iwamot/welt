"""What the Slack secret gives when a read of it from Secrets Manager fails.

The secret is another one every second. Each run asks for it so long after it
was last read, and fails that read in one of the ways it can fail.

A changed secret takes effect within five minutes, so what is given is never
older than that, and until then it is not read again. A read that fails
raises rather than give an old secret, and is made again the next time.
"""

from __future__ import annotations

import json

import boto3
import pytest
from botocore.exceptions import (
    ClientError,
    EndpointConnectionError,
    ProfileNotFound,
)
from footfault import Failure, Patch, run

from app import secret_service
from app.secret_service import fetch_slack_secret

ARN = "arn:aws:secretsmanager:us-west-2:123456789012:secret:slack-AbCdEf"
FIVE_MINUTES = 300

# How a read fails, and what that raises.
RAISED: dict[Failure, type[Exception]] = {
    Failure(
        ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "denied"}},
            "GetSecretValue",
        )
    ): ClientError,
    Failure(
        EndpointConnectionError(endpoint_url="https://secretsmanager")
    ): EndpointConnectionError,
    Failure({"SecretString": "xoxb-1"}, label="not JSON"): ValueError,
    Failure({"SecretString": '["xoxb-1"]'}, label="not an object"): TypeError,
}
FAILURES = [*RAISED]


class Clock:
    """The time, which only the test moves."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now


class Secrets:
    """Secrets Manager, holding a secret that says when it was read."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:
        assert SecretId == ARN
        return {"SecretString": json.dumps({"SLACK_BOT_TOKEN": str(self.clock.now)})}


def test_a_failed_read_raises_and_what_is_given_is_never_five_minutes_old(
    monkeypatch: pytest.MonkeyPatch,
):
    clock = Clock()
    secrets = Secrets(clock)
    monkeypatch.setattr(secret_service, "time", clock)
    monkeypatch.setattr(secret_service, "_client", lambda _: secrets)

    def read_at(now: float) -> float:
        """When the secret given at that time was read."""
        clock.now = now
        return float(fetch_slack_secret(ARN)["SLACK_BOT_TOKEN"])

    for age in (0, 1, FIVE_MINUTES - 1):
        secret_service._cache.clear()
        assert read_at(0) == 0
        assert read_at(age) == 0

    # The secret was never read, or was read too long ago.
    for age in (None, FIVE_MINUTES, FIVE_MINUTES + 1, 2 * FIVE_MINUTES):
        now = float(age or 0)

        def as_it_was(age: int | None = age, now: float = now) -> list[object]:
            secret_service._cache.clear()
            if age is not None:
                read_at(0)
            clock.now = now
            return [ARN]

        for result in run(
            fetch_slack_secret,
            args=as_it_was,
            patches=[Patch(secrets.get_secret_value, failures=FAILURES)],
        ):
            if result.failures():
                [error] = result.failures()
                assert isinstance(result.raised, RAISED[error])
                # The next one to ask is given the secret of that time.
                assert read_at(now + 1) == now + 1
            else:
                assert result.return_value == {"SLACK_BOT_TOKEN": str(now)}
                assert read_at(now + 1) == now


def test_client_calls_the_region_of_the_secret_or_raises():
    def client(service: str, *, region_name: str) -> tuple[str, str]:
        return service, region_name

    wrong = Failure(ProfileNotFound(profile="welt"))
    for result in run(
        secret_service._client,
        args=[ARN],
        patches=[Patch(boto3.client, fake=client, failures=[wrong])],
        reset=[secret_service._client.cache_clear],
    ):
        if result.failures():
            assert result.raised is wrong.effect
        else:
            assert result.return_value == ("secretsmanager", "us-west-2")
    secret_service._client.cache_clear()
