"""HTTP transport for an agent addressed by URL: a Gateway target, or AGENT_URL."""

from __future__ import annotations

import socket
import time
from collections.abc import Mapping
from contextlib import closing

import botocore.session
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from botocore.exceptions import BotoCoreError, NoCredentialsError
from botocore.httpsession import URLLib3Session
from botocore.parsers import ResponseParserFactory
from botocore.response import StreamingBody
from botocore.retries.standard import (
    ExponentialBackoff,
    RetryPolicy,
    StandardRetryConditions,
)

from app.agent_logic import build_invoke_headers, is_success
from app.env_logic import Signing
from app.http_agent_logic import (
    Refusal,
    error_of,
    invocation_url,
    response_to_parse,
    retry_context,
)


class Signer:
    """Signs requests with SigV4, using the AWS credential chain."""

    def __init__(self, session: botocore.session.Session, signing: Signing) -> None:
        """
        Find the credentials.

        Args:
            session (botocore.session.Session): Finds them.
            signing (Signing): What to sign for.

        Raises:
            NoCredentialsError: If there are none.
        """
        credentials = session.get_credentials()
        if credentials is None:
            raise NoCredentialsError
        self._credentials: Credentials = credentials
        self._signing = signing

    def sign(self, request: AWSRequest) -> None:
        """
        Sign a request, with credentials that are still good.

        Args:
            request (AWSRequest): The request, which gets the signature.
        """
        SigV4Auth(
            self._credentials.get_frozen_credentials(),
            self._signing.service,
            self._signing.region,
        ).add_auth(request)


class HttpAgentClient:
    """POSTs Welt's AG-UI runs to an agent's URL.

    Credential refresh, SigV4, HTTP streaming, error parsing, and the standard
    retry policy come from botocore. Retries stop once the stream is returned,
    so consuming part of a reply can never cause the turn to be sent again.
    """

    def __init__(self, *, url: str, signing: Signing | None) -> None:
        """
        Prepare the client.

        Args:
            url (str): The agent's base URL; requests go to its
                `/invocations`.
            signing (Signing | None): What to sign each request for with
                SigV4, or None to send the requests unsigned.
        """
        session = botocore.session.get_session()
        self._signer = None if signing is None else Signer(session, signing)
        self._url = invocation_url(url)
        # A request goes out as its headers and then its body. Without this, as
        # boto3's own clients set it, the body can wait for the agent's side to
        # acknowledge the headers.
        self._http = URLLib3Session(
            timeout=60, socket_options=[(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)]
        )
        # A Gateway forwards Runtime's HTTP response unchanged, and an agent
        # served elsewhere answers the same way. The error shape and the
        # retryable session-conflict error come from the Runtime model.
        self._operation = session.get_service_model(
            "bedrock-agentcore"
        ).operation_model("InvokeAgentRuntime")
        self._parser = ResponseParserFactory().create_parser("rest-json")
        self._retry = RetryPolicy(StandardRetryConditions(), ExponentialBackoff())

    def invoke(
        self, payload: bytes, *, session_id: str, user_id: str | None
    ) -> StreamingBody:
        """
        Send a run, again where the retry policy says so.

        Args:
            payload (bytes): The request body.
            session_id (str): The runtimeSessionId.
            user_id (str | None): The runtimeUserId, or None for nobody.

        Returns:
            StreamingBody: The reply's open SSE body.

        Raises:
            BotoCoreError: If the agent could not be reached.
            ClientError: If the agent refused.
        """
        attempt = 0
        while True:
            attempt += 1
            answer = self._send(payload, session_id=session_id, user_id=user_id)
            if isinstance(answer, StreamingBody):
                return answer
            context = retry_context(attempt, answer, self._operation)
            if not self._retry.should_retry(context):
                raise error_of(answer)
            time.sleep(self._retry.compute_retry_delay(context))

    def _send(
        self, payload: bytes, *, session_id: str, user_id: str | None
    ) -> StreamingBody | Refusal | BotoCoreError:
        """Send a run once, and give the open reply or what went wrong."""
        request = AWSRequest(
            method="POST",
            url=self._url,
            data=payload,
            headers=build_invoke_headers(
                payload, session_id=session_id, user_id=user_id
            ),
        )
        if self._signer is not None:
            self._signer.sign(request)
        request.stream_output = True
        try:
            response = self._http.send(request.prepare())
        except BotoCoreError as error:
            return error
        if is_success(response.status_code):
            return StreamingBody(response.raw, response.headers.get("content-length"))
        with closing(response.raw):
            body = response.content
        return self._read_refusal(response.status_code, response.headers, body)

    def _read_refusal(
        self, status: int, headers: Mapping[str, str], body: bytes
    ) -> Refusal:
        """Read an answer other than success as botocore reads the Runtime's."""
        parsed = self._parser.parse(
            response_to_parse(headers=headers, status=status, body=body),
            self._operation.output_shape,
        )
        return Refusal(status, headers, parsed)
