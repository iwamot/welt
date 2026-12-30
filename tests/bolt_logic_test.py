from __future__ import annotations

import pytest
from slack_bolt.authorization import AuthorizeResult

from app.bolt_logic import (
    INTERRUPT_ACTION_PATTERN,
    Bot,
    Post,
    Thread,
    acting_user,
    describe_skipped_delivery,
    is_handled_delivery,
    is_to_be_answered,
    log_suffix,
    read_bot,
    read_post,
    should_skip_event,
    thread_at,
)

EVENT = {"type": "event_callback", "event": {"type": "message"}}
XOXB = "xoxb-1"


@pytest.mark.parametrize(
    ("action_id", "ours"),
    [
        ("welt_interrupt_0", True),
        ("welt_interrupt_", True),
        ("welt_form_field", False),
        ("x_welt_interrupt_0", False),
        (" welt_interrupt_0", False),
        ("\nwelt_interrupt_0", False),
        ("0", False),
        ("", False),
    ],
)
def test_interrupt_action_pattern(action_id: str, ours: bool):
    assert (INTERRUPT_ACTION_PATTERN.search(action_id) is not None) is ours


@pytest.mark.parametrize(
    ("body", "payload", "expected"),
    [
        (EVENT, {"type": "message", "subtype": "message_changed"}, True),
        (EVENT, {"type": "message", "subtype": "message_deleted"}, True),
        (EVENT, {"type": "message", "subtype": "message_replied"}, False),
        (EVENT, {"type": "message", "subtype": "file_share"}, False),
        (EVENT, {"type": "message", "subtype": "bot_message"}, False),
        (EVENT, {"type": "message", "text": "message_changed"}, False),
        (EVENT, {"type": "message", "subtype": ["message_changed"]}, False),
        (EVENT, {"type": "reaction_added", "subtype": "message_changed"}, False),
        (EVENT, {"subtype": "message_changed"}, False),
        (EVENT, {}, False),
        # What is no delivery of an event.
        (
            {"type": "event_callback", "event": {}},
            {"type": "message", "subtype": "message_changed"},
            False,
        ),
        (
            {"type": "event_callback"},
            {"type": "message", "subtype": "message_changed"},
            False,
        ),
        (
            {"type": "block_actions", "event": {"type": "message"}},
            {"type": "message", "subtype": "message_changed"},
            False,
        ),
        ({}, {"type": "message", "subtype": "message_changed"}, False),
    ],
)
def test_should_skip_event(body: dict, payload: dict, expected: bool):
    assert should_skip_event(body, payload) is expected


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({}, False),
        ({"content-type": ["application/json"]}, False),
        ({"x-slack-retry-num": ["0"]}, False),
        ({"x-slack-retry-num": ["1"]}, True),
        ({"x-slack-retry-num": ["3"]}, True),
        ({"x-slack-retry-reason": ["http_timeout"]}, False),
        # The delivery before may have been handled.
        ({"x-slack-retry-num": ["1"], "x-slack-retry-reason": ["http_timeout"]}, True),
        ({"x-slack-retry-num": ["1"], "x-slack-retry-reason": ["unknown_error"]}, True),
        # Socket Mode's reason.
        ({"x-slack-retry-num": ["1"], "x-slack-retry-reason": ["timeout"]}, True),
        ({"x-slack-retry-num": ["1"], "x-slack-retry-reason": []}, True),
        # The delivery before never got to the listeners.
        ({"x-slack-retry-num": ["1"], "x-slack-retry-reason": ["http_error"]}, False),
        ({"x-slack-retry-num": ["2"], "x-slack-retry-reason": ["ssl_error"]}, False),
        (
            {"x-slack-retry-num": ["1"], "x-slack-retry-reason": ["connection_failed"]},
            False,
        ),
        (
            {
                "x-slack-retry-num": ["1"],
                "x-slack-retry-reason": ["too_many_redirects"],
            },
            False,
        ),
    ],
)
def test_is_handled_delivery(headers: dict[str, list[str]], expected: bool):
    assert is_handled_delivery(headers) is expected


@pytest.mark.parametrize(
    ("headers", "payload", "expected"),
    [
        ({}, {"type": "message"}, None),
        (
            {},
            {"type": "message", "subtype": "message_changed"},
            "this message event (subtype: message_changed)",
        ),
        (
            {},
            {"type": "message", "subtype": "message_deleted"},
            "this message event (subtype: message_deleted)",
        ),
        ({"x-slack-retry-num": ["1"]}, {"type": "message"}, "this retried delivery"),
        (
            {"x-slack-retry-num": ["1"]},
            {"type": "message", "subtype": "message_changed"},
            "this retried delivery",
        ),
        (
            {"x-slack-retry-num": ["1"], "x-slack-retry-reason": ["http_error"]},
            {"type": "message"},
            None,
        ),
    ],
)
def test_describe_skipped_delivery(
    headers: dict[str, list[str]], payload: dict, expected: str | None
):
    assert describe_skipped_delivery(headers, EVENT, payload) == expected


@pytest.mark.parametrize(
    ("actor_user_id", "user_id", "expected"),
    [
        ("U_ACTOR", "U_USER", "U_ACTOR"),
        ("U_ACTOR", None, "U_ACTOR"),
        (None, "U_USER", "U_USER"),
        ("", "U_USER", "U_USER"),
        (None, None, None),
        ("", "", None),
    ],
)
def test_acting_user(
    actor_user_id: str | None, user_id: str | None, expected: str | None
):
    assert acting_user(actor_user_id=actor_user_id, user_id=user_id) == expected


