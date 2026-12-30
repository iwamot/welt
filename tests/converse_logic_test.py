from __future__ import annotations

import pytest
from cobito import FileToFetch

from app.converse_logic import (
    ContentBlock,
    Message,
    ThreadSpan,
    _file_blocks_of,
    _reply_to_message,
    _seconds,
    _unique_document_name,
    _uniquely_named,
    _with_unique_document_names,
    build_document_block,
    build_file_block,
    build_image_block,
    build_messages,
    build_video_block,
    cut_to_run,
    drop_trailing_bot_replies,
    end_before_answer,
    find_span,
    is_document_block,
    read_span,
    sanitize_document_name,
)

WELT = "U0WELT"
NAMES = {"U0AAA": "iwamot", "U0CI": "CI", "U0WELT": "Welt", "U0BBB": "taro"}
BUTTON = {"type": "actions", "elements": [{"type": "button"}]}

IMAGE: ContentBlock = {"image": {"format": "png", "source": {"bytes": "IMG"}}}
VIDEO: ContentBlock = {"video": {"format": "mp4", "source": {"bytes": "VID"}}}
REPORT: ContentBlock = {
    "document": {"format": "pdf", "name": "report", "source": {"bytes": "PDF"}}
}
TABLE: ContentBlock = {
    "document": {"format": "csv", "name": "table", "source": {"bytes": "CSV"}}
}
FETCHED: dict[str, ContentBlock] = {
    "F_IMG": IMAGE,
    "F_VID": VIDEO,
    "F_PDF": REPORT,
    "F_CSV": TABLE,
}


def _rich_text(*elements: dict) -> dict:
    return {"type": "rich_text", "elements": list(elements)}


def _section(*elements: dict) -> dict:
    return {"type": "rich_text_section", "elements": list(elements)}


def _typed(text: str) -> dict:
    return _rich_text(_section({"type": "text", "text": text}))


def _document(name: str, data: str = "PDF") -> ContentBlock:
    return {"document": {"format": "pdf", "name": name, "source": {"bytes": data}}}


