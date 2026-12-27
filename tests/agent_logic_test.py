from __future__ import annotations

from itertools import product

from app.agent_logic import (
    build_qualifier_kwargs,
    build_runtime_session_id,
    build_runtime_user_id,
    build_user_kwargs,
    classify_refusal,
    is_harness_arn,
    parse_arn_region,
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
