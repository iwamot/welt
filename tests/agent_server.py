"""An agent on this machine, served over HTTP for the tests that send to one."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple


class Whole(NamedTuple):
    """The agent's reply, streamed whole."""

    lines: list[bytes]


class Refused(NamedTuple):
    """The agent's refusal, with the error Runtime's model gives it."""

    status: int
    code: str


class TurnedAway(NamedTuple):
    """A refusal by an agent served elsewhere, or by a proxy in front of it."""

    status: int
    content_type: str
    body: bytes


class CutOff(NamedTuple):
    """The agent's reply, broken off after so many lines."""

    lines: list[bytes]


class Ended(NamedTuple):
    """The agent's reply, ended after so many lines by closing the connection.

    Sent without chunks, a response ends where the connection does, so the
    break is no error to HTTP.
    """

    lines: list[bytes]


class Stalled(NamedTuple):
    """The agent's reply, stopped after so many lines for so many seconds."""

    lines: list[bytes]
    seconds: float


Answer = Whole | Refused | TurnedAway | CutOff | Ended | Stalled


class Agent:
    """The agent: what it answers each request with."""

    def __init__(self, lines: list[bytes]) -> None:
        self.lines = lines

    def respond(self) -> Answer:
        return Whole(self.lines)


def serve(agent: Agent) -> ThreadingHTTPServer:
    """Serve the agent's /invocations until the server is shut down."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        # An answer's parts go out as they are written, not held back until
        # Welt's side acknowledges the last.
        disable_nagle_algorithm = True

        def log_message(self, format: str, *args: object) -> None:
            # The requests are the test's own; logging them adds nothing.
            pass

        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            match agent.respond():
                case Refused(status=status, code=code):
                    body = json.dumps({"message": code}).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("X-Amzn-ErrorType", code)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                case TurnedAway(status=status, content_type=content_type, body=body):
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                case Whole(lines=lines):
                    self._stream(lines)
                    self.wfile.write(b"0\r\n\r\n")
                case CutOff(lines=lines):
                    self._stream(lines)
                    self.close_connection = True
                case Stalled(lines=lines, seconds=seconds):
                    self._stream(lines)
                    time.sleep(seconds)
                    self.close_connection = True
                case Ended(lines=lines):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(b"".join(line + b"\n" for line in lines))
                    self.close_connection = True

        def _stream(self, lines: list[bytes]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for line in lines:
                chunk = line + b"\n"
                self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            self.wfile.flush()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
