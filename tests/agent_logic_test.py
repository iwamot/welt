from __future__ import annotations

import hashlib
import json
from itertools import product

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
from botocore.parsers import ResponseParserFactory

from app.agent_logic import (
    AgentBusy,
    AgentSilenceTimeout,
    AgentUnreachable,
    LocalAgentError,
    build_invoke_headers,
    build_qualifier_kwargs,
    build_runtime_session_id,
    build_runtime_user_id,
    build_user_kwargs,
    classify_refusal,
    is_harness_arn,
    name_failure,
    parse_arn_region,
    read_refusal_body,
    split_endpoint_arn,
)

TEAMS = (None, "T0123456789", "T1", "E0ABCDEFGHIJ")
RESOURCES = ("runtime/my_agent-abcdefghij", "harness/MyHarness-XyZ1234567")
ENDPOINTS = ("", "/runtime-endpoint/prod", "/harness-endpoint/DEFAULT")
# What is no ARN names neither a region nor a harness.
NOT_ARNS = ("", "runtime/short", "harness/short", "a:b:c", "::::", "us-west-2")


def test_session_ids_fit_invoke_agent_runtime_and_keep_threads_apart():
    keys = list(
        product(
            TEAMS,
            ("C0123456789", "D0123456789", "D1", "G1"),
            ("1712345678.123456", "1.2", "1712345678.000100", "0.0"),
        )
    )
    results = set()
    for team_id, channel_id, thread_ts in keys:
        result = build_runtime_session_id(
            team_id=team_id, channel_id=channel_id, thread_ts=thread_ts
        )
        assert 33 <= len(result) <= 256, result
        # Each part can be read in it, and only padding follows them.
        assert result.rstrip("_").split("_") == [
            "slack",
            team_id or "-",
            channel_id,
            "-".join(thread_ts.split(".")),
        ]
        results.add(result)
    # One thread is one conversation, and no two threads share one.
    assert len(results) == len(keys)


def test_user_ids_name_the_team_and_the_user_and_keep_users_apart():
    keys = list(product(TEAMS, ("U0123456789", "U1", "W1")))
    results = set()
    for team_id, user_id in keys:
        result = build_runtime_user_id(team_id=team_id, user_id=user_id)
        assert result.split(":") == ["slack", team_id or "-", user_id]
        results.add(result)
    assert len(results) == len(keys)


def test_an_argument_is_left_out_just_when_there_is_none():
    for value in ("prod", "DEFAULT", "slack:T1:U1"):
        assert build_qualifier_kwargs(value) == {"qualifier": value}
        assert build_user_kwargs(value) == {"runtimeUserId": value}
    assert build_qualifier_kwargs(None) == build_user_kwargs(None) == {}


def test_an_arn_names_its_region_and_whether_it_is_a_harness():
    for partition, region, resource, endpoint in product(
        ("aws", "aws-cn"), ("us-west-2", "ap-northeast-1", ""), RESOURCES, ENDPOINTS
    ):
        arn = (
            f"arn:{partition}:bedrock-agentcore:{region}:123456789012:"
            f"{resource}{endpoint}"
        )
        assert parse_arn_region(arn) == (region or None)
        # With its endpoint or without, so the boot refuses both.
        assert is_harness_arn(arn) == (resource == RESOURCES[1])
    for text in NOT_ARNS:
        assert parse_arn_region(text) is None
        assert not is_harness_arn(text)


def test_an_endpoint_arn_splits_into_the_resource_and_the_endpoint():
    prefix = "arn:aws:bedrock-agentcore:us-west-2:123456789012:"
    resources = (*(prefix + resource for resource in RESOURCES), *NOT_ARNS)
    for resource, endpoint in product(resources, ("DEFAULT", "prod_1", "")):
        arn = f"{resource}/runtime-endpoint/{endpoint}"
        # Naming no endpoint is not naming an empty one.
        expected = (resource, endpoint) if endpoint else (arn, None)
        assert split_endpoint_arn(arn) == expected
        # A harness's endpoint is no Runtime endpoint.
        for other in (resource, f"{resource}/harness-endpoint/{endpoint}"):
            assert split_endpoint_arn(other) == (other, None)


