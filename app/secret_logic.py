"""Pure logic for the Slack secret Welt reads from AWS Secrets Manager.

`secret_service` does the reading; this module decides whether a cached copy
may still be used and what shape the secret must have.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import NamedTuple

from app.env_logic import SLACK_SECRET_KEYS
from app.json_logic import read_json, text_in


class CachedSecret(NamedTuple):
    """A parsed secret and the monotonic time it was fetched at."""

    fetched_at: float
    secret: Mapping[str, str]


def reusable_secret(
    cached: CachedSecret | None, *, now: float, max_age: float
) -> Mapping[str, str] | None:
    """
    Return the cached secret while it is younger than max_age.

    Args:
        cached (CachedSecret | None): The cached copy, if any.
        now (float): The current monotonic time.
        max_age (float): How many seconds a fetched secret is reused.

    Returns:
        Mapping[str, str] | None: The secret, or None if it must be read again.
    """
    if cached is None or now - cached.fetched_at >= max_age:
        return None
    return cached.secret


def read_slack_secret(response: Mapping[str, object]) -> dict[str, str] | ValueError:
    """
    Read the Slack credentials from what Secrets Manager gave.

    Args:
        response (Mapping[str, object]): What GetSecretValue answered.

    Returns:
        dict[str, str] | ValueError: The credentials the secret holds, keyed
            like the environment variables; or why it cannot be used, as an
            error returned rather than raised. What it says shows nothing of
            the secret.
    """
    text = text_in(response, "SecretString")
    secret = None if text is None else read_json(text)
    if not isinstance(secret, dict):
        return ValueError("SLACK_SECRET_ARN must name a secret holding a JSON object")
    credentials: dict[str, str] = {}
    for name in SLACK_SECRET_KEYS:
        if name not in secret:
            continue
        value = secret[name]
        if not isinstance(value, str):
            return ValueError(f"{name} in SLACK_SECRET_ARN's secret must be text")
        credentials[name] = value
    return credentials
