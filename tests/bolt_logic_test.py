from __future__ import annotations

from itertools import product

from slack_bolt.context.base_context import BaseContext

from app.bolt_logic import (
    INTERRUPT_ACTION_PATTERN,
    describe_skipped_delivery,
    extract_user_id_from_context,
    is_handled_delivery,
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
