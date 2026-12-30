from __future__ import annotations

import logging

import pytest
from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT, FileOutput, TextDelta

from app.agent_logic import AgentBusy, AgentSilenceTimeout, AgentUnreachable
from app.reply_logic import (
    AgentReplyError,
    FinalReplyError,
    ReplyFailure,
    RunStoppedError,
    ShownReply,
    build_reply_error,
    counts_as_reply,
    may_resend,
    read_reply_failure,
    read_resume_start,
    with_left,
)
from app.stream_logic import (
    AguiMessage,
    FinalStreamError,
    HeldMessages,
    Interrupt,
    RenderEvent,
    RunStopped,
    StreamError,
)

SILENCE = AgentSilenceTimeout()
BUSY = AgentBusy("throttled")
UNREACHABLE = AgentUnreachable("denied")
BROKEN = RuntimeError("broke")
TIMEOUT = TimeoutError()
REPLY_ERROR = AgentReplyError("x")

BUSY_TEXT = ":warning: The agent is busy right now. Please try again in a moment."
UNREACHABLE_TEXT = (
    ":warning: Could not reach the agent. Please tell whoever runs this bot."
)
RESUME_TEXT = (
    ":warning: Could not resume the agent. The approval may have "
    "expired or already been answered — ask again if needed."
)
STOPPED_TEXT = ":warning: The agent stopped before it finished."


@pytest.mark.parametrize(
    ("event", "kind", "message"),
    [
        (StreamError("broke"), AgentReplyError, "The agent reported an error: broke"),
        (StreamError(""), AgentReplyError, "The agent reported an error: "),
        (
            FinalStreamError("日本"),
            FinalReplyError,
            "The agent reported an error: 日本",
        ),
        (RunStopped("stopped"), RunStoppedError, "stopped"),
    ],
)
def test_build_reply_error(
    event: StreamError, kind: type[AgentReplyError], message: str
):
    error = build_reply_error(event)

    assert (type(error), str(error)) == (kind, message)


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        # A shorter conversation may avoid these.
        (REPLY_ERROR, True),
        (ValueError(), True),
        (TIMEOUT, True),
        # It cannot avoid these.
        (SILENCE, False),
        (BUSY, False),
        (UNREACHABLE, False),
        (FinalReplyError("x"), False),
        (RunStoppedError("x"), False),
    ],
)
def test_may_resend(error: Exception, expected: bool):
    assert may_resend(error) is expected


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (TextDelta("Done."), True),
        (TextDelta(""), True),
        (FileOutput(name="a.txt", data=b""), True),
        (Interrupt(id="i-1", name="q", reason=None), True),
        (HeldMessages(()), True),
        # How the agent tells of the failure itself.
        (StreamError("x"), False),
        (FinalStreamError("x"), False),
        (RunStopped("x"), False),
    ],
)
def test_counts_as_reply(event: object, expected: bool):
    assert counts_as_reply(event) is expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            SILENCE,
            ReplyFailure(TIMEOUT_TEXT, "The agent went quiet", logging.WARNING),
        ),
        (
            BUSY,
            ReplyFailure(BUSY_TEXT, "Failed to invoke the agent", logging.ERROR, BUSY),
        ),
        (
            UNREACHABLE,
            ReplyFailure(
                UNREACHABLE_TEXT,
                "Failed to invoke the agent",
                logging.ERROR,
                UNREACHABLE,
            ),
        ),
        (
            RunStoppedError("x"),
            ReplyFailure(STOPPED_TEXT, "The agent stopped the run", logging.WARNING),
        ),
        # Any other failure is logged with its traceback.
        (
            BROKEN,
            ReplyFailure(REPLY_FAILURE_TEXT, "Failed to reply", logging.ERROR, BROKEN),
        ),
        (
            TIMEOUT,
            ReplyFailure(REPLY_FAILURE_TEXT, "Failed to reply", logging.ERROR, TIMEOUT),
        ),
        (
            REPLY_ERROR,
            ReplyFailure(
                REPLY_FAILURE_TEXT, "Failed to reply", logging.ERROR, REPLY_ERROR
            ),
        ),
    ],
)
def test_read_reply_failure(error: Exception, expected: ReplyFailure):
    assert read_reply_failure(error) == expected


