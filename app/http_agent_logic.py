"""Pure logic for the HTTP exchange with an agent addressed by URL."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from botocore.awsrequest import AWSResponse
from botocore.exceptions import BotoCoreError, ClientError
from botocore.model import OperationModel
from botocore.retries.standard import RetryContext

from app.agent_logic import read_refusal_body


def invocation_url(base_url: str) -> str:
    """
    Say where an agent takes its invocations.

    Args:
        base_url (str): The agent's base URL.

    Returns:
        str: The URL to POST to.
    """
    return base_url.rstrip("/") + "/invocations"


@dataclass(frozen=True)
class Refusal:
    """An agent's answer other than success."""

    status: int
    headers: Mapping[str, str]
    # The answer, as botocore's parser reads the Runtime's errors.
    parsed: dict


def response_to_parse(
    *, headers: Mapping[str, str], status: int, body: bytes
) -> dict[str, object]:
    """
    Put a refusal the way botocore's parser takes a response.

    Args:
        headers (Mapping[str, str]): Its headers.
        status (int): Its status.
        body (bytes): Its body, as it came.

    Returns:
        dict[str, object]: The response to parse.
    """
    return {
        "headers": headers,
        "status_code": status,
        "body": read_refusal_body(body),
    }


def retry_context(
    attempt: int, failure: Refusal | BotoCoreError, operation: OperationModel
) -> RetryContext:
    """
    Describe a failed attempt to botocore's retry policy.

    Args:
        attempt (int): Which attempt it was, from 1.
        failure (Refusal | BotoCoreError): What the attempt failed with.
        operation (OperationModel): The operation, whose model says which
            errors are worth another attempt.

    Returns:
        RetryContext: What the policy judges by.
    """
    if isinstance(failure, BotoCoreError):
        return RetryContext(attempt, caught_exception=failure)
    return RetryContext(
        attempt,
        operation_model=operation,
        parsed_response=failure.parsed,
        # The policy reads no more of it than this.
        http_response=AWSResponse("", failure.status, failure.headers, None),
    )


def error_of(failure: Refusal | BotoCoreError) -> BotoCoreError | ClientError:
    """
    Give the exception that says what an attempt failed with.

    Args:
        failure (Refusal | BotoCoreError): What the attempt failed with.

    Returns:
        BotoCoreError | ClientError: The exception to raise.
    """
    if isinstance(failure, BotoCoreError):
        return failure
    return ClientError(failure.parsed, "InvokeAgent")