@pytest.mark.parametrize(
    ("payload", "user_id", "expected"),
    [
        # A post outside a thread starts one.
        ({"channel": "C1", "ts": "1.2"}, "U1", Post("C1", "1.2", "1.2", "U1")),
        (
            {"channel": "C1", "ts": "1.2", "thread_ts": "1.0"},
            "U1",
            Post("C1", "1.2", "1.0", "U1"),
        ),
        # Nobody made it.
        ({"channel": "C1", "ts": "1.2"}, None, None),
        # It does not say where it was made.
        ({"ts": "1.2"}, "U1", None),
        ({"channel": "C1"}, "U1", None),
        ({"channel": "C1", "thread_ts": "1.0"}, "U1", None),
        ({}, "U1", None),
        ({"channel": 7, "ts": "1.2"}, "U1", None),
        ({"channel": ["C1"], "ts": "1.2"}, "U1", None),
        ({"channel": "C1", "ts": 1.2}, "U1", None),
        ({"channel": "C1", "ts": []}, "U1", None),
    ],
)
def test_read_post(payload: dict, user_id: str | None, expected: Post | None):
    assert read_post(payload, user_id=user_id) == expected


@pytest.mark.parametrize(
    ("team_id", "channel_id", "ts", "expected"),
    [
        (
            "T1",
            "C1",
            "1.2",
            Thread("T1", "C1", "1.2", "slack_T1_C1_1-2__________________"),
        ),
        # Each of these is another conversation.
        (
            "T2",
            "C1",
            "1.2",
            Thread("T2", "C1", "1.2", "slack_T2_C1_1-2__________________"),
        ),
        (
            "T1",
            "D1",
            "1.2",
            Thread("T1", "D1", "1.2", "slack_T1_D1_1-2__________________"),
        ),
        (
            "T1",
            "C1",
            "1.3",
            Thread("T1", "C1", "1.3", "slack_T1_C1_1-3__________________"),
        ),
        (
            None,
            "C1",
            "1.2",
            Thread(None, "C1", "1.2", "slack_-_C1_1-2___________________"),
        ),
    ],
)
def test_thread_at(team_id: str | None, channel_id: str, ts: str, expected: Thread):
    assert thread_at(team_id=team_id, channel_id=channel_id, ts=ts) == expected


@pytest.mark.parametrize(
    ("thread", "expected"),
    [
        (Thread("T1", "C1", "1.2", "slack_T1_C1_1-2"), " (session: slack_T1_C1_1-2)"),
        (Thread(None, "D1", "1.3", "slack_-_D1_1-3"), " (session: slack_-_D1_1-3)"),
    ],
)
def test_log_suffix(thread: Thread, expected: str):
    assert log_suffix(thread) == expected


@pytest.mark.parametrize(
    ("authorized", "expected"),
    [
        (
            AuthorizeResult(
                enterprise_id=None,
                team_id="T1",
                bot_user_id="U_BOT",
                bot_token=XOXB,
                bot_scopes=["files:read"],
                user_scopes=["admin"],
            ),
            Bot(user_id="U_BOT", token=XOXB, scopes=["files:read"]),
        ),
        (
            AuthorizeResult(
                enterprise_id=None,
                team_id="T1",
                bot_user_id="U_BOT",
                bot_token=XOXB,
                bot_scopes=[],
            ),
            Bot(user_id="U_BOT", token=XOXB, scopes=[]),
        ),
        # Slack does not say what the token may do.
        (
            AuthorizeResult(
                enterprise_id=None,
                team_id="T1",
                bot_user_id="U_BOT",
                bot_token=XOXB,
            ),
            Bot(user_id="U_BOT", token=XOXB, scopes=None),
        ),
    ],
)
def test_read_bot(authorized: AuthorizeResult, expected: Bot):
    assert read_bot(authorized) == expected


@pytest.mark.parametrize(
    "authorized",
    [
        None,
        AuthorizeResult(enterprise_id=None, team_id="T1"),
        AuthorizeResult(enterprise_id=None, team_id="T1", bot_user_id="U_BOT"),
        AuthorizeResult(enterprise_id=None, team_id="T1", bot_token=XOXB),
        AuthorizeResult(
            enterprise_id=None, team_id="T1", bot_user_id="", bot_token=XOXB
        ),
        AuthorizeResult(
            enterprise_id=None, team_id="T1", bot_user_id="U_BOT", bot_token=""
        ),
    ],
)
def test_read_bot_without_a_bot_or_its_token(authorized: AuthorizeResult | None):
    refused = read_bot(authorized)

    assert isinstance(refused, ValueError)
    assert str(refused) == "Slack did not say which bot Welt is"


@pytest.mark.parametrize(
    ("bot", "expected"),
    [
        (
            Bot(user_id="U_BOT", token=XOXB, scopes=None),
            "Bot(user_id='U_BOT', scopes=None)",
        ),
    ],
)
def test_the_token_of_a_bot_is_not_shown(bot: Bot, expected: str):
    assert repr(bot) == expected


@pytest.mark.parametrize(
    ("told", "expected"),
    [
        (True, True),
        (False, False),
        (RuntimeError("broke"), False),
        (TimeoutError(), False),
    ],
)
def test_is_to_be_answered(told: bool | Exception, expected: bool):
    assert is_to_be_answered(told) is expected
