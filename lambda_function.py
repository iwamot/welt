"""AWS Lambda entry point for Welt, the Slack frontend for AgentCore agents.

Serves the same conversation flow as `main.py` over the Slack Events API
(HTTP request URL) instead of Socket Mode, for deployments on the Lambda
Python runtime. Bolt acks each event within Slack's 3-second window and
re-invokes this same function asynchronously to run the lazy listener, so
the function's IAM role must allow `lambda:InvokeFunction` on the function
itself. Configure the handler as `lambda_function.lambda_handler` (the
Python runtime default) and point the Slack app's Events API request URL at
the function.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import os

from cobito import QueuedRequest, answer_queued_message
from slack_bolt import Ack, App, BoltContext
from slack_bolt.adapter.aws_lambda import SlackRequestHandler
from slack_sdk.http_retry.builtin_async_handlers import AsyncRateLimitErrorRetryHandler
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler
from slack_sdk.web.async_client import AsyncWebClient

from app import bolt_listeners
from app.agent_service import connect_agent
from app.bolt_listeners import Welt
from app.bolt_logic import FORM_FIELD_ACTION_ID, INTERRUPT_ACTION_PATTERN, read_bot
from app.bolt_middlewares import before_authorize_http
from app.env_logic import (
    Env,
    apply_slack_secret,
    credentials_in,
    find_slack_secret,
    load_env,
    require_env,
    with_credentials,
)
from app.identity_service import identify
from app.log_service import use_log_level
from app.queue_logic import QueuedRecord, read_queued_records, report_undelivered
from app.secret_service import fetch_slack_secret

logger = logging.getLogger(__name__)


def lambda_handler(event: dict, context: object) -> dict:
    """
    Handle one Lambda invocation: an Events API request, a lazy run, or
    requests from an SQS queue.

    Args:
        event (dict): The Lambda event (an HTTP request from a Function URL
            or API Gateway, Bolt's lazy-listener re-invocation, or an SQS
            trigger's batch).
        context (object): The Lambda context object.

    Returns:
        dict: The HTTP response for the Lambda runtime, or for an SQS batch,
            the messages to deliver again (`batchItemFailures`).
    """
    environ, secret_warnings = _slack_environ()
    credentials = credentials_in(environ)
    records = read_queued_records(event)
    if records is None:
        return _get_handler(credentials, secret_warnings).handle(event, context)
    if isinstance(records, ValueError):
        raise records
    return asyncio.run(
        _answer_queued_records(_get_welt(credentials, secret_warnings), records)
    )


async def _answer_queued_records(welt: Welt, records: list[QueuedRecord]) -> dict:
    """
    Answer the requests in an SQS trigger's batch, in order.

    A message whose answer could not be opened is delivered again, and so is
    every message after it in the batch, which a FIFO queue's order puts
    behind it.

    Args:
        welt (Welt): What the replies are made with.
        records (list[QueuedRecord]): The batch's messages.

    Returns:
        dict: The messages to deliver again, as the trigger's
            `batchItemFailures` response.
    """
    client = _new_client(welt)
    authorized = await identify(client, welt.env.slack_bot_token)
    bot = read_bot(authorized)
    if isinstance(bot, ValueError):
        raise bot

    async def answer(request: QueuedRequest, thread_ts: str) -> None:
        await bolt_listeners.answer_queued_request(
            welt=welt,
            client=client,
            request=request,
            thread_ts=thread_ts,
            team_id=authorized.team_id,
            bot=bot,
        )

    for opened, record in enumerate(records):
        if not await answer_queued_message(client, record.body, answer):
            return report_undelivered(records, opened=opened)
    return report_undelivered(records, opened=len(records))


def _new_client(welt: Welt) -> AsyncWebClient:
    """Create a Slack client, which lives no longer than its event loop."""
    client = AsyncWebClient(token=welt.env.slack_bot_token)
    client.retry_handlers.append(AsyncRateLimitErrorRetryHandler(max_retry_count=2))
    return client


@functools.lru_cache(maxsize=1)
def _get_handler(
    credentials: tuple[tuple[str, str], ...], secret_warnings: tuple[str, ...]
) -> SlackRequestHandler:
    """
    Build the request handler for one set of Slack credentials.

    Deferring the build to the first invocation (instead of import time)
    keeps the module importable without configuration; a misconfigured
    function still fails with a clear error. The handler is reused until the
    credentials change, which happens when SLACK_SECRET_ARN's secret is
    edited and its cached copy expires. Only the credentials key the cache,
    because Lambda changes other environment variables, such as
    `_X_AMZN_TRACE_ID`, on every invocation.

    Args:
        credentials (tuple[tuple[str, str], ...]): The Slack credentials in
            effect, as (name, value) pairs.
        secret_warnings (tuple[str, ...]): Boot warnings from applying the
            secret.

    Returns:
        SlackRequestHandler: The handler wrapping the configured Bolt app.
    """
    welt = _get_welt(credentials, secret_warnings)
    signing_secret = require_env(dict(credentials), "SLACK_SIGNING_SECRET")
    if isinstance(signing_secret, ValueError):
        raise signing_secret
    return SlackRequestHandler(app=create_bolt_app(welt, signing_secret))


@functools.lru_cache(maxsize=1)
def _get_welt(
    credentials: tuple[tuple[str, str], ...], secret_warnings: tuple[str, ...]
) -> Welt:
    """
    Configure Welt for one set of Slack credentials.

    Reads the configuration, sets up logging and the agent client, and
    reuses them until the credentials change (see `_get_handler`).

    Args:
        credentials (tuple[tuple[str, str], ...]): The Slack credentials in
            effect, as (name, value) pairs.
        secret_warnings (tuple[str, ...]): Boot warnings from applying the
            secret.

    Returns:
        Welt: What the replies are made with.
    """
    env = load_env(
        with_credentials(os.environ, credentials),
        log_levels=logging.getLevelNamesMapping(),
    )
    if isinstance(env, ValueError):
        raise env
    _set_up_logging(env, secret_warnings)
    return Welt(env, connect_agent(env.agent))


def _set_up_logging(env: Env, secret_warnings: tuple[str, ...]) -> None:
    """
    Have the logs written at the levels configured, and the boot warnings.

    Args:
        env (Env): The validated configuration.
        secret_warnings (tuple[str, ...]): Boot warnings from applying the
            secret.
    """
    SlackRequestHandler.clear_all_log_handlers()
    logging.basicConfig(level=env.deps_log_level)
    use_log_level(env, __name__)
    for warning in secret_warnings:
        logger.warning(warning)
    for warning in env.boot_warnings:
        logger.warning(warning)


def _slack_environ() -> tuple[dict[str, str], tuple[str, ...]]:
    """
    Apply the Slack credentials from SLACK_SECRET_ARN's secret, if it is set.

    Returns:
        tuple[dict[str, str], tuple[str, ...]]: The environment to configure
            Welt from, and the boot warnings from applying the secret.
    """
    secret_arn = find_slack_secret(os.environ)
    secret = None if secret_arn is None else fetch_slack_secret(secret_arn)
    return apply_slack_secret(os.environ, secret)


def create_bolt_app(welt: Welt, signing_secret: str) -> App:
    """
    Create and configure the sync Slack Bolt app instance for HTTP serving.

    The listener body is the same async flow Socket Mode runs; each lazy
    invocation carries one message, so it bridges with `asyncio.run` and an
    `AsyncWebClient` of its own.

    Args:
        welt (Welt): What the replies are made with.
        signing_secret (str): The Slack signing secret for request
            verification.

    Returns:
        App: The configured Slack Bolt app instance.
    """
    app = App(
        token=welt.env.slack_bot_token,
        signing_secret=signing_secret,
        before_authorize=before_authorize_http,
        process_before_response=True,
    )
    app.client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=2))

    def respond_to_new_post(context: BoltContext, payload: dict) -> None:
        asyncio.run(
            bolt_listeners.respond_to_new_post(
                welt=welt,
                context=context,
                payload=payload,
                client=_new_client(welt),
            )
        )

    def respond_to_interrupt_action(
        context: BoltContext, body: dict, payload: dict
    ) -> None:
        asyncio.run(
            bolt_listeners.respond_to_interrupt_action(
                welt=welt,
                context=context,
                body=body,
                payload=payload,
                client=_new_client(welt),
            )
        )

    app.event("message")(ack=just_ack, lazy=[respond_to_new_post])
    app.action(INTERRUPT_ACTION_PATTERN)(
        ack=just_ack, lazy=[respond_to_interrupt_action]
    )
    app.action(FORM_FIELD_ACTION_ID)(just_ack)
    return app


def just_ack(ack: Ack) -> None:
    """
    Acknowledge the incoming request immediately.

    The real work happens in the lazy listener, keeping the 3-second ack.

    Args:
        ack (Ack): The acknowledgment function provided by Slack Bolt.

    Returns:
        None
    """
    ack()