@pytest.mark.parametrize(
    ("replies", "expected"),
    [
        ([], []),
        # A thread keeps its order and says who spoke.
        (
            [
                {"user": "U0AAA", "text": "hi"},
                {"user": WELT, "text": "hello there"},
                {"user": "U0CI", "bot_id": "B_CI", "text": "Build failed"},
                {"user": "U0NEW", "text": "thanks"},
            ],
            [
                {"role": "user", "content": [{"text": "@iwamot: hi"}]},
                {"role": "assistant", "content": [{"text": "hello there"}]},
                {"role": "user", "content": [{"text": "@CI: Build failed"}]},
                {"role": "user", "content": [{"text": "@U0NEW: thanks"}]},
            ],
        ),
        # A thread that opens with a mention alone starts with a user too.
        (
            [
                {"user": "U0AAA", "text": "<@U0WELT>"},
                {"user": WELT, "text": "how can I help?"},
            ],
            [
                {"role": "user", "content": [{"text": "@iwamot: @Welt"}]},
                {"role": "assistant", "content": [{"text": "how can I help?"}]},
            ],
        ),
        # What opens the answer to a request from outside Slack is not Welt's
        # words, and the request itself is nobody's.
        (
            [
                {
                    "user": WELT,
                    "text": "**Open issues**",
                    "metadata": {"event_type": "cobito_opening", "event_payload": {}},
                },
                {"text": "Sum them up."},
            ],
            [
                {"role": "user", "content": [{"text": "**Open issues**"}]},
                {"role": "user", "content": [{"text": "Sum them up."}]},
            ],
        ),
        # A post of Welt's that says nothing is skipped.
        (
            [
                {"user": "U0AAA", "text": "question"},
                {"user": WELT, "text": "   "},
                {"user": "U0AAA", "text": "still there?"},
            ],
            [
                {"role": "user", "content": [{"text": "@iwamot: question"}]},
                {"role": "user", "content": [{"text": "@iwamot: still there?"}]},
            ],
        ),
        # Converse takes no two documents under one name.
        (
            [
                {"user": "U0AAA", "text": "first", "files": [{"id": "F_PDF"}]},
                {"user": "U0AAA", "text": "again", "files": [{"id": "F_PDF"}]},
            ],
            [
                {"role": "user", "content": [REPORT, {"text": "@iwamot: first"}]},
                {
                    "role": "user",
                    "content": [_document("report (2)"), {"text": "@iwamot: again"}],
                },
            ],
        ),
    ],
)
def test_build_messages(replies: list[dict], expected: list[Message]):
    assert (
        build_messages(
            replies,
            bot_user_id=WELT,
            file_blocks_by_id=FETCHED,
            display_names=NAMES,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("replies", "expected"),
    [
        (
            [
                {"user": "U0AAA", "text": "<@U0WELT> hi", "files": [{"id": "F_IMG"}]},
                {"user": WELT, "text": "hello"},
            ],
            [
                {"role": "user", "content": [{"text": "@U0AAA: @U0WELT hi"}]},
                # Without Welt's own ID, everyone is a user.
                {"role": "user", "content": [{"text": "@U0WELT: hello"}]},
            ],
        ),
    ],
)
def test_build_messages_of_unknown_names_and_files(
    replies: list[dict], expected: list[Message]
):
    assert build_messages(replies, bot_user_id=None) == expected


# What a message can hold, and what it says as Markdown.
@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        # A message without blocks is read from its text.
        (
            {"user": "U0AAA", "text": "hello"},
            {"role": "user", "content": [{"text": "@iwamot: hello"}]},
        ),
        (
            {"user": "U0AAA", "text": 123},
            {"role": "user", "content": [{"text": "@iwamot: "}]},
        ),
        (
            {"user": "U0AAA", "text": ""},
            {"role": "user", "content": [{"text": "@iwamot: "}]},
        ),
        ({"user": "U0AAA"}, {"role": "user", "content": [{"text": "@iwamot: "}]}),
        (
            {"user": "U0AAA", "text": "*bold* please"},
            {"role": "user", "content": [{"text": "@iwamot: **bold** please"}]},
        ),
        (
            {"user": "U0AAA", "text": "a &lt;b&gt; c"},
            {"role": "user", "content": [{"text": "@iwamot: a <b> c"}]},
        ),
        (
            {"user": "U0AAA", "text": ":warning: Failed to reply. Please try again."},
            {
                "role": "user",
                "content": [
                    {"text": "@iwamot: :warning: Failed to reply. Please try again."}
                ],
            },
        ),
        (
            {"user": "U0AAA", "text": "<@U0WELT>"},
            {"role": "user", "content": [{"text": "@iwamot: @Welt"}]},
        ),
        (
            {"user": "U0AAA", "text": "<@U0WELT> ping <@U0BBB>"},
            {"role": "user", "content": [{"text": "@iwamot: @Welt ping @taro"}]},
        ),
        (
            {"user": "U0AAA", "text": "hi <@U0NEW>"},
            {"role": "user", "content": [{"text": "@iwamot: hi @U0NEW"}]},
        ),
        # Only a person is written as a name. The rest, the labelled form an
        # older client wrote among them, says on its own what it points at.
        (
            {"user": "U0AAA", "text": "see <@U0BBB|handle>"},
            {"role": "user", "content": [{"text": "@iwamot: see <@U0BBB|handle>"}]},
        ),
        (
            {"user": "U0AAA", "text": "see <!here>"},
            {"role": "user", "content": [{"text": "@iwamot: see <!here>"}]},
        ),
        (
            {"user": "U0AAA", "text": "see <!channel>"},
            {"role": "user", "content": [{"text": "@iwamot: see <!channel>"}]},
        ),
        (
            {"user": "U0AAA", "text": "see <!subteam^S0123>"},
            {"role": "user", "content": [{"text": "@iwamot: see <!subteam^S0123>"}]},
        ),
        (
            {"user": "U0AAA", "text": "see <#C0123>"},
            {"role": "user", "content": [{"text": "@iwamot: see <#C0123>"}]},
        ),
        # Blocks are the message as the thread shows it; Slack's own text beside
        # them runs the heading into the paragraph and drops the table.
        (
            {
                "user": "U0AAA",
                "text": "Results Here they are:",
                "blocks": [
                    {
                        "type": "header",
                        "text": {"type": "plain_text", "text": "Results"},
                    },
                    _typed("Here they are:"),
                    {"type": "table", "rows": [[_typed("fruit")], [_typed("apple")]]},
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "text": "@iwamot: # Results\n\nHere they are:\n\n| fruit |\n| --- |\n| apple |"
                    }
                ],
            },
        ),
        # A question once answered: the words around the widgets.
        (
            {
                "user": "U0AAA",
                "text": "The agent needs your decision to continue.",
                "blocks": [
                    {"type": "markdown", "text": "Deploy to prod?"},
                    BUTTON,
                    {
                        "type": "context",
                        "elements": [{"type": "plain_text", "text": "“Yes” — by taro"}],
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {"text": "@iwamot: Deploy to prod?\n\n[context: “Yes” — by taro]"}
                ],
            },
        ),
        # A tool used without a word, under the notice Slack writes for it.
        (
            {
                "user": "U0AAA",
                "text": "このメッセージにはインタラクティブ要素が含まれます。",
                "blocks": [
                    {
                        "type": "plan",
                        "title": "確認完了",
                        "tasks": [{"title": "Using draft", "status": "complete"}],
                    }
                ],
            },
            {"role": "user", "content": [{"text": "@iwamot: [task: Using draft]"}]},
        ),
        (
            {
                "user": "U0AAA",
                "text": "Build failed",
                "blocks": [
                    {
                        "type": "section",
                        "text": {
                            "type": "mrkdwn",
                            "text": "*Build failed* on <@U0WELT>'s PR",
                        },
                        "fields": [
                            {"type": "mrkdwn", "text": "<https://ci.example.com|logs>"}
                        ],
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "text": "@iwamot: **Build failed** on @Welt's PR\n[logs](https://ci.example.com)"
                    }
                ],
            },
        ),
        (
            {
                "user": "U0AAA",
                "text": "see <https://example.com>\n```\nls -la\n```",
                "blocks": [
                    _rich_text(
                        _section(
                            {"type": "text", "text": "see "},
                            {
                                "type": "link",
                                "url": "https://example.com",
                                "text": "example.com",
                                "truncated": True,
                            },
                            {"type": "text", "text": "\n"},
                        ),
                        {
                            "type": "rich_text_preformatted",
                            "elements": [{"type": "text", "text": "ls -la"}],
                        },
                    )
                ],
            },
            {
                "role": "user",
                "content": [
                    {"text": "@iwamot: see https://example.com\n```\nls -la\n```"}
                ],
            },
        ),
        (
            {
                "user": "U0AAA",
                "text": "<@U0WELT> hello",
                "blocks": [
                    _rich_text(
                        _section(
                            {"type": "user", "user_id": WELT},
                            {"type": "text", "text": " hello"},
                        )
                    )
                ],
            },
            {"role": "user", "content": [{"text": "@iwamot: @Welt hello"}]},
        ),
        # Files are named, whether or not their bytes come along, after what the
        # message says; what carries neither a name nor a title is left out.
        (
            {"user": "U0AAA", "text": "", "files": [{"name": "build.log"}]},
            {"role": "user", "content": [{"text": "@iwamot: [file: build.log]"}]},
        ),
        (
            {
                "user": "U0AAA",
                "text": "",
                "files": [{"name": "chart.png"}, {"title": "notes.md"}],
            },
            {
                "role": "user",
                "content": [{"text": "@iwamot: [file: chart.png]\n[file: notes.md]"}],
            },
        ),
        (
            {
                "user": "U0AAA",
                "blocks": [_typed("Here is the chart.")],
                "files": [{"name": "chart.png"}],
            },
            {
                "role": "user",
                "content": [
                    {"text": "@iwamot: Here is the chart.\n\n[file: chart.png]"}
                ],
            },
        ),
        (
            {
                "user": "U0AAA",
                "text": "look",
                "files": [
                    {"name": "sample.csv", "title": "Weekly report"},
                    {"name": "plain.csv", "title": "plain.csv"},
                    {"title": "Named by nothing else"},
                ],
            },
            (
                {
                    "role": "user",
                    "content": [
                        {
                            "text": "@iwamot: look\n\n[file: Weekly report (sample.csv)]\n[file: plain.csv]\n"
                            "[file: Named by nothing else]"
                        }
                    ],
                }
            ),
        ),
        (
            {"user": "U0AAA", "files": [{"id": "F1"}, "not a file", {"name": "k.png"}]},
            {"role": "user", "content": [{"text": "@iwamot: [file: k.png]"}]},
        ),
        (
            {"user": "U0AAA", "blocks": [_typed("said something")], "files": "no"},
            {"role": "user", "content": [{"text": "@iwamot: said something"}]},
        ),
        # What hangs off a message is part of what the thread shows.
        (
            {
                "user": "U0AAA",
                "text": "",
                "attachments": [{"title": "A title", "text": "the body"}],
            },
            {"role": "user", "content": [{"text": "@iwamot: A title\n\nthe body"}]},
        ),
        (
            {
                "user": "U0AAA",
                "text": "",
                "attachments": [{"fallback": "Build failed"}],
            },
            {"role": "user", "content": [{"text": "@iwamot: Build failed"}]},
        ),
        (
            {
                "user": "U0AAA",
                "text": "see https://example.com",
                "attachments": [{"title": "Example Domain", "text": "For use in..."}],
            },
            {
                "role": "user",
                "content": [
                    {
                        "text": "@iwamot: see https://example.com\n\nExample Domain\n\nFor use in..."
                    }
                ],
            },
        ),
        # Its text stands in where blocks say nothing.
        (
            {"user": "U0AAA", "text": "look at this", "blocks": [BUTTON]},
            {"role": "user", "content": [{"text": "@iwamot: look at this"}]},
        ),
        (
            {
                "user": "U0AAA",
                "text": "look at this",
                "blocks": [{"type": "a block type of tomorrow"}],
            },
            {"role": "user", "content": [{"text": "@iwamot: look at this"}]},
        ),
    ],
)
def test_reply_to_message_says_what_the_thread_shows(reply: dict, expected: Message):
    assert (
        _reply_to_message(
            reply,
            bot_user_id=WELT,
            file_blocks_by_id=FETCHED,
            display_names=NAMES,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        # Welt's own words go alone.
        (
            {"user": WELT, "text": "*hello*", "files": [{"id": "F_IMG"}]},
            {"role": "assistant", "content": [{"text": "**hello**"}]},
        ),
        # What says nothing of Welt's is no message.
        ({"user": WELT}, None),
        ({"user": WELT, "text": ""}, None),
        ({"user": WELT, "text": " \n\t "}, None),
        ({"user": WELT, "text": 123}, None),
        ({"user": WELT, "text": "", "attachments": [{"text": " \n"}]}, None),
        # Even a message that says nothing says who posted it.
        (
            {"user": "U0AAA", "text": ""},
            {"role": "user", "content": [{"text": "@iwamot: "}]},
        ),
        (
            {"user": "U0NEW", "text": "hello"},
            {"role": "user", "content": [{"text": "@U0NEW: hello"}]},
        ),
        # Documents go ahead of the text, images and videos behind it.
        (
            {
                "user": "U0AAA",
                "text": "see attached",
                "files": [
                    {"id": "F_IMG"},
                    {"id": "F_PDF"},
                    {"id": "F_VID"},
                    {"id": "F_CSV"},
                ],
            },
            {
                "role": "user",
                "content": [
                    REPORT,
                    TABLE,
                    {"text": "@iwamot: see attached"},
                    IMAGE,
                    VIDEO,
                ],
            },
        ),
        # Converse takes no document without a text.
        (
            {"user": "U0AAA", "text": "", "files": [{"id": "F_PDF"}]},
            {"role": "user", "content": [REPORT, {"text": "@iwamot: "}]},
        ),
    ],
)
def test_reply_to_message(reply: dict, expected: Message | None):
    assert (
        _reply_to_message(
            reply,
            bot_user_id=WELT,
            file_blocks_by_id=FETCHED,
            display_names=NAMES,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            {
                "files": [
                    {"id": "F_VID"},
                    {"id": "F_CSV"},
                    {"id": "F_IMG"},
                    {"id": "F_PDF"},
                ]
            },
            ([TABLE, REPORT], [VIDEO, IMAGE]),
        ),
        # A file that was not fetched, and what is no file.
        (
            {"files": [{"id": "F9"}, {"id": 1}, {}, "F_IMG", None, {"id": "F_IMG"}]},
            ([], [IMAGE]),
        ),
        ({"files": []}, ([], [])),
        ({"files": None}, ([], [])),
        ({"files": "F_IMG"}, ([], [])),
        ({"files": {"id": "F_IMG"}}, ([], [])),
        ({}, ([], [])),
    ],
)
def test_file_blocks_of(
    reply: dict, expected: tuple[list[ContentBlock], list[ContentBlock]]
):
    assert _file_blocks_of(reply, FETCHED) == expected


