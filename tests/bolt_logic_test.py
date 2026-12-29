from __future__ import annotations

from itertools import product

import pytest
from slack_bolt.authorization import AuthorizeResult
from slack_bolt.context.base_context import BaseContext

from app.bolt_logic import (
    INTERRUPT_ACTION_PATTERN,
    bot_scopes_of,
    describe_skipped_delivery,
    extract_user_id_from_context,
    is_handled_delivery,
    read_place_and_person,
    should_skip_event,
)

EVENT = {"type": "event_callback", "event": {"type": "message"}}
# Every other body: no event, an empty one, and what is no event delivery.
NOT_EVENTS = (
    {"type": "event_callback", "event": {}},
    {"type": "event_callback"},
    {"type": "block_actions", "event": {"type": "message"}},
    {},
)
TYPES = ("message", "reaction_added", "app_mention", None)
SUBTYPES = (
    "message_changed",
    "message_deleted",
    "message_replied",
    "file_share",
    "bot_message",
    None,
)


def test_only_welts_own_buttons_answer_a_question():
    for before, prefix, after in product(
        ("", "x_", "\n", " "), ("welt_interrupt_", "welt_form_field", ""), ("", "0")
    ):
        ours = not before and prefix == "welt_interrupt_"
        found = INTERRUPT_ACTION_PATTERN.search(before + prefix + after)
        assert (found is not None) == ours


def test_only_the_edit_or_deletion_of_a_message_is_skipped():
    for body, kind, subtype in product((EVENT, *NOT_EVENTS), TYPES, SUBTYPES):
        payload = {"type": kind, "subtype": subtype, "text": "message_changed"}
        expected = (body, kind) == (EVENT, "message") and subtype in SUBTYPES[:2]
        assert should_skip_event(body, payload) == expected


def test_a_delivery_is_skipped_when_handled_or_an_edit_and_says_which():
    retries: list[tuple[dict[str, list[str]], bool]] = [
        ({}, False),
        ({"content-type": ["application/json"]}, False),
        ({"x-slack-retry-num": ["1"]}, True),
        ({"x-slack-retry-num": ["1"], "x-slack-retry-reason": ["http_timeout"]}, True),
        # The delivery before never got to the listeners.
        ({"x-slack-retry-num": ["1"], "x-slack-retry-reason": ["http_error"]}, False),
    ]
    for (headers, handled), subtype in product(retries, SUBTYPES):
        skipped = describe_skipped_delivery(
            headers, EVENT, {"type": "message", "subtype": subtype}
        )
        if handled:
            assert skipped == "this retried delivery"
        elif subtype in SUBTYPES[:2]:
            assert skipped == f"this message event (subtype: {subtype})"
        else:
            assert skipped is None


def test_the_user_is_the_actor_when_slack_names_one():
    for actor, user in product(("U_ACTOR", None), ("U_USER", None)):
        named = [each for each in (actor, user) if each is not None]
        context = BaseContext(actor_user_id=actor, user_id=user)
        assert extract_user_id_from_context(context) == next(iter(named), None)


def test_a_place_and_a_person_are_read_together_or_the_missing_one_is_named():
    for channel, actor, user in product(
        ("C1", None), ("U_ACTOR", None), ("U_USER", None)
    ):
        context = BaseContext(channel_id=channel, actor_user_id=actor, user_id=user)
        if channel is None:
            with pytest.raises(ValueError, match="channel_id"):
                read_place_and_person(context)
        elif actor is None and user is None:
            with pytest.raises(ValueError, match="User ID"):
                read_place_and_person(context)
        else:
            place, person = read_place_and_person(context)
            assert place == channel
            assert person in {actor, user} - {None}


def test_the_scopes_are_those_the_request_was_authorized_with():
    assert bot_scopes_of(BaseContext()) is None
    for scopes in (None, [], ["files:read"], ["chat:write", "files:read"]):
        authorized = AuthorizeResult(
            enterprise_id=None, team_id="T1", bot_scopes=scopes, user_scopes=["admin"]
        )
        assert bot_scopes_of(BaseContext(authorize_result=authorized)) == scopes


# Slack's reasons for delivering an event again, and whether the delivery
# before may have been handled.
RETRY_REASONS = {
    "http_timeout": True,
    "unknown_error": True,
    "http_error": False,
    "connection_failed": False,
    "ssl_error": False,
    "too_many_redirects": False,
    # Socket Mode's, and none at all.
    "timeout": True,
    None: True,
}


def test_a_delivery_is_handled_when_the_one_before_it_may_have_been():
    for number, (reason, handled) in product(
        (None, "0", "1", "2", "3"), RETRY_REASONS.items()
    ):
        headers = {
            name: [value]
            for name, value in (
                ("x-slack-retry-num", number),
                ("x-slack-retry-reason", reason),
            )
            if value is not None
        }
        retried = number not in (None, "0")

        assert is_handled_delivery(headers) == (retried and handled), headers
