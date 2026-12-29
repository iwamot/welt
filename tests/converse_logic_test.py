from __future__ import annotations

import re
from collections.abc import Mapping
from copy import deepcopy
from itertools import permutations, product

from cobito import FileToFetch, Modality

from app.converse_logic import (
    DOCUMENT_NAME_MAX_LENGTH,
    ContentBlock,
    Message,
    _file_blocks_of,
    _reply_to_message,
    _unique_document_name,
    _uniquely_named,
    _with_unique_document_names,
    build_document_block,
    build_file_block,
    build_image_block,
    build_messages,
    build_video_block,
    cut_to_span,
    drop_trailing_bot_replies,
    find_span,
    is_document_block,
    sanitize_document_name,
)

WELT = "U0WELT"
NAMES = {"U0AAA": "iwamot", "U0CI": "CI", WELT: "Welt", "U0BBB": "taro"}


def _build(replies: list[dict], **overrides: object) -> list[Message]:
    kwargs: dict = {"bot_user_id": WELT}
    kwargs.update(overrides)
    return build_messages(replies, **kwargs)


def _rich_text(*elements: dict) -> dict:
    return {"type": "rich_text", "elements": list(elements)}


def _section(*elements: dict) -> dict:
    return {"type": "rich_text_section", "elements": list(elements)}


def _typed(text: str) -> dict:
    return _rich_text(_section({"type": "text", "text": text}))


