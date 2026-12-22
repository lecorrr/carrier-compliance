"""A customer's webhook endpoint for the local stack. It checks signatures the way the public
description says, without using this project's own code."""

import base64
import hashlib
import hmac
import json
import threading
import time
from collections.abc import Iterable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Self

from scripts.stack import expect


class Receiver:
    def __init__(self) -> None:
        self.secret = ""
        self.answers: list[int] = []  # given first, in this order; afterwards 204
        self.events: list[dict[str, Any]] = []
        self.message_ids: list[str] = []
        self.correlation_ids: set[str] = set()
        self.all_signed = True
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}/hook"

    def __enter__(self) -> Self:
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *_details: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def seen(self) -> set[tuple[int, str]]:
        return {(event["data"]["usdot_number"], event["data"]["status"]) for event in self.events}

    def wait_for(self, wanted: Iterable[tuple[int, str]], *, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not set(wanted) <= self.seen():
            missing = set(wanted) - self.seen()
            expect(time.monotonic() < deadline, f"no event arrived for {missing}")
            time.sleep(0.2)

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["content-length"]))
                receiver.message_ids.append(self.headers["webhook-id"])
                status = receiver.answers.pop(0) if receiver.answers else 204
                if status < 300:
                    receiver._accept(body, dict(self.headers.items()))
                self.send_response(status)
                self.end_headers()

            def log_message(self, *_arguments: object) -> None:
                return

        return Handler

    def _accept(self, body: bytes, headers: dict[str, str]) -> None:
        lowered = {name.lower(): value for name, value in headers.items()}
        signed = f"{lowered['webhook-id']}.{lowered['webhook-timestamp']}.".encode() + body
        key = base64.b64decode(self.secret.removeprefix("whsec_"))
        expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
        self.all_signed &= lowered["webhook-signature"] == f"v1,{expected}"
        self.correlation_ids.add(lowered.get("x-correlation-id", ""))
        self.events.append(json.loads(body))
