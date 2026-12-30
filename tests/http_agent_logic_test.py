from __future__ import annotations

import botocore.session
import pytest
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from botocore.retries.standard import StandardRetryConditions

from app.http_agent_logic import (
    Refusal,
    error_of,
    invocation_url,
    response_to_parse,
    retry_context,
)

OPERATION = (
    botocore.session.get_session()
    .get_service_model("bedrock-agentcore")
    .operation_model("InvokeAgentRuntime")
)
# botocore's own policy, which judges by the context.
POLICY = StandardRetryConditions()
NOT_CONNECTED = EndpointConnectionError(endpoint_url="https://agent")
SILENT = ReadTimeoutError(endpoint_url="https://agent")


def _refusal(status: int, code: str) -> Refusal:
    """A refusal as botocore's parser reads it."""
    return Refusal(
        status,
        {"x-amzn-errortype": code},
        {
            "Error": {"Code": code, "Message": "no"},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
    )


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://agent", "https://agent/invocations"),
        ("https://agent/", "https://agent/invocations"),
        ("https://agent//", "https://agent/invocations"),
        ("https://gateway/target", "https://gateway/target/invocations"),
        ("https://gateway/target/", "https://gateway/target/invocations"),
        ("http://localhost:8080", "http://localhost:8080/invocations"),
    ],
)
def test_invocation_url(base_url: str, expected: str):
    assert invocation_url(base_url) == expected


@pytest.mark.parametrize(
    ("headers", "status", "body", "expected"),
    [
        (
            {"x-amzn-errortype": "ThrottlingException"},
            429,
            b'{"message": "no"}',
            {
                "headers": {"x-amzn-errortype": "ThrottlingException"},
                "status_code": 429,
                "body": b'{"message": "no"}',
            },
        ),
        # A page from a proxy in front of the agent.
        (
            {},
            403,
            b"<p>no</p>",
            {"headers": {}, "status_code": 403, "body": b'{"message": "<p>no</p>"}'},
        ),
        ({}, 302, b"", {"headers": {}, "status_code": 302, "body": b""}),
    ],
)
def test_response_to_parse(
    headers: dict[str, str], status: int, body: bytes, expected: dict[str, object]
):
    assert response_to_parse(headers=headers, status=status, body=body) == expected


@pytest.mark.parametrize(
    ("attempt", "failure", "retried"),
    [
        (1, _refusal(503, "503"), True),
        (2, _refusal(503, "503"), True),
        # It gives up after the third.
        (3, _refusal(503, "503"), False),
        (1, _refusal(429, "ThrottlingException"), True),
        # An error the operation's model says to try again.
        (1, _refusal(409, "RetryableConflictException"), True),
        (1, _refusal(403, "AccessDeniedException"), False),
        (1, _refusal(404, "404"), False),
        (1, NOT_CONNECTED, True),
        (3, NOT_CONNECTED, False),
    ],
)
def test_retry_context(attempt: int, failure: Refusal | BotoCoreError, retried: bool):
    context = retry_context(attempt, failure, OPERATION)

    assert context.attempt_number == attempt
    assert POLICY.is_retryable(context) is retried


@pytest.mark.parametrize("failure", [NOT_CONNECTED, SILENT])
def test_error_of_no_answer(failure: BotoCoreError):
    assert error_of(failure) is failure


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (
            _refusal(403, "AccessDeniedException"),
            (
                "An error occurred (AccessDeniedException) when calling the "
                "InvokeAgent operation: no"
            ),
        ),
        (
            _refusal(429, "429"),
            "An error occurred (429) when calling the InvokeAgent operation: no",
        ),
    ],
)
def test_error_of_a_refusal(failure: Refusal, message: str):
    error = error_of(failure)

    assert isinstance(error, ClientError)
    assert (error.response, str(error)) == (failure.parsed, message)
