"""Whose the bot token is, asked of Slack."""

from __future__ import annotations

from slack_bolt.authorization import AuthorizeResult
from slack_sdk.web.async_client import AsyncWebClient


async def identify(client: AsyncWebClient, bot_token: str) -> AuthorizeResult:
    """
    Ask Slack whose the bot token is, and what it may do.

    Args:
        client (AsyncWebClient): The Slack Web API client, which uses it.
        bot_token (str): The token.

    Returns:
        AuthorizeResult: The answer, as Bolt takes it.
    """
    identity = await client.auth_test()
    return AuthorizeResult.from_auth_test_response(
        auth_test_response=identity,
        bot_token=bot_token,
        bot_scopes=identity.headers.get("x-oauth-scopes"),
    )