@pytest.mark.parametrize(
    ("messages", "expected"),
    [
        ([], []),
        # Within a message, across messages, and whoever's they are.
        (
            [
                {
                    "role": "user",
                    "content": [
                        _document("one", "1"),
                        _document("one", "2"),
                        {"text": "one"},
                        IMAGE,
                    ],
                },
                {"role": "assistant", "content": [_document("one", "3")]},
            ],
            [
                {
                    "role": "user",
                    "content": [
                        _document("one", "1"),
                        _document("one (2)", "2"),
                        {"text": "one"},
                        IMAGE,
                    ],
                },
                {"role": "assistant", "content": [_document("one (3)", "3")]},
            ],
        ),
        # A name that was made up is taken from then on.
        (
            [
                {
                    "role": "user",
                    "content": [
                        _document("one"),
                        _document("one"),
                        _document("one (2)"),
                    ],
                }
            ],
            [
                {
                    "role": "user",
                    "content": [
                        _document("one"),
                        _document("one (2)"),
                        _document("one (2) (2)"),
                    ],
                }
            ],
        ),
        (
            [{"role": "user", "content": [_document("one"), _document("two")]}],
            [{"role": "user", "content": [_document("one"), _document("two")]}],
        ),
    ],
)
def test_with_unique_document_names(messages: list[Message], expected: list[Message]):
    assert _with_unique_document_names(messages) == expected


