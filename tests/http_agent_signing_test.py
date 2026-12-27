"""A request to an agent behind IAM is signed, and not sent without credentials."""

import botocore.session
import pytest
from botocore.awsrequest import AWSPreparedRequest, AWSResponse
from botocore.credentials import Credentials
from botocore.exceptions import NoCredentialsError
from botocore.httpsession import URLLib3Session
from urllib3 import HTTPResponse

from app.http_agent_service import HttpAgentClient

URL = "https://agent.example"
SIGNING = ("bedrock-agentcore", "us-west-2")


@pytest.mark.parametrize("signing", [None, SIGNING])
def test_a_request_is_signed_when_asked_to(
    signing: tuple[str, str] | None, monkeypatch: pytest.MonkeyPatch
):
    sent: list[AWSPreparedRequest] = []

    def send(_http: URLLib3Session, request: AWSPreparedRequest) -> AWSResponse:
        sent.append(request)
        return AWSResponse(request.url, 200, {}, HTTPResponse(body=b""))

    def credentials(_session: botocore.session.Session) -> Credentials:
        return Credentials("AKIDEXAMPLE", "example")

    monkeypatch.setattr(URLLib3Session, "send", send)
    monkeypatch.setattr(botocore.session.Session, "get_credentials", credentials)

    client = HttpAgentClient(url=URL, signing=signing)
    client.invoke(payload={}, session_id="s-1", user_id="u-1")

    [request] = sent
    authorization = str(request.headers.get("Authorization", ""))
    if signing is None:
        assert authorization == ""
    else:
        assert "/us-west-2/bedrock-agentcore/aws4_request" in authorization
        # Who the turn is for cannot be changed on the way.
        assert "x-amzn-bedrock-agentcore-runtime-user-id" in authorization


def test_an_agent_to_sign_for_is_refused_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(
        botocore.session.Session, "get_credentials", lambda _session: None
    )

    with pytest.raises(NoCredentialsError):
        HttpAgentClient(url=URL, signing=SIGNING)
