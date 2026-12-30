from __future__ import annotations

from types import NoneType

import pytest
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ProxyConnectionError,
    ReadTimeoutError,
    ResponseStreamingError,
    SSLError,
)

from app.agent_logic import (
    AgentBusy,
    AgentSilenceTimeout,
    AgentUnreachable,
    LocalAgentError,
    build_invoke_headers,
    build_local_headers,
    build_qualifier_kwargs,
    build_runtime_session_id,
    build_runtime_user_id,
    build_user_kwargs,
    is_harness_arn,
    is_success,
    local_refusal,
    name_failure,
    name_refusal,
    parse_arn_region,
    read_refusal_body,
    split_endpoint_arn,
)

ARN = "arn:aws:bedrock-agentcore:us-west-2:123456789012:"
RUNTIME_ARN = f"{ARN}runtime/my_agent-abcdefghij"
HARNESS_ARN = f"{ARN}harness/MyHarness-XyZ1234567"


@pytest.mark.parametrize(
    ("team_id", "channel_id", "thread_ts", "expected"),
    [
        (
            "T0123456789",
            "C0123456789",
            "1712345678.123456",
            "slack_T0123456789_C0123456789_1712345678-123456",
        ),
        (
            "T0123456789",
            "D0123456789",
            "1712345678.000100",
            "slack_T0123456789_D0123456789_1712345678-000100",
        ),
        (
            None,
            "C0123456789",
            "1712345678.123456",
            "slack_-_C0123456789_1712345678-123456",
        ),
        # InvokeAgentRuntime takes no fewer than 33 characters.
        ("T1", "C1", "1.2", "slack_T1_C1_1-2__________________"),
        (None, "C1", "1.2", "slack_-_C1_1-2___________________"),
        ("T1234", "C1234", "12345678.123456", "slack_T1234_C1234_12345678-123456"),
        ("T1234", "C1234", "12345678.12345", "slack_T1234_C1234_12345678-12345_"),
    ],
)
def test_build_runtime_session_id(
    team_id: str | None, channel_id: str, thread_ts: str, expected: str
):
    assert (
        build_runtime_session_id(
            team_id=team_id, channel_id=channel_id, thread_ts=thread_ts
        )
        == expected
    )


@pytest.mark.parametrize(
    ("team_id", "user_id", "expected"),
    [
        ("T0123456789", "U0123456789", "slack:T0123456789:U0123456789"),
        ("T1", "W1", "slack:T1:W1"),
        (None, "U1", "slack:-:U1"),
        # A turn on nobody's behalf.
        ("T1", None, None),
        (None, None, None),
    ],
)
def test_build_runtime_user_id(
    team_id: str | None, user_id: str | None, expected: str | None
):
    assert build_runtime_user_id(team_id=team_id, user_id=user_id) == expected


@pytest.mark.parametrize(
    ("qualifier", "expected"),
    [("prod", {"qualifier": "prod"}), (None, {})],
)
def test_build_qualifier_kwargs(qualifier: str | None, expected: dict[str, str]):
    assert build_qualifier_kwargs(qualifier) == expected


@pytest.mark.parametrize(
    ("user_id", "expected"),
    [("slack:T1:U1", {"runtimeUserId": "slack:T1:U1"}), (None, {})],
)
def test_build_user_kwargs(user_id: str | None, expected: dict[str, str]):
    assert build_user_kwargs(user_id) == expected


@pytest.mark.parametrize(
    ("arn", "expected"),
    [
        (RUNTIME_ARN, "us-west-2"),
        (f"{RUNTIME_ARN}/runtime-endpoint/prod", "us-west-2"),
        (HARNESS_ARN, "us-west-2"),
        (
            "arn:aws-cn:bedrock-agentcore:cn-north-1:123456789012:runtime/a",
            "cn-north-1",
        ),
        ("arn:aws:bedrock-agentcore::123456789012:runtime/a", None),
        # What is no ARN.
        ("arn:aws:bedrock-agentcore:us-west-2:123456789012", None),
        ("us-west-2", None),
        ("a:b:c", None),
        (":::::", None),
        ("", None),
    ],
)
def test_parse_arn_region(arn: str, expected: str | None):
    assert parse_arn_region(arn) == expected


