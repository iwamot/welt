"""What a reply from the agent on this machine leaves when a request to it fails.

`answer_in_thread` runs as it does for a post, with Welt set up with neither
AGENT_ARN nor AGENT_URL, so it sends the turn to the agent the AgentCore SDK
serves locally. That agent is a real HTTP server in the test's own process,
the server of `http_agent_failures_test`, and Slack is the fake of
`reply_failures_test`. Each run fails one request to the agent where it is
sent, one answer of the agent, which may break its reply off or go quiet in
the middle of it, or one append to the reply in Slack, which stops the reply
while the agent's reply is still being read; it fails it at every position
and in every way it can fail, and then each call that failure brings about,
such as the turn sent again.

Whatever fails, every connection to the agent is closed. What Slack's
failures leave in the thread is `reply_failures_test`'s to check. For the
agent's own, the thread ends with the whole reply, or with the part that
arrived followed by one note: the agent went quiet, was busy, or could not
be reached, or the reply failed. A reply the agent broke off is never taken
for a whole one. One failure before anything arrived is sent again unless no
other try can avoid it, so it leaves the whole reply; one that goes on past
every resend ends the reply on the note for it.
"""

from __future__ import annotations

import http.client
from collections.abc import Mapping

import aiohttp
import pytest
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT
from footfault import Failure, Patch, Result, check, run
from slack_sdk.errors import SlackApiError

from app import agent_service
from app.bolt_listeners import AGENT_BUSY_TEXT, AGENT_UNREACHABLE_TEXT, answer_in_thread
from app.env import load_env
from tests.http_agent_failures_test import (
    BROKEN,
    BUSY,
    CONFLICT,
    FORBIDDEN,
    MISSING,
    Agent,
    CutOff,
    Ended,
    Stalled,
    failed,
    serve,
)
from tests.reply_failures_test import (
    ANY_SLACK_CALL,
    BOT,
    CHANNEL,
    NOTES,
    PERSON,
    POST,
    SCENARIOS,
    TEAM,
    FakeSlack,
    just_started,
    sse,
)