def test_only_a_status_that_settles_the_cause_is_classified():
    settled = {
        409: "busy",
        429: "busy",
        401: "unreachable",
        403: "unreachable",
        404: "unreachable",
    }
    for status in (None, *range(100, 600)):
        expected = settled.get(status) if status is not None else None
        assert classify_refusal(status) == expected


def _refused(status: int, code: str = "") -> ClientError:
    return ClientError(
        {
            "Error": {"Code": code, "Message": ""},
            "ResponseMetadata": {"HTTPStatusCode": status},
        },
        "InvokeAgentRuntime",
    )


def test_a_failure_is_named_by_what_a_caller_can_do_about_it():
    # A refusal is named alike whether it comes from AWS or this machine.
    refusals = {
        **dict.fromkeys((409, 429), AgentBusy),
        **dict.fromkeys((401, 403, 404), AgentUnreachable),
        **dict.fromkeys((400, 402, 424, 500, 502, 503), None),
    }
    names: list[tuple[Exception, type[Exception] | None]] = [
        *(
            (refuse(status), name)
            for refuse, (status, name) in product(
                (_refused, LocalAgentError), refusals.items()
            )
        ),
        # Over a Runtime quota, unlike any other 402.
        (_refused(402, "ServiceQuotaExceededException"), AgentBusy),
        (_refused(402, "402"), None),
        (ReadTimeoutError(endpoint_url="https://aws"), AgentSilenceTimeout),
        (TimeoutError(), AgentSilenceTimeout),
        (EndpointConnectionError(endpoint_url="https://aws"), AgentUnreachable),
        (ConnectTimeoutError(endpoint_url="https://aws"), AgentUnreachable),
        (ProxyConnectionError(proxy_url="http://proxy"), AgentUnreachable),
        (SSLError(endpoint_url="https://aws", error="expired"), AgentUnreachable),
        (ConnectionRefusedError(), AgentUnreachable),
        (ConnectionClosedError(endpoint_url="https://aws"), None),
        (ResponseStreamingError(error="cut off"), None),
        (ClientError({}, "InvokeAgentRuntime"), None),
        (ConnectionResetError(), None),
        (ValueError(), None),
    ]
    for error, name in names:
        named = name_failure(error)
        assert (None if named is None else type(named)) == name, error


def test_a_refusal_of_any_body_is_parsed_with_what_it_says():
    parser = ResponseParserFactory().create_parser("rest-json")
    # What each body says: an object says it in `message`.
    bodies = {
        b'{"message": "no"}': "no",
        b'{"code": 7, "message": "\xe6\x97\xa5\xe6\x9c\xac"}': "日本",
        b'{"detail": "no"}': "",
        b"": "",
        b"upstream connect error": "upstream connect error",
        b"<!DOCTYPE html><p>no</p>": "<!DOCTYPE html><p>no</p>",
        "<p>é</p>".encode("latin-1"): "<p>\N{REPLACEMENT CHARACTER}</p>",
        **{
            json.dumps(value).encode(): json.dumps(value)
            for value in ("no", ["no"], [], None, False, 7)
        },
    }
    for status, (body, said) in product((302, 403, 429), bodies.items()):
        parsed = parser.parse(
            {"status_code": status, "headers": {}, "body": read_refusal_body(body)},
            None,
        )
        assert parsed["ResponseMetadata"]["HTTPStatusCode"] == status
        assert parsed["Error"]["Message"] == said, body


def test_an_invocation_names_its_session_its_payload_and_only_a_known_user():
    for payload, session_id, user_id in product(
        (b"", b"{}", "日本".encode()), ("s-1", "s-2"), (None, "slack:T1:U1")
    ):
        headers = build_invoke_headers(payload, session_id=session_id, user_id=user_id)
        prefix = "X-Amzn-Bedrock-AgentCore-Runtime-"
        assert (
            headers.pop("X-Amz-Content-SHA256") == hashlib.sha256(payload).hexdigest()
        )
        assert headers.pop(f"{prefix}Session-Id") == session_id
        assert headers.pop(f"{prefix}User-Id", None) == user_id
        assert headers == {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        }
