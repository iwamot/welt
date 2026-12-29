"""Pure logic for a reply that fails: what it raises and what the thread is told."""

from __future__ import annotations

from cobito import TIMEOUT_TEXT

from app.agent_logic import AgentBusy, AgentSilenceTimeout, AgentUnreachable
from app.stream_logic import FinalStreamError, RenderEvent, RunStopped, StreamError

# Part of the fixed texts of Welt's own messages (see `bolt_listeners`).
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


def refusal_text(error: AgentBusy | AgentUnreachable) -> str:
    """
    Word what the thread is told when the agent refused an invocation.

    Args:
        error (AgentBusy | AgentUnreachable): The refusal.

    Returns:
        str: The text.
    """
    return AGENT_BUSY_TEXT if isinstance(error, AgentBusy) else AGENT_UNREACHABLE_TEXT


def read_resume_start(
    first: RenderEvent | None, failure: Exception | None
) -> RenderEvent | str:
    """
    Judge from how a resume started whether there is a reply to stream.

    Args:
        first (RenderEvent | None): The first event of the resumed run, or
            None when there was none.
        failure (Exception | None): What waiting for that event failed with.

    Returns:
        RenderEvent | str: The event the reply starts with, or the notice to
            put under the questions when the resume gave no reply.
    """
    if isinstance(failure, AgentSilenceTimeout):
        return TIMEOUT_TEXT
    if isinstance(failure, (AgentBusy, AgentUnreachable)):
        return refusal_text(failure)
    if isinstance(first, RunStopped):
        return RUN_STOPPED_TEXT
    if first is None or isinstance(first, StreamError):
        return RESUME_FAILURE_TEXT
    return first
