"""HTTP transport for an agent addressed by URL: a Gateway target, or AGENT_URL."""

from __future__ import annotations

import hashlib
import json
import socket
import time

import botocore.session
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.exceptions import BotoCoreError, ClientError, NoCredentialsError
from botocore.httpsession import URLLib3Session
from botocore.parsers import ResponseParserFactory
from botocore.response import StreamingBody
from botocore.retries.standard import (
    ExponentialBackoff,
    RetryContext,
    RetryPolicy,
    StandardRetryConditions,
)


class HttpAgentClient:
    """POST Welt's AG-UI run to an agent's URL.

    Credential refresh, SigV4, HTTP streaming, error parsing, and the standard
    retry policy come from botocore. Retries stop once the stream is returned,
    so consuming part of a reply can never cause the turn to be sent again.
    """

    def __init__(self, *, url: str, signing: tuple[str, str] | None) -> None:
        """
        Prepare the client.

        Args:
            url (str): The agent's base URL; requests go to its
                `/invocations`.
            signing (tuple[str, str] | None): The service name and region
                to sign each request for with SigV4, using the AWS credential
                chain, or None to send the requests unsigned.
        """
        session = botocore.session.get_session()
        self._credentials = None
        if signing is not None:
            self._credentials = session.get_credentials()
            if self._credentials is None:
                raise NoCredentialsError
        self._signing = signing
        self._url = url.rstrip("/") + "/invocations"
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
        self, *, payload: dict, session_id: str, user_id: str | None
    ) -> StreamingBody:
        """Send a turn or interrupt response and return its open SSE body."""
        payload_bytes = json.dumps(payload).encode("utf-8")
        # Lambda Web Functions take the payload hash from this header rather
        # than reading the body, and reject a signed request without it; to
        # any other SigV4 service it is the hash the signature covers anyway.
        payload_hash = hashlib.sha256(payload_bytes).hexdigest()
        attempt = 0
        while True:
            attempt += 1
            request = AWSRequest(
                method="POST",
                url=self._url,
                data=payload_bytes,
                headers={
                    "Content-Type": "application/json",
                    "Accept": "text/event-stream",
                    "X-Amzn-Bedrock-AgentCore-Runtime-Session-Id": session_id,
                    "X-Amz-Content-SHA256": payload_hash,
                    # A turn on nobody's behalf names no user.
                    **(
                        {}
                        if user_id is None
                        else {"X-Amzn-Bedrock-AgentCore-Runtime-User-Id": user_id}
                    ),
                },
            )
            if self._signing is not None and self._credentials is not None:
                service, region = self._signing
                SigV4Auth(
                    self._credentials.get_frozen_credentials(), service, region
                ).add_auth(request)
            request.stream_output = True
            try:
                response = self._http.send(request.prepare())
            except BotoCoreError as error:
                context = RetryContext(attempt, caught_exception=error)
                if not self._retry.should_retry(context):
                    raise
            else:
                if 200 <= response.status_code < 300:
                    return StreamingBody(
                        response.raw, response.headers.get("content-length")
                    )
                try:
                    parsed = self._parser.parse(
                        {
                            "headers": response.headers,
                            "status_code": response.status_code,
                            "body": response.content,
                        },
                        self._operation.output_shape,
                    )
                finally:
                    response.raw.close()
                context = RetryContext(
                    attempt,
                    operation_model=self._operation,
                    parsed_response=parsed,
                    http_response=response,
                )
                if not self._retry.should_retry(context):
                    raise ClientError(parsed, "InvokeAgent")
            time.sleep(self._retry.compute_retry_delay(context))