@pytest.mark.parametrize(
    ("first", "expected"),
    [
        # The reply starts with it.
        (TextDelta("Done."), TextDelta("Done.")),
        (TextDelta(""), TextDelta("")),
        (
            Interrupt(id="i-1", name="q", reason=None),
            Interrupt(id="i-1", name="q", reason=None),
        ),
        (HeldMessages(()), HeldMessages(())),
        # There is no reply.
        (
            SILENCE,
            ReplyFailure(TIMEOUT_TEXT, "The agent went quiet", logging.WARNING),
        ),
        (
            BUSY,
            ReplyFailure(BUSY_TEXT, "Failed to invoke the agent", logging.ERROR, BUSY),
        ),
        (
            UNREACHABLE,
            ReplyFailure(
                UNREACHABLE_TEXT,
                "Failed to invoke the agent",
                logging.ERROR,
                UNREACHABLE,
            ),
        ),
        (
            BROKEN,
            ReplyFailure(
                RESUME_TEXT, "Failed to resume the agent", logging.ERROR, BROKEN
            ),
        ),
        (
            TIMEOUT,
            ReplyFailure(
                RESUME_TEXT, "Failed to resume the agent", logging.ERROR, TIMEOUT
            ),
        ),
        (
            RunStopped("stopped"),
            ReplyFailure(STOPPED_TEXT, "The agent stopped the run", logging.WARNING),
        ),
        (
            StreamError("broke"),
            ReplyFailure(
                RESUME_TEXT,
                "The agent reported an error on resume: broke",
                logging.ERROR,
            ),
        ),
        (
            FinalStreamError("broke"),
            ReplyFailure(
                RESUME_TEXT,
                "The agent reported an error on resume: broke",
                logging.ERROR,
            ),
        ),
        (
            None,
            ReplyFailure(
                RESUME_TEXT, "The agent resumed with no reply", logging.WARNING
            ),
        ),
    ],
)
def test_read_resume_start(
    first: RenderEvent | Exception | None, expected: RenderEvent | ReplyFailure
):
    assert read_resume_start(first) == expected


FIRST = Interrupt("i-1", "ask", None)
SECOND = Interrupt("i-2", "ask", None)
ASKED: AguiMessage = {"id": "m-1", "role": "assistant"}
LATER: AguiMessage = {"id": "m-2", "role": "assistant"}


@pytest.mark.parametrize(
    ("shown", "event", "expected"),
    [
        (ShownReply(), FIRST, ShownReply((FIRST,), ())),
        # The questions stay in the order they came.
        (ShownReply((FIRST,)), SECOND, ShownReply((FIRST, SECOND), ())),
        (ShownReply((SECOND,)), FIRST, ShownReply((SECOND, FIRST), ())),
        (ShownReply((FIRST,)), FIRST, ShownReply((FIRST, FIRST), ())),
        (ShownReply(), HeldMessages((ASKED,)), ShownReply((), (ASKED,))),
        (ShownReply(), HeldMessages(()), ShownReply((), ())),
        # One keeps what the other left.
        (
            ShownReply((FIRST,)),
            HeldMessages((ASKED, LATER)),
            ShownReply((FIRST,), (ASKED, LATER)),
        ),
        (ShownReply((), (ASKED,)), FIRST, ShownReply((FIRST,), (ASKED,))),
        # The last messages count.
        (ShownReply((), (ASKED,)), HeldMessages((LATER,)), ShownReply((), (LATER,))),
        (ShownReply((), (ASKED,)), HeldMessages(()), ShownReply((), ())),
    ],
)
def test_with_left(
    shown: ShownReply, event: Interrupt | HeldMessages, expected: ShownReply
):
    assert with_left(shown, event) == expected
