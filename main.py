"""Entry point for Welt, the Slack frontend for AgentCore agents.

Starts a Bolt AsyncApp on Socket Mode and routes new posts to the agent.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager, nullcontext

import boto3
from cobito import (
    QueuedRequest,
    poll_queue,
    queue_region,
)
from slack_bolt.adapter.socket_mode.async_handler import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncAck, AsyncApp
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.context.async_context import AsyncBoltContext
from slack_sdk.http_retry.builtin_async_handlers import AsyncRateLimitErrorRetryHandler
from slack_sdk.web.async_client import AsyncWebClient

from app import bolt_listeners
from app.agent_service import connect_agent
from app.attempt import attempt
from app.background import in_background
from app.bolt_listeners import Welt
from app.bolt_logic import (
    FORM_FIELD_ACTION_ID,
    INTERRUPT_ACTION_PATTERN,
    Bot,
    read_bot,
)
from app.bolt_middlewares import before_authorize
from app.env_logic import Env, load_env, require_env
from app.identity_service import identify
from app.log_service import use_log_level

logger = logging.getLogger(__name__)


def set_up_logging(env: Env) -> None:
    """
    Have the logs written at the levels configured, and the boot warnings.

    Timestamps matter here: unlike Lambda, where CloudWatch stamps every line,
    a local terminal shows only what the format carries.

    Args:
        env (Env): The validated configuration.
    """
    logging.basicConfig(
        level=env.deps_log_level,
        format="%(asctime)s %(levelname)s:%(name)s:%(message)s",
    )
    use_log_level(env, __name__)
    for warning in env.boot_warnings:
        logger.warning(warning)


async def main() -> None:
    """
    Configure Welt from the environment, and serve until a signal.

    Returns:
        None
    """
    env = load_env(os.environ, log_levels=logging.getLevelNamesMapping())
    if isinstance(env, ValueError):
        raise env
    slack_app_token = require_env(os.environ, "SLACK_APP_TOKEN")
    if isinstance(slack_app_token, ValueError):
        raise slack_app_token
    set_up_logging(env)
    await serve(Welt(env, connect_agent(env.agent)), slack_app_token)


async def serve(welt: Welt, slack_app_token: str) -> None:
    """
    Answer what Slack and the queue send until a signal.

    The replies in flight are cancelled only once the process ends, as Bolt
    runs the listeners as untracked tasks. Each then tells its thread by itself.

    Args:
        welt (Welt): What the replies are made with.
        slack_app_token (str): The app-level token.
    """

    # Given only the token, Bolt asks Slack whose it is when the first event
    # arrives, and drops the event when that fails. So Welt asks before it
    # connects, where a failure ends the start, and Bolt is given the answer.
    async def authorize() -> AuthorizeResult:
        return authorized

    app = create_bolt_app(welt, authorize)
    authorized = await identify(app.client, welt.env.slack_bot_token)
    bot = read_bot(authorized)
    if isinstance(bot, ValueError):
        raise bot

    async with (
        connected_to_slack(app, slack_app_token),
        queued_requests_answered(welt, app.client, bot, team_id=authorized.team_id),
    ):
        await shutdown_signal()
        logger.info("Shutting down...")


async def shutdown_signal() -> None:
    """Wait for the signal to stop."""
    stop = asyncio.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(signum, stop.set)
    await stop.wait()


@asynccontextmanager
async def connected_to_slack(
    app: AsyncApp, slack_app_token: str
) -> AsyncGenerator[None]:
    """
    Take what Slack sends while the body runs.

    Args:
        app (AsyncApp): Handles it.
        slack_app_token (str): The app-level token.
    """
    connection = AsyncSocketModeHandler(app, slack_app_token)
    try:
        await connection.connect_async()
        yield
    finally:
        await attempt(
            connection.close_async,
            failure="Failed to close the Slack connection",
            level=logging.DEBUG,
        )


def queued_requests_answered(
    welt: Welt, client: AsyncWebClient, bot: Bot, *, team_id: str | None
) -> AbstractAsyncContextManager[None]:
    """
    Answer the requests that arrive on SQS_QUEUE_URL's queue, if one is set,
    while the body runs.

    A queued request comes with none of the context a Slack event carries, so
    the workspace and who Welt is come from what Slack said of the token.

    Args:
        welt (Welt): What the replies are made with.
        client (AsyncWebClient): The Slack Web API client.
        bot (Bot): Welt, as Slack knows it.
        team_id (str | None): The workspace's team ID.

    Returns:
        AbstractAsyncContextManager[None]: Has them answered.
    """
    queue_url = welt.env.sqs_queue_url
    if queue_url is None:
        return nullcontext()

    async def answer(request: QueuedRequest, thread_ts: str) -> None:
        await bolt_listeners.answer_queued_request(
            welt=welt,
            client=client,
            request=request,
            thread_ts=thread_ts,
            team_id=team_id,
            bot=bot,
        )

    region = queue_region(queue_url)
    if isinstance(region, ValueError):
        raise region
    sqs = boto3.client("sqs", region_name=region)
    logger.info("Answering the requests on %s", queue_url)
    return in_background(
        poll_queue(sqs, queue_url, client, answer), name="queued-requests"
    )


def create_bolt_app(
    welt: Welt, authorize: Callable[[], Awaitable[AuthorizeResult]]
) -> AsyncApp:
    """
    Create and configure the Slack Bolt app instance.

    Args:
        welt (Welt): What the replies are made with.
        authorize (Callable[[], Awaitable[AuthorizeResult]]): Tells Bolt whose
            the bot token is, for each event.

    Returns:
        AsyncApp: The configured Slack Bolt app instance.
    """
    app = AsyncApp(
        token=welt.env.slack_bot_token,
        before_authorize=before_authorize,
        authorize=authorize,
        process_before_response=True,
    )
    app.client.retry_handlers.append(AsyncRateLimitErrorRetryHandler(max_retry_count=2))

    async def respond_to_new_post(
        context: AsyncBoltContext, payload: dict, client: AsyncWebClient
    ) -> None:
        await bolt_listeners.respond_to_new_post(
            welt=welt, context=context, payload=payload, client=client
        )

    async def respond_to_interrupt_action(
        context: AsyncBoltContext, body: dict, payload: dict, client: AsyncWebClient
    ) -> None:
        await bolt_listeners.respond_to_interrupt_action(
            welt=welt, context=context, body=body, payload=payload, client=client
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
