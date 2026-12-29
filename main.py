"""Entry point for Welt, the Slack frontend for AgentCore agents.

Starts a Bolt AsyncApp on Socket Mode and routes new posts to the agent.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
from collections.abc import Awaitable, Callable

import boto3
from cobito import (
    QueuedRequest,
    close_open_streams,
    poll_queue,
    queue_region,
    scopes_from_header,
)
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncAck, AsyncApp
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.context.async_context import AsyncBoltContext
from slack_sdk.http_retry.builtin_async_handlers import AsyncRateLimitErrorRetryHandler
from slack_sdk.web.async_client import AsyncWebClient
from slack_sdk.web.async_slack_response import AsyncSlackResponse

from app import bolt_listeners
from app.agent_service import init_client, init_url_client, log_local_mode
from app.bolt_logic import FORM_FIELD_ACTION_ID, INTERRUPT_ACTION_PATTERN
from app.bolt_middlewares import before_authorize
from app.env import Env, load_env, require_env

logger = logging.getLogger(__name__)


async def main() -> None:
    """
    Start Welt: connect to Slack over Socket Mode and serve until a signal.

    Returns:
        None
    """
    env = load_env(os.environ)
    slack_app_token = require_env(os.environ, "SLACK_APP_TOKEN")
    # Timestamps matter here: unlike Lambda, where CloudWatch stamps every
    # line, a local terminal shows only what the format carries.
    logging.basicConfig(
        level=env.deps_log_level,
        format="%(asctime)s %(levelname)s:%(name)s:%(message)s",
    )
    # LOG_LEVEL applies to Welt's own loggers only, cobito's among them (it
    # holds Welt's Slack side); the root level above (DEPS_LOG_LEVEL) covers
    # the dependencies. See Env.deps_log_level.
    logging.getLogger("app").setLevel(env.log_level)
    logging.getLogger("cobito").setLevel(env.log_level)
    logger.setLevel(env.log_level)
    for warning in env.boot_warnings:
        logger.warning(warning)
    # An agent addressed by AGENT_URL needs no ARN; with neither, there is no
    # region and Welt runs in local mode.
    if env.agent_url is not None:
        init_url_client(url=env.agent_url, signing=env.agent_sigv4)
    elif env.agent_region is None:
        log_local_mode()
    else:
        init_client(region_name=env.agent_region)

    # Given only the token, Bolt asks Slack whose it is when the first event
    # arrives, and drops the event when that fails. So Welt asks before it
    # connects, where a failure ends the start, and Bolt is given the answer.
    async def authorize() -> AuthorizeResult:
        return AuthorizeResult.from_auth_test_response(
            auth_test_response=identity,
            bot_token=env.slack_bot_token,
            bot_scopes=identity.headers.get("x-oauth-scopes"),
        )

    app = create_bolt_app(env, authorize)
    identity = await app.client.auth_test()
    handler = AsyncSocketModeHandler(app, slack_app_token)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, stop.set)

    await handler.connect_async()
    polling = await start_polling(env, app.client, identity, env.sqs_queue_url)
    await stop.wait()
    logger.info("Shutting down...")
    if polling is not None:
        polling.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await polling
    # The replies in flight are still to be closed, whatever comes of this.
    try:
        await handler.close_async()
    except Exception:
        logger.debug("Failed to close the Slack connection", exc_info=True)
    # Bolt runs the listeners as untracked tasks, so the replies in flight
    # are cancelled when the loop closes and never reach their own cleanup.
    # Their messages are closed here instead, while there is still a loop.
    await close_open_streams()


async def start_polling(
    env: Env,
    client: AsyncWebClient,
    identity: AsyncSlackResponse,
    queue_url: str | None,
) -> asyncio.Task[None] | None:
    """
    Start answering the requests that arrive on SQS_QUEUE_URL's queue.

    Nothing starts when the queue is not set. A queued request comes with
    none of the context a Slack event carries, so the workspace, Welt's own
    user ID and the bot token's scopes come from what Slack said of the token.

    Args:
        env (Env): The validated configuration.
        client (AsyncWebClient): The Slack Web API client.
        identity (AsyncSlackResponse): Slack's answer to auth.test.
        queue_url (str | None): The queue's URL, if one is set.

    Returns:
        asyncio.Task[None] | None: The polling, to cancel on shutdown; None
            when there is no queue.
    """
    if not queue_url:
        return None
    sqs = boto3.client("sqs", region_name=queue_region(queue_url))
    team_id = identity["team_id"]
    bot_user_id = identity["user_id"]
    bot_scopes = scopes_from_header(identity.headers.get("x-oauth-scopes", ""))

    async def answer(request: QueuedRequest, thread_ts: str) -> None:
        await bolt_listeners.answer_queued_request(
            env=env,
            client=client,
            request=request,
            thread_ts=thread_ts,
            team_id=team_id,
            bot_user_id=bot_user_id,
            bot_scopes=bot_scopes,
        )

    logger.info("Answering the requests on %s", queue_url)
    return asyncio.create_task(poll_queue(sqs, queue_url, client, answer))


def create_bolt_app(
    env: Env, authorize: Callable[[], Awaitable[AuthorizeResult]]
) -> AsyncApp:
    """
    Create and configure the Slack Bolt app instance.

    Args:
        env (Env): The validated configuration.
        authorize (Callable[[], Awaitable[AuthorizeResult]]): Tells Bolt whose
            the bot token is, for each event.

    Returns:
        AsyncApp: The configured Slack Bolt app instance.
    """
    app = AsyncApp(
        token=env.slack_bot_token,
        before_authorize=before_authorize,
        authorize=authorize,
        process_before_response=True,
    )
    app.client.retry_handlers.append(AsyncRateLimitErrorRetryHandler(max_retry_count=2))

    async def respond_to_new_post(
        context: AsyncBoltContext, payload: dict, client: AsyncWebClient
    ) -> None:
        await bolt_listeners.respond_to_new_post(
            env=env, context=context, payload=payload, client=client
        )

    async def respond_to_interrupt_action(
        context: AsyncBoltContext, body: dict, payload: dict, client: AsyncWebClient
    ) -> None:
        await bolt_listeners.respond_to_interrupt_action(
            env=env, context=context, body=body, payload=payload, client=client
        )

    app.event("message")(ack=just_ack, lazy=[respond_to_new_post])
    app.action(INTERRUPT_ACTION_PATTERN)(
        ack=just_ack, lazy=[respond_to_interrupt_action]
    )
    app.action(FORM_FIELD_ACTION_ID)(just_ack)
    return app


async def just_ack(ack: AsyncAck) -> None:
    """
    Acknowledge the incoming request immediately.

    The real work happens in the lazy listener, keeping the 3-second ack.

    Args:
        ack (AsyncAck): The acknowledgment function provided by Slack Bolt.

    Returns:
        None
    """
    await ack()


if __name__ == "__main__":
    asyncio.run(main())