@pytest.mark.parametrize(
    ("arn", "expected"),
    [
        (HARNESS_ARN, True),
        # With its endpoint too, so that the boot refuses both.
        (f"{HARNESS_ARN}/harness-endpoint/DEFAULT", True),
        ("arn:aws-cn:bedrock-agentcore::123456789012:harness/a", True),
        (RUNTIME_ARN, False),
        (f"{RUNTIME_ARN}/runtime-endpoint/harness", False),
        ("arn:aws:bedrock-agentcore:us-west-2:123456789012:runtime/harness/", False),
        # What is no ARN.
        ("harness/short", False),
        ("::::", False),
        ("", False),
    ],
)
def test_is_harness_arn(arn: str, expected: bool):
    assert is_harness_arn(arn) is expected


@pytest.mark.parametrize(
    ("arn", "expected"),
    [
        (f"{RUNTIME_ARN}/runtime-endpoint/DEFAULT", (RUNTIME_ARN, "DEFAULT")),
        (f"{RUNTIME_ARN}/runtime-endpoint/prod_1", (RUNTIME_ARN, "prod_1")),
        (RUNTIME_ARN, (RUNTIME_ARN, None)),
        # Naming no endpoint is not naming an empty one.
        (
            f"{RUNTIME_ARN}/runtime-endpoint/",
            (f"{RUNTIME_ARN}/runtime-endpoint/", None),
        ),
        # A harness's endpoint is no Runtime endpoint.
        (
            f"{HARNESS_ARN}/harness-endpoint/DEFAULT",
            (f"{HARNESS_ARN}/harness-endpoint/DEFAULT", None),
        ),
        ("us-west-2", ("us-west-2", None)),
        ("", ("", None)),
    ],
)
def test_split_endpoint_arn(arn: str, expected: tuple[str, str | None]):
    assert split_endpoint_arn(arn) == expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (409, AgentBusy),
        (429, AgentBusy),
        (401, AgentUnreachable),
        (403, AgentUnreachable),
        (404, AgentUnreachable),
        # A conversation too long to start on may fail as any of these.
        (400, NoneType),
        (402, NoneType),
        (413, NoneType),
        (424, NoneType),
        (500, NoneType),
        (502, NoneType),
        (503, NoneType),
        (200, NoneType),
        (None, NoneType),
        ("429", NoneType),
        ([429], NoneType),
        ({}, NoneType),
    ],
)
def test_name_refusal(status: object, expected: type):
    assert type(name_refusal(status)) is expected


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (199, False),
        (200, True),
        (204, True),
        (299, True),
        (300, False),
        (404, False),
        (500, False),
    ],
)
def test_is_success(status: int, expected: bool):
    assert is_success(status) is expected


@pytest.mark.parametrize("status", [200, 299])
def test_local_refusal_of_a_success(status: int):
    assert local_refusal(status) is None


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (199, "The local agent answered 199"),
        (302, "The local agent answered 302"),
        (404, "The local agent answered 404"),
        (500, "The local agent answered 500"),
    ],
)
def test_local_refusal(status: int, message: str):
    refused = local_refusal(status)

    assert isinstance(refused, LocalAgentError)
    assert (refused.status, str(refused)) == (status, message)


