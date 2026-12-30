"""Welt on Lambda takes a post from Slack, and from nobody else.

The function's URL is open to the internet, so the signature is all that tells
Slack from others. `lambda_function.py` is real, in a process of its own, and
so are Bolt and boto3. Slack and Lambda are fakes on this machine: Slack knows
the bot, and Lambda counts what it is asked to run.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import sys
import time
from pathlib import Path

import pytest
from aiohttp import web

ROOT = Path(__file__).parent.parent
SLACK_KEY = "slack-key"
BODY = json.dumps(
    {
        "type": "event_callback",
        "team_id": "T0AAA0001",
        "api_app_id": "A0AAA0001",
        "event_id": "Ev0AAA0001",
        "event_time": 1700000000,
        "event": {
            "type": "message",
            "channel": "D0AAA0001",
            "channel_type": "im",
            "user": "U0AAA0001",
            "text": "What time is it?",
            "ts": "1700000000.000100",
        },
    }
)
# Runs the function as Lambda does, with the event on stdin.
INVOKE = """
import json, sys, types
from lambda_function import lambda_handler
context = types.SimpleNamespace(
    function_name="welt",
    invoked_function_arn="arn:aws:lambda:us-east-1:123456789012:function:welt",
    aws_request_id="request-1",
    log_stream_name="stream-1",
)
print(lambda_handler(json.load(sys.stdin), context)["statusCode"])
"""


def signed_with(key: str) -> dict[str, object]:
    """Give the post as a Function URL hands it over, signed with a key."""
    sent = str(int(time.time()))
    signature = hmac.new(key.encode(), f"v0:{sent}:{BODY}".encode(), hashlib.sha256)
    return {
        "version": "2.0",
        "requestContext": {"http": {"method": "POST", "path": "/"}},
        "headers": {
            "content-type": "application/json",
            "x-slack-request-timestamp": sent,
            "x-slack-signature": f"v0={signature.hexdigest()}",
        },
        "body": BODY,
        "isBase64Encoded": False,
    }


async def know_the_bot(_: web.Request) -> web.Response:
    """Answer `auth.test` as Slack does for the bot's token."""
    return web.json_response(
        {"ok": True, "team_id": "T0AAA0001", "user_id": "U0BOT0001", "bot_id": "B0"}
    )


async def deliver(post: dict[str, object], folder: Path) -> tuple[str, int]:
    """Give the status the post is answered with, and how many runs it starts."""
    runs: list[bytes] = []

    async def start_run(request: web.Request) -> web.Response:
        runs.append(await request.read())
        return web.Response(status=202)

    app = web.Application()
    app.router.add_post("/api/auth.test", know_the_bot)
    app.router.add_post("/2015-03-31/functions/{function}/invocations", start_run)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        # The process gets these settings only, so that no credentials or
        # proxies of whoever runs the test reach it.
        env = {
            "HOME": str(folder),
            "PYTHONPATH": str(ROOT),
            "AWS_ACCESS_KEY_ID": "test",
            "AWS_SECRET_ACCESS_KEY": "test",
            "AWS_DEFAULT_REGION": "us-east-1",
            "AWS_ENDPOINT_URL": url,
            "SLACK_API_URL": f"{url}/api/",
            "SLACK_BOT_TOKEN": "xoxb-test",
            "SLACK_SIGNING_SECRET": SLACK_KEY,
            "AGENT_URL": url,
        }
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            INVOKE,
            cwd=folder,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(60):
                out, _ = await process.communicate(json.dumps(post).encode())
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        return out.decode().strip(), len(runs)
    finally:
        await runner.cleanup()


@pytest.mark.parametrize(
    ("key", "answer"), [(SLACK_KEY, ("200", 1)), ("another-key", ("401", 0))]
)
def test_only_a_post_signed_by_slack_is_taken(
    key: str, answer: tuple[str, int], tmp_path: Path
):
    assert asyncio.run(deliver(signed_with(key), tmp_path)) == answer