@pytest.mark.parametrize(
    ("block", "taken", "expected"),
    [
        (_document("one"), {"two"}, _document("one")),
        (_document("one"), {"one"}, _document("one (2)")),
        # Only a document has a name.
        ({"text": "one"}, {"one"}, {"text": "one"}),
        (IMAGE, {"one"}, IMAGE),
    ],
)
def test_uniquely_named(block: ContentBlock, taken: set[str], expected: ContentBlock):
    assert _uniquely_named(block, taken) == expected


@pytest.mark.parametrize(
    ("block", "expected"),
    [
        (REPORT, True),
        ({"text": "document"}, False),
        (IMAGE, False),
        (VIDEO, False),
    ],
)
def test_is_document_block(block: ContentBlock, expected: bool):
    assert is_document_block(block) is expected


@pytest.mark.parametrize(
    ("name", "taken", "expected"),
    [
        ("one", [], "one"),
        ("one", ["two"], "one"),
        ("one", ["one"], "one (2)"),
        ("one", ["one", "one (2)"], "one (3)"),
        # A number that is free again is the one given.
        ("one", ["one", "one (3)"], "one (2)"),
        ("a (2)", ["a (2)"], "a (2) (2)"),
        # A longer name gives way to the number, and no more than it needs.
        ("x" * 196, ["x" * 196], "x" * 196 + " (2)"),
        ("x" * 197, ["x" * 197], "x" * 196 + " (2)"),
        ("x" * 200, ["x" * 200], "x" * 196 + " (2)"),
        (
            "x" * 200,
            [
                "x" * 200,
                "x" * 196 + " (2)",
                "x" * 196 + " (3)",
                "x" * 196 + " (4)",
                "x" * 196 + " (5)",
                "x" * 196 + " (6)",
                "x" * 196 + " (7)",
                "x" * 196 + " (8)",
                "x" * 196 + " (9)",
            ],
            "x" * 195 + " (10)",
        ),
        # A space it would end on goes too.
        ("x" * 195 + " yyyy", ["x" * 195 + " yyyy"], "x" * 195 + " (2)"),
    ],
)
def test_unique_document_name(name: str, taken: list[str], expected: str):
    assert _unique_document_name(name, taken) == expected