SLACK_FAILURES = (SlackApiError, aiohttp.ClientError, TimeoutError)
# How a request fails where it is sent: no agent is running, or the
# connection drops.
NOT_RUNNING = Failure(ConnectionRefusedError("connection refused"))
RESET = Failure(ConnectionResetError("connection reset by peer"))
# How long the agent may say nothing before Welt gives up on it, cut short
# so that a quiet agent is waited for briefly.
SILENCE_SECONDS = 0.5
# The note a reply ends on when the failure it last met is one of these; any
# other ends it on REPLY_FAILURE_TEXT.
ENDING_NOTES: dict[Failure, str] = {
    NOT_RUNNING: AGENT_UNREACHABLE_TEXT,
    FORBIDDEN: AGENT_UNREACHABLE_TEXT,
    MISSING: AGENT_UNREACHABLE_TEXT,
    BUSY: AGENT_BUSY_TEXT,
    CONFLICT: AGENT_BUSY_TEXT,
}


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_a_failed_request_to_the_local_agent_leaves_the_reply_or_a_note(
    scenario: str, monkeypatch: pytest.MonkeyPatch
):
    # A comment after each event, as a server sends to keep a quiet stream
    # alive, makes the reply longer than one read of it, so a reply that
    # stops leaves some of it unread.
    lines = [
        line
        for event in sse(*SCENARIOS[scenario])
        for line in (event, b": " + b" " * 16384 + b"\n")
    ]
    agent = Agent(lines)
    server = serve(agent)
    # The agent listens where the test's server does, not on the port a
    # developer's own agent may be using.
    monkeypatch.setattr(agent_service, "LOCAL_AGENT_HOST", "127.0.0.1")
    monkeypatch.setattr(agent_service, "LOCAL_AGENT_PORT", server.server_port)
    monkeypatch.setattr(agent_service, "_http_client", None)
    monkeypatch.setattr(agent_service, "LOCAL_AGENT_TIMEOUT", SILENCE_SECONDS)
    env = load_env(
        {
            "SLACK_BOT_TOKEN": "xoxb-test",
            # Every append reaches Slack on its own, so a reply broken off
            # midway has shown its part.
            "SLACK_STREAM_BUFFER_SIZE": "1",
        }
    )
    slack = FakeSlack()
    connections: list[http.client.HTTPConnection] = []
    request = http.client.HTTPConnection.request

    def sent(
        connection: http.client.HTTPConnection,
        method: str,
        url: str,
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        connections.append(connection)
        request(connection, method, url, body=body, headers=headers or {})

    async def read_replies() -> list[dict]:
        replies = await slack.conversations_replies(channel=CHANNEL, ts=POST)
        messages = replies["messages"]
        assert isinstance(messages, list)
        return messages

    async def answer() -> int:
        try:
            await answer_in_thread(
                env=env,
                client=slack,
                channel_id=CHANNEL,
                team_id=TEAM,
                bot_user_id=BOT,
                bot_token=env.slack_bot_token,
                bot_scopes=[],
                recipient_user_id=PERSON,
                runtime_user_id=PERSON,
                reply_thread_ts=POST,
                waiting_ts=POST,
                read_replies=read_replies,
            )
        except SLACK_FAILURES:
            # The note could not be posted either.
            pass
        return sum(connection.sock is not None for connection in connections)

    cut = len(lines) // 2
    quiet = Failure(Stalled(lines[:cut], SILENCE_SECONDS * 2), label="quiet midway")
    ending_notes = {**ENDING_NOTES, quiet: TIMEOUT_TEXT}
    # A reply broken off before anything in it fails as a broken connection,
    # which another try may get past, not as a reply that ended early.
    cut_before = Failure(CutOff([]), label="cut before anything")
    patches = [
        Patch(slack.chat_appendStream, failures=ANY_SLACK_CALL),
        Patch(
            http.client.HTTPConnection.request,
            fake=sent,
            failures=[NOT_RUNNING, RESET],
        ),
        Patch(
            agent.respond,
            failures=[
                BUSY,
                CONFLICT,
                FORBIDDEN,
                MISSING,
                BROKEN,
                cut_before,
                Failure(CutOff(lines[:cut]), label="cut midway"),
                Failure(Ended(lines[:cut]), label="ended midway"),
                quiet,
            ],
        ),
    ]
    try:
        runs = run(answer, patches, reset=[slack, connections, just_started])
        happy = next(runs)
        whole = slack.text()
        assert happy.return_value == 0
        assert whole
        assert not any(note in whole for note in NOTES)

        def slack_failed(result: Result) -> bool:
            """Whether a call to Slack failed, which leaves the thread to
            `reply_failures_test`."""
            return any(failure in ANY_SLACK_CALL for failure in failed(result))

        def notes_in_thread() -> list[str]:
            text = slack.text()
            return [note for note in NOTES if note in text]

        def every_connection_to_the_agent_is_closed(result: Result) -> None:
            assert result.return_value == 0

        def a_failure_of_the_agent_leaves_no_message_open(result: Result) -> None:
            if not slack_failed(result):
                assert not slack.open

        def a_failure_of_the_agent_leaves_no_reaction_on(result: Result) -> None:
            if not slack_failed(result):
                assert not slack.reacted

        def an_agent_that_never_answered_leaves_a_note(
            result: Result,
        ) -> None:
            if not slack_failed(result) and all(
                call.failure for call in result.calls(to=agent.respond)
            ):
                assert notes_in_thread(), slack.text()

        def a_reply_without_a_note_is_the_whole_reply(result: Result) -> None:
            if not slack_failed(result) and not notes_in_thread():
                text = slack.text()
                assert text == whole, text

        def a_reply_that_is_not_whole_holds_one_note_once(result: Result) -> None:
            if not slack_failed(result):
                notes = notes_in_thread()
                if notes:
                    text = slack.text()
                    assert len(notes) == 1, text
                    [note] = notes
                    assert text.count(note) == 1, text

        def the_note_says_what_ended_the_reply(result: Result) -> None:
            if not slack_failed(result):
                notes = notes_in_thread()
                if len(notes) == 1:
                    # The last failure met is the one that ended the reply.
                    [note] = notes
                    expected = ending_notes.get(failed(result)[-1], REPLY_FAILURE_TEXT)
                    assert note == expected, slack.text()

        def the_note_follows_the_part_that_arrived(result: Result) -> None:
            if not slack_failed(result):
                notes = notes_in_thread()
                if len(notes) == 1:
                    [note] = notes
                    text = slack.text()
                    arrived = text.replace(f"\n\n{note}", "").replace(note, "")
                    assert whole.startswith(arrived), text

        def one_failure_another_try_may_get_past_is_sent_again_and_something_arrives(
            result: Result,
        ) -> None:
            if not slack_failed(result):
                failures = failed(result)
                if len(failures) == 1 and failures[0] in (BROKEN, RESET, cut_before):
                    text = arrived = slack.text()
                    for note in notes_in_thread():
                        arrived = arrived.replace(f"\n\n{note}", "").replace(note, "")
                    assert arrived, text

        check(
            runs,
            every_connection_to_the_agent_is_closed,
            a_failure_of_the_agent_leaves_no_message_open,
            a_failure_of_the_agent_leaves_no_reaction_on,
            an_agent_that_never_answered_leaves_a_note,
            a_reply_without_a_note_is_the_whole_reply,
            a_reply_that_is_not_whole_holds_one_note_once,
            the_note_says_what_ended_the_reply,
            the_note_follows_the_part_that_arrived,
            one_failure_another_try_may_get_past_is_sent_again_and_something_arrives,
        )
    finally:
        server.shutdown()
        server.server_close()
