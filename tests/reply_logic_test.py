from __future__ import annotations

from cobito import TIMEOUT_TEXT, FileOutput, TextDelta

from app.agent_logic import AgentBusy, AgentSilenceTimeout, AgentUnreachable
from app.reply_logic import (
    AGENT_BUSY_TEXT,
    AGENT_UNREACHABLE_TEXT,
    RESUME_FAILURE_TEXT,
    RUN_STOPPED_TEXT,
    AgentReplyError,
    FinalReplyError,
    RunStoppedError,
    build_reply_error,
    may_resend,
    read_resume_start,
    refusal_text,
)
from app.stream_logic import (
    FinalStreamError,
    HeldMessages,
    Interrupt,
    RenderEvent,
    RunStopped,
    StreamError,
)


def test_an_error_of_the_stream_is_raised_as_its_kind_with_what_it_says():
    kinds = {
        StreamError: AgentReplyError,
        FinalStreamError: FinalReplyError,
        RunStopped: RunStoppedError,
    }
    for (reported, raised), message in (
        (kind, message) for kind in kinds.items() for message in ("", "broke", "日本")
    ):
        error = build_reply_error(reported(message))
        assert type(error) is raised
        assert str(error).endswith(message)


def test_only_a_failure_a_shorter_conversation_may_avoid_is_sent_again():
    avoidable: list[Exception] = [AgentReplyError("x"), ValueError(), TimeoutError()]
    lasting: list[Exception] = [
        AgentSilenceTimeout(),
        AgentBusy(),
        AgentUnreachable(),
        FinalReplyError("x"),
        RunStoppedError("x"),
    ]
    assert all(may_resend(error) for error in avoidable)
    assert not any(may_resend(error) for error in lasting)


def test_each_refusal_has_its_own_words():
    told = {AgentBusy: AGENT_BUSY_TEXT, AgentUnreachable: AGENT_UNREACHABLE_TEXT}
    for refusal, text in told.items():
        for error in (refusal(), refusal("throttled")):
            assert refusal_text(error) == text


def test_a_resume_goes_on_from_its_first_event_or_says_why_there_is_no_reply():
    replies: list[RenderEvent] = [
        TextDelta("Done."),
        TextDelta(""),
        FileOutput(name="a.txt", data=b""),
        Interrupt(id="i-1", name="q", reason=None),
        HeldMessages(()),
    ]
    for first in replies:
        assert read_resume_start(first, None) is first
    reported: list[tuple[RenderEvent | None, str]] = [
        (None, RESUME_FAILURE_TEXT),
        (StreamError("broke"), RESUME_FAILURE_TEXT),
        (FinalStreamError("broke"), RESUME_FAILURE_TEXT),
        (RunStopped("stopped"), RUN_STOPPED_TEXT),
    ]
    for first, notice in reported:
        assert read_resume_start(first, None) == notice
    failures: list[tuple[Exception, str]] = [
        (AgentSilenceTimeout(), TIMEOUT_TEXT),
        (AgentBusy("throttled"), AGENT_BUSY_TEXT),
        (AgentUnreachable("denied"), AGENT_UNREACHABLE_TEXT),
        (RuntimeError("broke"), RESUME_FAILURE_TEXT),
        (TimeoutError(), RESUME_FAILURE_TEXT),
    ]
    for failure, notice in failures:
        assert read_resume_start(None, failure) == notice