@pytest.mark.parametrize(
    ("replies", "bot_user_id", "expected"),
    [
        ([], WELT, []),
        ([{"user": "U0AAA"}, {"user": WELT}], WELT, [{"user": "U0AAA"}]),
        (
            [{"user": "U0AAA"}, {"user": WELT}, {"user": WELT}],
            WELT,
            [{"user": "U0AAA"}],
        ),
        ([{"user": WELT}], WELT, []),
        # Only those at the end go.
        (
            [{"user": WELT}, {"user": "U0AAA"}],
            WELT,
            [{"user": WELT}, {"user": "U0AAA"}],
        ),
        # A post of nobody's is not Welt's.
        ([{"user": WELT}, {}], WELT, [{"user": WELT}, {}]),
        (
            [{"user": "U0AAA"}, {"user": WELT}],
            None,
            [{"user": "U0AAA"}, {"user": WELT}],
        ),
        ([{}], None, [{}]),
    ],
)
def test_drop_trailing_bot_replies(
    replies: list[dict], bot_user_id: str | None, expected: list[dict]
):
    assert drop_trailing_bot_replies(replies, bot_user_id) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (
            {"newest_ts": "1700000000.000100", "oldest_ts": "1.2"},
            ThreadSpan("1700000000.000100", "1.2"),
        ),
        ({"newest_ts": "1.2", "oldest_ts": None}, ThreadSpan("1.2", None)),
        ({"newest_ts": "1.2"}, ThreadSpan("1.2", None)),
        ({"newest_ts": "0", "oldest_ts": "0"}, ThreadSpan("0", "0")),
        # Half of one is none.
        ({"oldest_ts": "1.2"}, None),
        ({"newest_ts": None, "oldest_ts": "1.2"}, None),
        ({"newest_ts": "", "oldest_ts": "1.2"}, None),
        ({"newest_ts": "x"}, None),
        ({"newest_ts": "nan"}, None),
        ({"newest_ts": 1.2}, None),
        ({"newest_ts": []}, None),
        ({"newest_ts": "1.2", "oldest_ts": ""}, None),
        ({"newest_ts": "1.2", "oldest_ts": "x"}, None),
        ({"newest_ts": "1.2", "oldest_ts": "inf"}, None),
        ({"newest_ts": "1.2", "oldest_ts": 1.2}, None),
        ({"newest_ts": "1.2", "oldest_ts": {}}, None),
        ({}, None),
        ([], None),
        ("1.2", None),
        (None, None),
    ],
)
def test_read_span(value: object, expected: ThreadSpan | None):
    assert read_span(value) == expected


