"""Pure logic for the end of a reply: what it leaves to do, or how it failed."""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace

from cobito import REPLY_FAILURE_TEXT, TIMEOUT_TEXT

from app.agent_logic import AgentBusy, AgentSilenceTimeout, AgentUnreachable
from app.stream_logic import (
    AguiMessage,
    FinalStreamError,
    HeldMessages,
    Interrupt,
    RenderEvent,
    RunStopped,
    StreamError,
)

# Part of the fixed texts of Welt's own messages (see `interrupt_logic`). Those
# for a failure, a timeout, and a shutdown are cobito's, shared with every app
# built on it.
AGENT_BUSY_TEXT = ":warning: The agent is busy right now. Please try again in a moment."
AGENT_UNREACHABLE_TEXT = (
    ":warning: Could not reach the agent. Please tell whoever runs this bot."
)
RESUME_FAILURE_TEXT = (
    ":warning: Could not resume the agent. The approval may have "
    "expired or already been answered — ask again if needed."
)
RUN_STOPPED_TEXT = ":warning: The agent stopped before it finished."


class AgentReplyError(Exception):
    """The agent's stream reported an error instead of completing the reply."""


class FinalReplyError(AgentReplyError):
    """An agent error that sending the conversation again cannot help."""


class RunStoppedError(FinalReplyError):
    """The agent's own side stopped the run before its reply was complete."""


def build_reply_error(event: StreamError) -> AgentReplyError:
    """
    Turn an error the agent's stream reported into the exception to raise.

    Args:
        event (StreamError): The error.

    Returns:
        AgentReplyError: The exception, of the kind that says whether sending
            the conversation again may help.
    """
    if isinstance(event, RunStopped):
        return RunStoppedError(event.message)
    kind = FinalReplyError if isinstance(event, FinalStreamError) else AgentReplyError
    return kind(f"The agent reported an error: {event.message}")


def may_resend(error: Exception) -> bool:
    """
    Tell whether sending the conversation again may get past a failure.

    Args:
        error (Exception): What the reply failed with.

    Returns:
        bool: False for Welt's own silence timeout, for an agent that is busy
            or unreachable, which no overflow causes, and for an error the
            agent's stream reported as final.
    """
    return not isinstance(
        error, (AgentSilenceTimeout, FinalReplyError, AgentBusy, AgentUnreachable)
    )


def counts_as_reply(event: object) -> bool:
    """
    Tell whether an event means that the agent started on the reply.

    Args:
        event (object): A render event of the reply.

    Returns:
        bool: False for an error the agent reports, which is how it tells of
            the failure itself, a conversation its model refused among them.
    """
    return not isinstance(event, StreamError)


@dataclass(frozen=True)
class ReplyFailure:
    """A reply that failed: what the thread is told, and what the log is."""

    text: str
    reason: str
    # The logging level the reason is worth.
    level: int
    # What to log the traceback of, where the reason does not say it all.
    error: Exception | None = None


def read_reply_failure(error: Exception) -> ReplyFailure:
    """
    Decide what is said of a reply that failed.

    Args:
        error (Exception): What the reply failed with.

    Returns:
        ReplyFailure: What to say.
    """
    match error:
        case AgentSilenceTimeout():
            return ReplyFailure(TIMEOUT_TEXT, "The agent went quiet", logging.WARNING)
        case AgentBusy():
            return ReplyFailure(
                AGENT_BUSY_TEXT, "Failed to invoke the agent", logging.ERROR, error
            )
        case AgentUnreachable():
            return ReplyFailure(
                AGENT_UNREACHABLE_TEXT,
                "Failed to invoke the agent",
                logging.ERROR,
                error,
            )
        case RunStoppedError():
            return ReplyFailure(
                RUN_STOPPED_TEXT, "The agent stopped the run", logging.WARNING
            )
        case _:
            return ReplyFailure(
                REPLY_FAILURE_TEXT, "Failed to reply", logging.ERROR, error
            )


def read_resume_start(
    first: RenderEvent | Exception | None,
) -> RenderEvent | ReplyFailure:
    """
    Judge from how a resume started whether there is a reply to stream.

    Args:
        first (RenderEvent | Exception | None): The first event of the resumed
            run, or what waiting for it failed with; None when there was none.

    Returns:
        RenderEvent | ReplyFailure: The event the reply starts with, or what
            is said of a resume that gave no reply.
    """
    match first:
        case AgentSilenceTimeout() | AgentBusy() | AgentUnreachable():
            return read_reply_failure(first)
        case Exception():
            return ReplyFailure(
                RESUME_FAILURE_TEXT,
                "Failed to resume the agent",
                logging.ERROR,
                first,
            )
        case RunStopped():
            return ReplyFailure(
                RUN_STOPPED_TEXT, "The agent stopped the run", logging.WARNING
            )
        case StreamError():
            return ReplyFailure(
                RESUME_FAILURE_TEXT,
                f"The agent reported an error on resume: {first.message}",
                logging.ERROR,
            )
        case None:
            return ReplyFailure(
                RESUME_FAILURE_TEXT, "The agent resumed with no reply", logging.WARNING
            )
        case _:
            return first


@dataclass(frozen=True)
class ShownReply:
    """What a reply that was shown to its end leaves to do."""

    # The questions its run stopped on, in the order they came.
    interrupts: tuple[Interrupt, ...] = ()
    # The messages to hold with them.
    held: tuple[AguiMessage, ...] = ()


def with_left(shown: ShownReply, event: Interrupt | HeldMessages) -> ShownReply:
    """
    Add what an event leaves to do after the reply.

    Args:
        shown (ShownReply): What the events before it leave.
        event (Interrupt | HeldMessages): The event.

    Returns:
        ShownReply: The same with a question added last, or with the messages
            to hold in place of any before.
    """
    if isinstance(event, HeldMessages):
        return replace(shown, held=event.messages)
    return replace(shown, interrupts=(*shown.interrupts, event))
