"""Welt answers a Slack post in its thread, run as a user runs it.

`main.py` is real, in a process of its own, and so are the libraries it talks
to Slack and to the agent with. Slack and the agent are fakes on this machine:
the agent always gives the same reply, and Slack answers in the shapes its
documentation gives. So this cannot tell when Slack changes; only a run
against Slack itself can.
"""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest
from aiohttp import web

MAIN = Path(__file__).parent.parent / "main.py"
TEAM = "T0AAA0001"
CHANNEL = "C0AAA0001"
PERSON = "U0AAA0001"
BOT = "U0BOT0001"
NAMES = {PERSON: "alice", BOT: "welt"}
POST = "1700000000.000100"
DELIVERY = {
    "type": "events_api",
    "envelope_id": "57d6a792-4d35-4d0b-b6aa-3361493e1caf",
    "accepts_response_payload": False,
    "payload": {
        "type": "event_callback",
        "team_id": TEAM,
        "api_app_id": "A0AAA0001",
        "event_id": "Ev0AAA0001",
        "event_time": 1700000000,
        "event": {
            "type": "message",
            "channel": CHANNEL,
            "channel_type": "channel",
            "user": PERSON,
            "text": f"<@{BOT}> What time is it?",
            "ts": POST,
        },
    },
}
# Where the agent is told to be: at a URL, at one whose requests are signed, and
# on AgentCore Runtime, which boto3 is pointed at this machine for.
AT_URL = {"AGENT_URL": "{url}"}
AT_SIGNED_URL = {
    "AGENT_URL": "{url}",
    "AGENT_SIGV4_SERVICE": "lambda",
    "AGENT_SIGV4_REGION": "us-east-1",
    "AWS_ACCESS_KEY_ID": "test",
    "AWS_SECRET_ACCESS_KEY": "test",
}
ON_RUNTIME = {
    "AGENT_ARN": "arn:aws:bedrock-agentcore:us-east-1:123456789012:runtime/welt",
    "AWS_ACCESS_KEY_ID": "test",
    "AWS_SECRET_ACCESS_KEY": "test",
    "AWS_ENDPOINT_URL": "{url}",
}
AGENT_EVENTS = [
    {"type": "RUN_STARTED", "threadId": "t", "runId": "r"},
    {"type": "TEXT_MESSAGE_START", "messageId": "m", "role": "assistant"},
    {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": "It is "},
    {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": "**noon**"},
    {"type": "TEXT_MESSAGE_CONTENT", "messageId": "m", "delta": "."},
    {"type": "TEXT_MESSAGE_END", "messageId": "m"},
    {"type": "RUN_FINISHED", "threadId": "t", "runId": "r"},
]


@dataclass
class Message:
    """A streamed message, as Slack shows it."""

    channel: str
    thread_ts: str
    text: str = ""
    streaming: bool = True


class FakeSlack:
    """Slack with one post, which mentions the bot."""

    def __init__(self) -> None:
        self.messages: dict[str, Message] = {}
        # Set when the bot takes its reaction off the post, the last thing it
        # does for it.
        self.answered = asyncio.Event()

    async def call(self, request: web.Request) -> web.Response:
        """Answer a call to the Web API."""
        answer: dict[str, object] = {"ok": True}
        match request.match_info["method"]:
            case "apps.connections.open":
                answer["url"] = f"ws://{request.host}/socket"
            case "auth.test":
                answer |= {"team_id": TEAM, "user_id": BOT, "bot_id": "B0BOT0001"}
            case "users.info":
                user = request.query["user"]
                profile = {"display_name": NAMES[user]}
                answer["user"] = {"id": user, "profile": profile}
            case "reactions.add":
                pass
            case "reactions.remove":
                self.answered.set()
            case "chat.startStream" | "chat.appendStream" | "chat.stopStream" as method:
                args = await request.json()
                ts = args.get("ts", f"170000000{len(self.messages) + 1}.000100")
                if method == "chat.startStream":
                    self.messages[ts] = Message(args["channel"], args["thread_ts"])
                message = self.messages[ts]
                message.text += "".join(c["text"] for c in args.get("chunks", []))
                message.streaming = method != "chat.stopStream"
                answer |= {"channel": message.channel, "ts": ts}
            case _:
                answer = {"ok": False, "error": "unknown_method"}
        return web.json_response(answer, headers={"x-oauth-scopes": "chat:write"})

    async def connect(self, request: web.Request) -> web.WebSocketResponse:
        """Deliver the post over Socket Mode, and read until the bot hangs up."""
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        await socket.send_json({"type": "hello", "num_connections": 1})
        await socket.send_json(DELIVERY)
        async for _ in socket:
            pass
        return socket


async def reply(_: web.Request) -> web.Response:
    """Answer as the agent, which streams its reply as AG-UI events."""
    lines = "".join(f"data: {json.dumps(event)}\n\n" for event in AGENT_EVENTS)
    return web.Response(text=lines, content_type="text/event-stream")


async def run_until_answered(
    slack: FakeSlack, agent: dict[str, str], folder: Path
) -> int:
    """Run `main.py`, stop it once the post is answered, and give its exit code."""
    app = web.Application()
    app.router.add_route("*", "/api/{method}", slack.call)
    app.router.add_get("/socket", slack.connect)
    app.router.add_post("/invocations", reply)
    app.router.add_post("/runtimes/{arn}/invocations", reply)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        url = f"http://127.0.0.1:{runner.addresses[0][1]}"
        # The process gets these settings only, so that no credentials or
        # proxies of whoever runs the test reach it.
        env = {
            "HOME": str(folder),
            "SLACK_API_URL": f"{url}/api/",
            "SLACK_APP_TOKEN": "xapp-test",
            "SLACK_BOT_TOKEN": "xoxb-test",
            # Small enough for the reply to take all three streaming calls.
            "SLACK_STREAM_BUFFER_SIZE": "5",
            **{name: value.format(url=url) for name, value in agent.items()},
        }
        process = await asyncio.create_subprocess_exec(
            sys.executable, MAIN, cwd=folder, env=env
        )
        try:
            async with asyncio.timeout(60):
                await slack.answered.wait()
                process.terminate()
                return await process.wait()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
    finally:
        await runner.cleanup()


@pytest.mark.parametrize("agent", [AT_URL, AT_SIGNED_URL, ON_RUNTIME])
def test_a_post_is_answered_in_its_thread(agent: dict[str, str], tmp_path: Path):
    slack = FakeSlack()
    assert asyncio.run(run_until_answered(slack, agent, tmp_path)) == 0
    assert [*slack.messages.values()] == [
        Message(CHANNEL, POST, "It is **noon**.", streaming=False)
    ]