@pytest.mark.parametrize(
    ("replies", "metadata", "expected"),
    [
        ([{"ts": "2.0"}, {"ts": "3.0"}], None, ThreadSpan("3.0", None)),
        # The conversation was shortened to start later.
        (
            [{"ts": "2.0"}, {"ts": "3.0"}],
            {"event_type": "welt_history", "event_payload": {"oldest_ts": "2.0"}},
            ThreadSpan("3.0", "2.0"),
        ),
        # Slack gives a post that starts a thread no timestamp as a reply.
        ([{"user": "U0AAA", "text": "hi"}], None, ThreadSpan("1.0", None)),
        ([{"ts": 2.0}], None, ThreadSpan("1.0", None)),
        # Metadata that says no start leaves it open.
        ([{"ts": "2.0"}], {}, ThreadSpan("2.0", None)),
        ([{"ts": "2.0"}], {"event_payload": None}, ThreadSpan("2.0", None)),
        ([{"ts": "2.0"}], {"event_payload": {}}, ThreadSpan("2.0", None)),
        (
            [{"ts": "2.0"}],
            {"event_payload": {"oldest_ts": 1.2}},
            ThreadSpan("2.0", None),
        ),
        ([], None, None),
    ],
)
def test_find_span(
    replies: list[dict], metadata: dict | None, expected: ThreadSpan | None
):
    assert find_span(replies, thread_ts="1.0", metadata=metadata) == expected


