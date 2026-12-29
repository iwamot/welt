"""What sending a turn to an agent addressed by URL gives when a request fails.

The agent is a real HTTP server in the test's own process.
"""

from __future__ import annotations

import re
import time
from contextlib import closing

import pytest
from botocore.awsrequest import AWSPreparedRequest, AWSResponse
from botocore.credentials import Credentials
from botocore.exceptions import (
    ClientError,
    ConnectionClosedError,
    EndpointConnectionError,
    NoCredentialsError,
    ReadTimeoutError,
    ResponseStreamingError,
)
from botocore.httpsession import URLLib3Session
from botocore.response import StreamingBody
from botocore.session import Session
from footfault import Call, Failure, Patch, Result, check, run

from app.http_agent_service import HttpAgentClient
from tests.agent_server import Agent, CutOff, Refused, TurnedAway, serve

ENDPOINT = "http://127.0.0.1"
USER_HEADER = "X-Amzn-Bedrock-AgentCore-Runtime-User-Id"
# The service and region an agent behind IAM has its requests signed for.
SIGNING = ("lambda", "us-east-1")
LINES = [b'data: {"type": "RUN_STARTED"}\n', b'data: {"type": "RUN_FINISHED"}\n']
WHOLE = b"".join(line + b"\n" for line in LINES)
# How a request fails where it is sent: the agent cannot be reached, the
# connection drops, or no answer comes in time.
SEND_FAILURES = [
    Failure(EndpointConnectionError(endpoint_url=ENDPOINT)),
    Failure(ConnectionClosedError(endpoint_url=ENDPOINT)),
    Failure(ReadTimeoutError(endpoint_url=ENDPOINT)),
]
# Refusals another try may get past, Runtime's session conflict among them,
# and those it cannot.
PASSING = [
    Failure(Refused(429, "ThrottlingException"), label="429"),
    Failure(Refused(409, "RetryableConflictException"), label="409"),
    Failure(Refused(500, "InternalServerException"), label="500"),
    Failure(TurnedAway(503, "application/json", b'"down"'), label="503 JSON string"),
]
LASTING = [
    Failure(Refused(403, "AccessDeniedException"), label="403"),
    Failure(Refused(404, "ResourceNotFoundException"), label="404"),
    Failure(Refused(424, "RuntimeClientError"), label="424"),
    Failure(
        TurnedAway(403, "text/html", "<p>refusé</p>".encode("latin-1")),
        label="403 page in Latin-1",
    ),
]
# The most requests one turn takes.
ATTEMPTS = 3


def signed_for(request: AWSPreparedRequest) -> tuple[str, str] | None:
    """The service and region a request is signed for, or None if unsigned.

    The signature has to cover the headers it names, so that nobody on the
    way changes who the turn is for or what it says.
    """
    authorization = request.headers.get("Authorization")
    if authorization is None:
        return None
    found = re.search(
        r"/([^/]+)/([^/]+)/aws4_request, SignedHeaders=([^,]+)", str(authorization)
    )
    assert found is not None
    region, service, covered = found.groups()
    named = {"x-amz-content-sha256"} | (
        {USER_HEADER.lower()} if USER_HEADER in request.headers else set()
    )
    assert named <= {*covered.split(";")}
    return service, region


@pytest.mark.parametrize("user_id", [None, "slack:T1:U1"])
@pytest.mark.parametrize("signing", [None, SIGNING], ids=["unsigned", "signed"])
def test_invoke_gives_the_whole_reply_or_raises_and_leaves_no_refusal_open(
    signing: tuple[str, str] | None, user_id: str | None, monkeypatch
):
    """A failure another try may get past is tried again, up to three times in
    all; any other raises at once. Every try is signed when it is to be, and
    names the user when there is one. Once a reply is given, breaking off in the
    middle is an error to whoever reads it, and sends nothing again."""
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIDEXAMPLE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "example")
    agent = Agent(LINES)
    server = serve(agent)
    client = HttpAgentClient(
        url=f"http://127.0.0.1:{server.server_port}/", signing=signing
    )
    requests: list[AWSPreparedRequest] = []
    responses: list[AWSResponse] = []
    send = URLLib3Session.send

    def sent(session: URLLib3Session, request: AWSPreparedRequest) -> AWSResponse:
        requests.append(request)
        response = send(session, request)
        responses.append(response)
        return response

    def is_whole(result: Result[StreamingBody]) -> bool:
        """Whether a reply is given, and is whole to whoever reads it."""
        if result.raised is not None:
            return False
        with closing(result.return_value) as body:
            try:
                return body.read() == WHOLE
            except ResponseStreamingError:
                return False

    cut_off = Failure(CutOff(LINES[:1]), label="cut midway")
    try:
        runs = run(
            client.invoke,
            kwargs={"payload": {"a": 1}, "session_id": "s-1", "user_id": user_id},
            patches=[
                Patch(URLLib3Session.send, fake=sent, failures=SEND_FAILURES),
                Patch(agent.respond, failures=[*PASSING, *LASTING, cut_off]),
                Patch(time.sleep, fake=lambda _: None),
            ],
            reset=[requests, responses],
        )
        assert is_whole(next(runs))

        def tries(result: Result) -> list[Call]:
            return [call for call in result.calls() if call.function != time.sleep]

        def what_it_gives_is_whole_just_when_the_last_try_went_through(
            result: Result,
        ) -> None:
            assert is_whole(result) == (tries(result)[-1].failure is None)

        def no_refusal_is_left_open(result: Result) -> None:
            given = responses[-1:] if result.raised is None else []
            for response in responses:
                assert response.raw.closed or response in given

        def only_what_another_try_may_get_past_is_tried_again(result: Result) -> None:
            sent = len(result.calls(to=URLLib3Session.send))
            assert sent <= ATTEMPTS
            *before, last = result.failures()
            assert all(each in (*SEND_FAILURES, *PASSING) for each in before)
            if last in (*LASTING, cut_off):
                assert tries(result)[-1].failure is last
            else:
                assert sent == min(len(result.failures()) + 1, ATTEMPTS)

        def a_refusal_raised_says_its_status(result: Result) -> None:
            last = tries(result)[-1].failure
            if last is not None and isinstance(last.effect, Refused | TurnedAway):
                error = result.raised
                assert isinstance(error, ClientError)
                status = error.response["ResponseMetadata"]["HTTPStatusCode"]
                assert status == last.effect.status

        def every_request_names_the_user_and_is_signed_as_asked(
            result: Result,
        ) -> None:
            for request in requests:
                assert (request.headers.get(USER_HEADER), signed_for(request)) == (
                    user_id,
                    signing,
                )

        check(
            runs,
            what_it_gives_is_whole_just_when_the_last_try_went_through,
            no_refusal_is_left_open,
            only_what_another_try_may_get_past_is_tried_again,
            a_refusal_raised_says_its_status,
            every_request_names_the_user_and_is_signed_as_asked,
        )
    finally:
        server.shutdown()
        server.server_close()


def test_a_client_that_has_to_sign_is_not_made_without_credentials():
    missing = Failure(None, label="no credentials")
    for result in run(
        HttpAgentClient,
        kwargs={"url": ENDPOINT, "signing": SIGNING},
        patches=[
            Patch(
                Session.get_credentials,
                fake=lambda _: Credentials("AKIDEXAMPLE", "example"),
                failures=[missing],
            )
        ],
    ):
        if result.failures():
            assert isinstance(result.raised, NoCredentialsError)
        else:
            assert isinstance(result.return_value, HttpAgentClient)