def _refused(status: int, code: str = "") -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": ""},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "InvokeAgentRuntime",
    )


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        # A refusal is named alike whether it comes from AWS or this machine.
        (_refused(429, "ThrottlingException"), AgentBusy),
        (_refused(409), AgentBusy),
        (_refused(403, "AccessDeniedException"), AgentUnreachable),
        (_refused(404), AgentUnreachable),
        (_refused(424), NoneType),
        (_refused(500), NoneType),
        (LocalAgentError(429), AgentBusy),
        (LocalAgentError(404), AgentUnreachable),
        (LocalAgentError(500), NoneType),
        # Over a Runtime quota, unlike any other 402.
        (_refused(402, "ServiceQuotaExceededException"), AgentBusy),
        (_refused(402, "402"), NoneType),
        # The agent went quiet.
        (ReadTimeoutError(endpoint_url="https://aws"), AgentSilenceTimeout),
        (TimeoutError(), AgentSilenceTimeout),
        # The connection was never made.
        (EndpointConnectionError(endpoint_url="https://aws"), AgentUnreachable),
        (ConnectTimeoutError(endpoint_url="https://aws"), AgentUnreachable),
        (ProxyConnectionError(proxy_url="http://proxy"), AgentUnreachable),
        (SSLError(endpoint_url="https://aws", error="expired"), AgentUnreachable),
        (ConnectionRefusedError(), AgentUnreachable),
        # It was lost later.
        (ConnectionClosedError(endpoint_url="https://aws"), NoneType),
        (ResponseStreamingError(error="cut off"), NoneType),
        (ConnectionResetError(), NoneType),
        # A refusal that says neither its code nor its status.
        (ClientError({}, "InvokeAgentRuntime"), NoneType),
        (
            ClientError({"Error": {}, "ResponseMetadata": {}}, "InvokeAgentRuntime"),
            NoneType,
        ),
        (ValueError(), NoneType),
    ],
)
def test_name_failure(error: Exception, expected: type):
    assert type(name_failure(error)) is expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # An object keeps what it says in text.
        (b'{"message": "no"}', b'{"message": "no"}'),
        (
            '{"code": 7, "message": "日本"}'.encode(),
            b'{"message": "\\u65e5\\u672c"}',
        ),
        (b'{"detail": "no"}', b'{"detail": "no"}'),
        (b'{"message": 7}', b"{}"),
        (b'{"message": ["no"], "__type": "X"}', b'{"__type": "X"}'),
        (b"{}", b"{}"),
        # Anything else is the message, as it stands.
        (b'"no"', b'{"message": "\\"no\\""}'),
        (b'["no"]', b'{"message": "[\\"no\\"]"}'),
        (b"null", b'{"message": "null"}'),
        (b"7", b'{"message": "7"}'),
        (b"upstream connect error", b'{"message": "upstream connect error"}'),
        (b"<!DOCTYPE html><p>no</p>", b'{"message": "<!DOCTYPE html><p>no</p>"}'),
        # A page that is not in UTF-8.
        (b"<p>\xe9</p>", b'{"message": "<p>\\ufffd</p>"}'),
        (b"", b""),
    ],
)
def test_read_refusal_body(body: bytes, expected: bytes):
    assert read_refusal_body(body) == expected


@pytest.mark.parametrize(
    ("payload", "session_id", "user_id", "expected"),
    [
        (
            b"{}",
            "s-1",
            "slack:T1:U1",
            {
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": "s-1",
                "X-Amzn-Bedrock-AgentCore-Runtime-User-Id": "slack:T1:U1",
                "X-Amz-Content-SHA256": (
                    "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
                ),
            },
        ),
        # A turn on nobody's behalf names no user.
        (
            b"",
            "s-2",
            None,
            {
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": "s-2",
                "X-Amz-Content-SHA256": (
                    "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
                ),
            },
        ),
    ],
)
def test_build_invoke_headers(
    payload: bytes, session_id: str, user_id: str | None, expected: dict[str, str]
):
    assert (
        build_invoke_headers(payload, session_id=session_id, user_id=user_id)
        == expected
    )


@pytest.mark.parametrize(
    ("session_id", "expected"),
    [
        (
            "slack_-_D1_1-2___",
            {
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": "slack_-_D1_1-2___",
            },
        ),
    ],
)
def test_build_local_headers(session_id: str, expected: dict[str, str]):
    assert build_local_headers(session_id) == expected