THREAD = [
    {"ts": "1700000000.000101"},
    {"ts": "1700000000.000102"},
    {"ts": "1700000001.000101"},
    {"ts": "1700000001.000102"},
]


@pytest.mark.parametrize(
    ("replies", "span", "asked_ts", "expected"),
    [
        # Both ends are included.
        (
            THREAD,
            ThreadSpan("1700000001.000101", "1700000000.000102"),
            "9999999999.0",
            [{"ts": "1700000000.000102"}, {"ts": "1700000001.000101"}],
        ),
        (
            THREAD,
            ThreadSpan("1700000000.000102", None),
            "9999999999.0",
            [{"ts": "1700000000.000101"}, {"ts": "1700000000.000102"}],
        ),
        (
            THREAD,
            ThreadSpan("1700000000.000101", None),
            "9999999999.0",
            [{"ts": "1700000000.000101"}],
        ),
        # The stretch may start and end between posts.
        (
            [{"ts": "1.0"}, {"ts": "2.0"}, {"ts": "3.0"}],
            ThreadSpan("2.5", "1.5"),
            "9.0",
            [{"ts": "2.0"}],
        ),
        # Without one, the run was given the thread up to its questions.
        (
            THREAD,
            None,
            "1700000001.000101",
            [{"ts": "1700000000.000101"}, {"ts": "1700000000.000102"}],
        ),
        (THREAD, None, "1700000000.000101", []),
        (THREAD, None, "unreadable", THREAD),
        # A reply that does not say when is in no stretch.
        (
            [{"ts": "1.0"}, {}, {"ts": None}, {"ts": "x"}, {"ts": 1.5}, {"ts": "nan"}],
            None,
            "3.0",
            [{"ts": "1.0"}],
        ),
        (
            [{"ts": "1.0"}, {}, {"ts": ""}, {"ts": "x"}, {"ts": 1.5}, {"ts": "nan"}],
            ThreadSpan("2.0", "1.0"),
            "3.0",
            [{"ts": "1.0"}],
        ),
        ([], ThreadSpan("2.0", "1.0"), "3.0", []),
    ],
)
def test_cut_to_run(
    replies: list[dict], span: ThreadSpan | None, asked_ts: str, expected: list[dict]
):
    assert cut_to_run(replies, span, asked_ts=asked_ts) == expected


@pytest.mark.parametrize(
    ("ts", "expected"),
    [
        ("1700000000.000100", 1700000000.0001),
        ("1.2", 1.2),
        ("0", 0.0),
        ("", None),
        ("x", None),
        ("1.2.3", None),
        ("nan", None),
        ("inf", None),
        ("-inf", None),
        # More than a float holds.
        ("1e999", None),
        (1.2, None),
        ([], None),
        ({}, None),
        (None, None),
    ],
)
def test_seconds(ts: object, expected: float | None):
    assert _seconds(ts) == expected


@pytest.mark.parametrize(
    ("replies", "span", "expected"),
    [
        # The stretch ends on what the run answered.
        (
            [{"user": "U0AAA"}, {"user": WELT}],
            ThreadSpan("2.0", None),
            [{"user": "U0AAA"}, {"user": WELT}],
        ),
        # Without one, what Welt said before it asked is still at the end.
        ([{"user": "U0AAA"}, {"user": WELT}], None, [{"user": "U0AAA"}]),
        (
            [{"user": "U0AAA"}, {"user": WELT}, {"user": WELT}],
            None,
            [{"user": "U0AAA"}],
        ),
        (
            [{"user": WELT}, {"user": "U0AAA"}],
            None,
            [{"user": WELT}, {"user": "U0AAA"}],
        ),
        ([], None, []),
    ],
)
def test_end_before_answer(
    replies: list[dict], span: ThreadSpan | None, expected: list[dict]
):
    assert end_before_answer(replies, span, bot_user_id=WELT) == expected