BUTTON = {"type": "actions", "elements": [{"type": "button"}]}
# What a message can hold, and what it says as Markdown, with `{ID}` where
# somebody's name goes.
SAID: list[tuple[dict, str]] = [
    # A message without blocks is read from its text.
    ({"text": "hello"}, "hello"),
    ({"text": 123}, ""),
    ({"text": ""}, ""),
    ({}, ""),
    ({"text": "*bold* please"}, "**bold** please"),
    ({"text": "a &lt;b&gt; c"}, "a <b> c"),
    (
        {"text": ":warning: Failed to reply. Please try again."},
        ":warning: Failed to reply. Please try again.",
    ),
    ({"text": "<@U0WELT>"}, "@{U0WELT}"),
    ({"text": "<@U0WELT> ping <@U0BBB>"}, "@{U0WELT} ping @{U0BBB}"),
    ({"text": "hi <@U0NEW>"}, "hi @U0NEW"),
    # Only a person is written as a name. The rest, the labelled form an
    # older client wrote among them, says on its own what it points at.
    *(
        ({"text": f"see {mention}"}, f"see {mention}")
        for mention in (
            "<@U0BBB|handle>",
            "<!here>",
            "<!channel>",
            "<!subteam^S0123>",
            "<#C0123>",
        )
    ),
    # Blocks are the message as the thread shows it; Slack's own text beside
    # them runs the heading into the paragraph and drops the table.
    (
        {
            "text": "Results Here they are:",
            "blocks": [
                {"type": "header", "text": {"type": "plain_text", "text": "Results"}},
                _typed("Here they are:"),
                {"type": "table", "rows": [[_typed("fruit")], [_typed("apple")]]},
            ],
        },
        "# Results\n\nHere they are:\n\n| fruit |\n| --- |\n| apple |",
    ),
    # A question once answered: the words around the widgets.
    (
        {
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
        "Deploy to prod?\n\n[context: “Yes” — by taro]",
    ),
    # A tool used without a word, under the notice Slack writes for it.
    (
        {
            "text": "このメッセージにはインタラクティブ要素が含まれます。",
            "blocks": [
                {
                    "type": "plan",
                    "title": "確認完了",
                    "tasks": [{"title": "Using draft", "status": "complete"}],
                }
            ],
        },
        "[task: Using draft]",
    ),
    (
        {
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
        "**Build failed** on @{U0WELT}'s PR\n[logs](https://ci.example.com)",
    ),
    (
        {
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
        "see https://example.com\n```\nls -la\n```",
    ),
    (
        {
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
        "@{U0WELT} hello",
    ),
    # Files are named, whether or not their bytes come along, after what the
    # message says; what carries neither a name nor a title is left out.
    ({"text": "", "files": [{"name": "build.log"}]}, "[file: build.log]"),
    (
        {"text": "", "files": [{"name": "chart.png"}, {"title": "notes.md"}]},
        "[file: chart.png]\n[file: notes.md]",
    ),
    (
        {"blocks": [_typed("Here is the chart.")], "files": [{"name": "chart.png"}]},
        "Here is the chart.\n\n[file: chart.png]",
    ),
    (
        {
            "text": "look",
            "files": [
                {"name": "sample.csv", "title": "Weekly report"},
                {"name": "plain.csv", "title": "plain.csv"},
                {"title": "Named by nothing else"},
            ],
        },
        (
            "look\n\n[file: Weekly report (sample.csv)]\n[file: plain.csv]\n"
            "[file: Named by nothing else]"
        ),
    ),
    ({"files": [{"id": "F1"}, "not a file", {"name": "k.png"}]}, "[file: k.png]"),
    ({"blocks": [_typed("said something")], "files": "no"}, "said something"),
    # What hangs off a message is part of what the thread shows.
    (
        {"text": "", "attachments": [{"title": "A title", "text": "the body"}]},
        "A title\n\nthe body",
    ),
    ({"text": "", "attachments": [{"fallback": "Build failed"}]}, "Build failed"),
    (
        {
            "text": "see https://example.com",
            "attachments": [{"title": "Example Domain", "text": "For use in..."}],
        },
        "see https://example.com\n\nExample Domain\n\nFor use in...",
    ),
]
# What Welt's post says nothing by.
BLANK: list[dict] = [
    {"text": ""},
    {"text": "   "},
    {"text": 123},
    *(
        {"text": "", "attachments": [{"text": blank}]}
        for blank in (" ", "   ", "\n", " \n\t ")
    ),
]
PERSON = {"user": "U0AAA"}
APP = {"user": "U0CI", "bot_id": "B_CI"}


def _named(text: str, names: Mapping[str, str]) -> str:
    """The text with everyone's name in it, or their ID without one."""
    for user in NAMES:
        text = text.replace(f"{{{user}}}", names.get(user, user))
    return text


def _says(role: str, text: str) -> dict:
    return {"role": role, "content": [{"text": text}]}


def test_what_a_message_shows_is_said_by_whoever_posted_it():
    for (said, text), names in product(SAID, ({}, NAMES)):
        text = _named(text, names)
        for speaker in (PERSON, APP):
            reply = {**speaker, **said}
            before = deepcopy(reply)
            # Even a message that says nothing says who posted it.
            who = names.get(speaker["user"], speaker["user"])
            assert _build([reply], display_names=names) == [
                _says("user", f"@{who}: {text}")
            ]
            assert reply == before
        asked, thanks = {**PERSON, "text": "ask"}, {**PERSON, "text": "ok"}
        who = names.get("U0AAA", "U0AAA")
        assert _build([asked, {"user": WELT, **said}, thanks], display_names=names) == [
            _says("user", f"@{who}: ask"),
            *([_says("assistant", text)] if text else []),
            _says("user", f"@{who}: ok"),
        ]


def test_text_stands_in_where_blocks_say_nothing():
    unread = ([BUTTON], [{"type": "a block type from after this was written"}])
    for speaker, blocks in product((PERSON, APP), unread):
        reply = {**speaker, "text": "look at this", "blocks": blocks}
        assert _build([reply]) == [_says("user", f"@{speaker['user']}: look at this")]


def test_a_thread_keeps_its_order_and_says_who_spoke():
    opening = {
        "user": WELT,
        "text": "**Open issues**",
        "metadata": {"event_type": "cobito_opening", "event_payload": {}},
    }
    # Each kind of post, and the message it becomes. What opens the answer to
    # a request from outside Slack is not Welt's words, and the request
    # itself is nobody's.
    posts: list[tuple[dict, dict | None]] = [
        ({**PERSON, "text": "hi"}, _says("user", "@U0AAA: hi")),
        ({**PERSON, "text": "<@U0WELT>"}, _says("user", "@U0AAA: @U0WELT")),
        ({"user": WELT, "text": "hello"}, _says("assistant", "hello")),
        (opening, _says("user", "**Open issues**")),
        ({"text": "Sum them up."}, _says("user", "Sum them up.")),
        *(({"user": WELT, **blank}, None) for blank in BLANK[:2]),
    ]
    for size in range(5):
        for thread in product(posts, repeat=size):
            replies = [reply for reply, _ in thread]
            before = deepcopy(replies)
            assert _build(replies) == [
                message for _, message in thread if message is not None
            ]
            assert replies == before


def test_a_post_of_welts_that_says_nothing_is_skipped():
    for blank in BLANK:
        thread = [
            {**PERSON, "text": "question"},
            {"user": WELT, **blank},
            {**PERSON, "text": "still there?"},
        ]
        assert _build(thread) == [
            _says("user", "@U0AAA: question"),
            _says("user", "@U0AAA: still there?"),
        ]


def test_without_welts_own_id_everyone_is_a_user_and_nothing_is_dropped():
    for users in product(("U0AAA", WELT), repeat=3):
        replies = [{"user": user, "text": f"{n}"} for n, user in enumerate(users)]
        assert _build(replies, bot_user_id=None) == [
            _says("user", f"@{user}: {n}") for n, user in enumerate(users)
        ]


def test_sanitized_document_names_are_what_converse_accepts():
    # Converse takes alphanumerics, single spaces, hyphens, parentheses and
    # square brackets, up to 200 characters; a name it already takes is
    # left as it is.
    accepted = re.compile(r"[0-9A-Za-z()\[\]-]+( [0-9A-Za-z()\[\]-]+)*")
    alphabet = ("a", "Z", "0", " ", "\t", "\n", "\u3000", ".", "_", "日", "(", "]", "-")
    names: list[str | None] = [
        None,
        "Q3_report (final).pdf",
        "a" * 250,
        f"{'a' * 199} bc",
        f"{'a' * 199}日",
    ]
    for size in range(5):
        names.extend("".join(chars) for chars in product(alphabet, repeat=size))
    for name in names:
        result = sanitize_document_name(name)
        assert accepted.fullmatch(result), (name, result)
        assert len(result) <= DOCUMENT_NAME_MAX_LENGTH, name
        assert sanitize_document_name(result) == result, name
        if name is not None and accepted.fullmatch(name) and len(name) <= 200:
            assert result == name


def test_a_document_name_keeps_what_converse_accepts_in_place():
    # What is not accepted becomes a hyphen, and a run of spaces one space.
    parts = {"a": "a", "日": "-", "_": "-", ".": "-", " ": " ", "(": "(", "Z9": "Z9"}
    for chosen in product(parts, repeat=4):
        shown = " ".join("".join(parts[part] for part in chosen).split())
        assert sanitize_document_name("".join(chosen)) == (shown or "document")


FILES: dict[str, ContentBlock] = {
    "F_IMG": build_image_block(image_format="png", data_base64="IMG"),
    "F_VID": build_video_block(video_format="mp4", data_base64="VID"),
    "F_DOC": build_document_block(document_format="pdf", name="d", data_base64="D"),
    "F_CSV": build_document_block(document_format="csv", name="c", data_base64="C"),
}


def test_files_go_with_their_reply_documents_ahead_of_the_text_media_behind():
    # Among them, files that were not fetched and entries that are no file.
    entries: list[object] = [*({"id": key} for key in FILES), {"id": "F_UNKNOWN"}]
    broken: list[object] = ["not-a-dict", {"id": 123}, {}]
    for size, text in product(range(4), ("see attached", "")):
        for files in permutations([*entries, broken[size % 3]], size):
            blocks = [
                FILES[file["id"]]
                for file in files
                if isinstance(file, dict) and file.get("id") in FILES
            ]
            reply = {**PERSON, "text": text, "files": list(files)}
            before = deepcopy((reply, FILES))
            assert _build([reply], file_blocks_by_id=FILES) == [
                {
                    "role": "user",
                    "content": [
                        *(block for block in blocks if "document" in block),
                        # Converse takes no document without a text.
                        {"text": f"@U0AAA: {text}"},
                        *(block for block in blocks if "document" not in block),
                    ],
                }
            ]
            assert (reply, FILES) == before


def test_document_names_are_unique_without_changing_attachment_contents():
    # Include names that collide with generated suffixes and with truncation.
    names = ("one", "two", "report", "report (2)", "a" * DOCUMENT_NAME_MAX_LENGTH)
    for size in range(5):
        for originals in product(names, repeat=size):
            for per_reply in (1, 3):
                blocks = {
                    f"F{i}": build_document_block(
                        document_format="pdf", name=name, data_base64=f"payload-{i}"
                    )
                    for i, name in enumerate(originals)
                }
                replies = [
                    {
                        "user": "U0AAA",
                        "text": f"part {offset}",
                        "files": [
                            {"id": f"F{i}"}
                            for i in range(offset, min(offset + per_reply, size))
                        ],
                    }
                    for offset in range(0, size, per_reply)
                ]
                before = deepcopy((replies, blocks))
                result = _build(replies, file_blocks_by_id=blocks)
                documents: list[Mapping[str, object]] = []
                for message in result:
                    for block in message["content"]:
                        document = block.get("document")
                        if isinstance(document, dict):
                            documents.append(document)
                actual_names: list[str] = []
                for document in documents:
                    name = document["name"]
                    assert isinstance(name, str)
                    actual_names.append(name)
                assert len(actual_names) == len(set(actual_names)) == size
                assert all(
                    0 < len(name) <= DOCUMENT_NAME_MAX_LENGTH for name in actual_names
                )
                for i, document in enumerate(documents):
                    original = blocks[f"F{i}"]["document"]
                    assert document == original | {"name": actual_names[i]}
                    if original["name"] not in actual_names[:i]:
                        assert actual_names[i] == original["name"]
                expected: list[Message] = []
                for offset in range(0, size, per_reply):
                    expected.append(
                        {
                            "role": "user",
                            "content": [
                                {
                                    "document": blocks[f"F{i}"]["document"]
                                    | {"name": actual_names[i]}
                                }
                                for i in range(offset, min(offset + per_reply, size))
                            ]
                            + [{"text": f"@U0AAA: part {offset}"}],
                        }
                    )
                assert result == expected
                assert (replies, blocks) == before


def test_a_block_is_renamed_only_when_its_name_is_taken():
    names = ("one", "one (2)", "a" * DOCUMENT_NAME_MAX_LENGTH)
    for name, size in product(names, range(4)):
        for used in product((*names, "other"), repeat=size):
            taken = set(used)
            block = build_document_block(
                document_format="pdf", name=name, data_base64="aW1n"
            )
            before = deepcopy((block, taken))
            named = _uniquely_named(block, taken)
            document = named.get("document")
            assert isinstance(document, dict)
            assert document["name"] not in taken
            assert document == {**block["document"], "name": document["name"]}
            assert (document["name"] == name) == (name not in taken)
            assert (block, taken) == before
    text: ContentBlock = {"text": "one"}
    assert _uniquely_named(text, {"one"}) == text


def test_a_file_becomes_the_block_of_its_modality():
    kinds: dict[Modality, tuple[str, ...]] = {
        "image": ("png", "webp"),
        "video": ("mp4", "mov"),
        "document": ("pdf", "csv"),
    }
    names = {None: "document", "spec.pdf": "spec-pdf", "a (1)": "a (1)"}
    for (modality, formats), (name, shown), data in product(
        kinds.items(), names.items(), ("AAAA", "")
    ):
        for file_format in formats:
            selection = FileToFetch(
                file_id="F1",
                url="https://files.slack.com/F1",
                modality=modality,
                format=file_format,
                name=name,
                editable=False,
            )
            named = {"name": shown} if modality == "document" else {}
            assert build_file_block(selection, data_base64=data) == {
                modality: {"format": file_format, "source": {"bytes": data}, **named}
            }


IMAGE = build_image_block(image_format="png", data_base64="AAAA")
VIDEO = build_video_block(video_format="mp4", data_base64="AAAA")


def _document(name: str) -> ContentBlock:
    return build_document_block(document_format="pdf", name=name, data_base64="AAAA")


def test_only_a_document_is_a_document_block():
    assert is_document_block(_document("one"))
    others: tuple[ContentBlock, ...] = ({"text": "document"}, IMAGE, VIDEO)
    for block in others:
        assert not is_document_block(block)


def test_every_document_of_a_conversation_ends_up_under_its_own_name():
    blocks: list[ContentBlock] = [
        _document("one"),
        _document("one (2)"),
        {"text": "one"},
        IMAGE,
    ]
    for first, second in product(
        [picked for size in range(3) for picked in product(blocks, repeat=size)],
        repeat=2,
    ):
        messages: list[Message] = [
            {"role": "user", "content": list(first)},
            {"role": "assistant", "content": list(second)},
        ]
        before = deepcopy(messages)
        renamed = _with_unique_document_names(messages)
        assert messages == before
        assert [each["role"] for each in renamed] == ["user", "assistant"]
        names: list[str] = []
        for was, now in zip(messages, renamed, strict=True):
            for block, named in zip(was["content"], now["content"], strict=True):
                if not is_document_block(block):
                    assert named == block
                    continue
                assert is_document_block(named)
                name = named["document"]["name"]
                assert named["document"] == {**block["document"], "name": name}
                if block["document"]["name"] not in names:
                    assert named == block
                names.append(name)
        assert len(set(names)) == len(names)


def test_a_taken_name_counts_up_to_the_first_that_is_free():
    longest = DOCUMENT_NAME_MAX_LENGTH
    for name in ("one", "a (2)", "x" * longest, "x" * (longest - 5) + " yyyy"):
        taken: list[str] = []
        for count in range(1, 13):
            given = _unique_document_name(name, taken)
            assert given not in taken
            assert len(given) <= longest
            if count == 1:
                assert given == name
            else:
                stem = given.removesuffix(f" ({count})")
                assert stem != given
                assert name.startswith(stem)
                # No more of the name goes than the number needs.
                assert stem == name or len(name) + len(f" ({count})") > longest
            taken.append(given)
        # A number that is free again is the one given.
        for free in taken:
            others = [each for each in taken if each != free]
            assert _unique_document_name(name, others) == free


def test_only_welts_replies_at_the_end_are_dropped():
    for size in range(5):
        for users in product((WELT, "U0AAA", None), repeat=size):
            replies = [
                {"ts": str(n), **({} if user is None else {"user": user})}
                for n, user in enumerate(users)
            ]
            before = deepcopy(replies)
            kept = drop_trailing_bot_replies(replies, WELT)
            dropped = replies[len(kept) :]
            assert kept + dropped == replies
            assert all(reply.get("user") == WELT for reply in dropped)
            assert not kept or kept[-1].get("user") != WELT
            assert drop_trailing_bot_replies(replies, None) == replies
            assert replies == before


def test_what_a_run_was_given_is_found_again_whatever_the_thread_gains():
    # A Slack timestamp is seconds and microseconds, which order the posts.
    stamps = [f"170000000{second}.00010{n}" for second in (0, 1) for n in (1, 2, 3)]
    for given, shortened, later in product(range(1, 5), (False, True), range(3)):
        for start in range(given) if shortened else (0,):
            thread = [
                {"user": "U0AAA", "ts": ts, "text": ts}
                for ts in stamps[: given + later]
            ]
            sent = thread[start:given]
            before = deepcopy(thread)
            span = find_span(
                sent,
                thread_ts=stamps[0],
                shortened_to=sent[0]["ts"] if shortened else None,
            )
            assert span is not None
            assert cut_to_span(thread, span) == sent
            # A queued request comes after the thread, and has no post.
            request = {"text": "Sum up", "ts": sent[-1]["ts"]}
            assert (
                find_span(
                    [*sent, request],
                    thread_ts=stamps[0],
                    shortened_to=span.oldest_ts,
                )
                == span
            )
            assert thread == before


def test_a_post_that_starts_a_thread_is_all_its_run_was_given():
    # Slack says when it was posted, but not as a reply: it is the thread's.
    span = find_span(
        [{"user": "U0AAA", "text": "hi"}],
        thread_ts="1700000000.000100",
        shortened_to=None,
    )
    assert span is not None
    parent = {"user": "U0AAA", "ts": "1700000000.000100", "text": "hi"}
    reply = {"user": WELT, "ts": "1700000000.000101", "text": "Sure?"}
    assert cut_to_span([parent, reply], span) == [parent]
    assert find_span([], thread_ts="1700000000.000100", shortened_to=None) is None


def test_a_replys_files_are_parted_into_documents_and_media_in_order():
    fetched = {"F1": _document("one"), "F2": _document("two"), "F3": IMAGE, "F4": VIDEO}
    # A file that was not fetched, and what is no file.
    others: list[object] = [{"id": "F9"}, {"id": 1}, {}, "F1", None]
    for size in range(4):
        for picked in permutations(fetched, size):
            for other in others:
                files = [other, *({"id": each} for each in picked), other]
                documents, media = _file_blocks_of({"files": files}, fetched)
                assert documents == [
                    fetched[each] for each in picked if each in ("F1", "F2")
                ]
                assert media == [
                    fetched[each] for each in picked if each in ("F3", "F4")
                ]
    for reply in ({}, {"files": None}, {"files": "F1"}, {"files": {"id": "F1"}}):
        assert _file_blocks_of(reply, fetched) == ([], [])


def test_a_reply_is_a_message_of_whoever_said_it():
    fetched = {"F1": _document("one"), "F2": IMAGE}
    files = [{"id": "F2"}, {"id": "F1"}]
    for user, text, bot_user_id in product(
        (WELT, "U0AAA", "U0NEW"), ("hello", "", " "), (WELT, None)
    ):
        reply = {"user": user, "text": text, "files": files}
        before = deepcopy((reply, fetched))
        message = _reply_to_message(
            reply,
            bot_user_id=bot_user_id,
            file_blocks_by_id=fetched,
            display_names=NAMES,
        )
        assert (reply, fetched) == before
        if user == bot_user_id:
            # Welt's own words go alone, and only when there are any.
            assert message == (_says("assistant", text) if text.strip() else None)
            continue
        assert message is not None
        assert message["role"] == "user"
        document, said, image = message["content"]
        assert (document, image) == (fetched["F1"], fetched["F2"])
        shown = said.get("text")
        assert isinstance(shown, str)
        assert shown.startswith(f"@{NAMES.get(user, user)}")
        assert text.strip() in shown