@pytest.mark.parametrize(
    ("selection", "expected"),
    [
        (
            FileToFetch(
                file_id="F1",
                url="https://files.slack.com/F1",
                modality="image",
                format="webp",
                name="photo.webp",
                editable=False,
            ),
            {"image": {"format": "webp", "source": {"bytes": "AAAA"}}},
        ),
        (
            FileToFetch(
                file_id="F1",
                url="https://files.slack.com/F1",
                modality="video",
                format="mov",
                name=None,
                editable=False,
            ),
            {"video": {"format": "mov", "source": {"bytes": "AAAA"}}},
        ),
        (
            FileToFetch(
                file_id="F1",
                url="https://files.slack.com/F1",
                modality="document",
                format="pdf",
                name="spec.pdf",
                editable=False,
            ),
            {
                "document": {
                    "format": "pdf",
                    "name": "spec-pdf",
                    "source": {"bytes": "AAAA"},
                }
            },
        ),
        (
            FileToFetch(
                file_id="F1",
                url="https://files.slack.com/F1",
                modality="document",
                format="csv",
                name=None,
                editable=True,
            ),
            {
                "document": {
                    "format": "csv",
                    "name": "document",
                    "source": {"bytes": "AAAA"},
                }
            },
        ),
    ],
)
def test_build_file_block(selection: FileToFetch, expected: ContentBlock):
    assert build_file_block(selection, data_base64="AAAA") == expected


@pytest.mark.parametrize(
    ("image_format", "data_base64", "expected"),
    [
        ("png", "AAAA", {"image": {"format": "png", "source": {"bytes": "AAAA"}}}),
        ("jpeg", "", {"image": {"format": "jpeg", "source": {"bytes": ""}}}),
    ],
)
def test_build_image_block(image_format: str, data_base64: str, expected: ContentBlock):
    assert (
        build_image_block(image_format=image_format, data_base64=data_base64)
        == expected
    )


@pytest.mark.parametrize(
    ("video_format", "data_base64", "expected"),
    [
        ("mp4", "AAAA", {"video": {"format": "mp4", "source": {"bytes": "AAAA"}}}),
        ("mov", "", {"video": {"format": "mov", "source": {"bytes": ""}}}),
    ],
)
def test_build_video_block(video_format: str, data_base64: str, expected: ContentBlock):
    assert (
        build_video_block(video_format=video_format, data_base64=data_base64)
        == expected
    )


@pytest.mark.parametrize(
    ("document_format", "name", "data_base64", "expected"),
    [
        (
            "pdf",
            "Q3_report.pdf",
            "AAAA",
            {
                "document": {
                    "format": "pdf",
                    "name": "Q3-report-pdf",
                    "source": {"bytes": "AAAA"},
                }
            },
        ),
        (
            "csv",
            None,
            "",
            {
                "document": {
                    "format": "csv",
                    "name": "document",
                    "source": {"bytes": ""},
                }
            },
        ),
    ],
)
def test_build_document_block(
    document_format: str, name: str | None, data_base64: str, expected: ContentBlock
):
    assert (
        build_document_block(
            document_format=document_format, name=name, data_base64=data_base64
        )
        == expected
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        # Converse takes these as they are.
        ("Q3 report (final) [v2]-a", "Q3 report (final) [v2]-a"),
        ("a" * 200, "a" * 200),
        # What it does not take becomes a hyphen.
        ("Q3_report.pdf", "Q3-report-pdf"),
        ("日本語", "---"),
        ("a\tb\nc\u3000d", "a-b-c-d"),
        # A run of spaces becomes one, and those at the ends go.
        ("  a   b  ", "a b"),
        ("a" * 201, "a" * 200),
        ("a" * 199 + "日b", "a" * 199 + "-"),
        ("a" * 199 + " bc", "a" * 199),
        # A document has to have a name.
        ("   ", "document"),
        ("", "document"),
        (None, "document"),
    ],
)
def test_sanitize_document_name(name: str | None, expected: str):
    assert sanitize_document_name(name) == expected
