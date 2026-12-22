"""Checks a deployed stack from the outside, one line per step.

    python -m scripts.smoke --stage local
    python -m scripts.smoke --stage prod

On AWS it only looks and changes nothing. On the local stack it plays through the whole product
with invented carriers.
"""

import argparse
import os
import secrets
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from importlib.metadata import version
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from carrier_compliance.services.checks import US_EASTERN
from samples.certificates import draw, draw_scan, good_sheet
from samples.world import BLUE_MESA, HARBOR_POINT, PRAIRIE_WIND, STONE_BRIDGE, UNKNOWN
from scripts.local import use_emulator
from scripts.receiver import Receiver
from scripts.stack import Failed, Stack, expect


@dataclass
class Session:
    http: httpx.Client
    token: str = ""
    correlation_id: str = field(default_factory=lambda: f"smoke-{uuid4().hex[:12]}")

    def call(self, method: str, path: str, body: Any = None, *, status: int = 200) -> Any:
        headers = {"x-correlation-id": self.correlation_id}
        if self.token:
            headers["authorization"] = f"Bearer {self.token}"
        response = self.http.request(method, path, json=body, headers=headers)
        if response.status_code != status:
            raise Failed(f"{method} {path}: {response.status_code} {response.text[:300]}")
        return response.json() if response.content else None

    def wait_for(self, path: str, met: Callable[[Any], bool], *, seconds: float = 60) -> Any:
        deadline = time.monotonic() + seconds
        while True:
            answer = self.call("GET", path)
            if met(answer):
                return answer
            if time.monotonic() > deadline:
                raise Failed(f"{path} did not change within {seconds:.0f} s: {answer}")
            time.sleep(0.5)


@contextmanager
def step(name: str) -> Iterator[None]:
    started = time.monotonic()
    try:
        yield
    except (Failed, httpx.HTTPError) as error:
        print(f"FAIL  {name}: {error}")
        raise SystemExit(1) from error
    print(f"ok    {name} ({time.monotonic() - started:.1f} s)")


def connect(stack: Stack) -> httpx.Client:
    """The emulator tells its APIs apart by host name, and *.localhost does not resolve
    everywhere, so there the name travels in the header."""
    url = stack.api_url
    if endpoint := os.environ.get("AWS_ENDPOINT_URL"):
        return httpx.Client(base_url=endpoint, headers={"host": urlsplit(url).netloc}, timeout=30)
    return httpx.Client(base_url=url, timeout=30)


def sign_up(stack: Stack, session: Session) -> str:
    """Returns the new broker's id."""
    email = f"smoke-{uuid4().hex[:10]}@example.com"
    password = secrets.token_urlsafe(24)
    created = stack.operate({"action": "create_broker", "name": "Smoke test", "admin_email": email})
    accept = {"invitation": created["invitation"], "password": password}
    session.call("POST", "/v1/auth/accept-invitation", accept, status=204)
    tokens = session.call("POST", "/v1/auth/sign-in", {"email": email, "password": password})
    session.token = tokens["access_token"]
    return str(created["broker_id"])


def add(session: Session, usdot_number: int, expected: str) -> dict[str, Any]:
    carrier = session.call("POST", "/v1/carriers", {"usdot_number": usdot_number}, status=201)
    path = f"/v1/carriers/{carrier['id']}"
    checked: dict[str, Any] = session.wait_for(path, lambda item: item["status"] != "unchecked")
    expect(checked["status"] == expected, f"{checked['status']}: {checked['findings']}")
    return checked


def send_certificate(session: Session, carrier_id: str, data: bytes) -> dict[str, Any]:
    form = session.call("POST", f"/v1/carriers/{carrier_id}/certificates", status=201)
    stored = httpx.post(
        form["url"],
        data=form["fields"],
        files={"file": ("certificate.pdf", data, "application/pdf")},
        timeout=30,
    )
    expect(stored.status_code == 204, f"storage: {stored.status_code} {stored.text[:300]}")
    done = ("accepted", "needs_review")
    path = f"/v1/certificates/{form['certificate_id']}"
    certificate: dict[str, Any] = session.wait_for(path, lambda item: item["status"] in done)
    return certificate


def check_everywhere(session: Session) -> None:
    """Changes nothing, so it can run against the real stack after every release."""
    with step("the API is up, reaches its database and table, and is this version"):
        ready = session.call("GET", "/health/ready")
        expect(ready["version"] == version("carrier-compliance"), ready)
    with step("a stranger is refused"):
        session.call("GET", "/v1/carriers", status=401)


def check_product(stack: Stack, session: Session) -> None:
    today = datetime.now(tz=US_EASTERN).date()
    with step("a broker is created, its admin accepts the invitation and signs in"):
        sign_up(stack, session)
    with Receiver() as receiver:
        with step("a webhook is registered"):
            hook = session.call("POST", "/v1/webhooks", {"url": receiver.url}, status=201)
            receiver.secret = hook["signing_secret"]
        with step("a carrier in good standing only misses its certificate"):
            prairie = add(session, PRAIRIE_WIND, "review")
        with step("its certificate is read, matched with the federal filing and accepted"):
            data = draw(good_sheet(today))
            certificate = send_certificate(session, prairie["id"], data)
            expect(certificate["status"] == "accepted", certificate)
            path = f"/v1/carriers/{prairie['id']}"
            session.wait_for(path, lambda item: item["status"] == "clear")
        with step("a scan without text waits for a person"):
            blue_mesa = add(session, BLUE_MESA, "review")
            scan = send_certificate(session, blue_mesa["id"], draw_scan())
            expect(scan["status"] == "needs_review", scan)
        with step("a broker posing as a carrier is blocked"):
            add(session, HARBOR_POINT, "blocked")
        with step("a carrier that only the closed register lists waits for a person"):
            findings = add(session, STONE_BRIDGE, "review")["findings"]
            messages = " ".join(item["message"] for item in findings)
            expect("closed in May 2026, showed an active authority" in messages, findings)
        with step("a number nobody has is blocked"):
            findings = add(session, UNKNOWN, "blocked")["findings"]
            expect("not_registered" in {item["code"] for item in findings}, findings)
        with step("every change arrived at the webhook, signed and with the same trace"):
            wanted = {(PRAIRIE_WIND, "clear"), (HARBOR_POINT, "blocked"), (BLUE_MESA, "review")}
            receiver.wait_for(wanted, seconds=60)
            expect(receiver.all_signed, "a signature did not match")
            expect(session.correlation_id in receiver.correlation_ids, receiver.correlation_ids)
        with step("the delivery log agrees"):
            deliveries = session.call("GET", f"/v1/webhooks/{hook['id']}/deliveries")
            expect({item["state"] for item in deliveries} == {"delivered"}, deliveries)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", choices=("local", "prod"), required=True)
    stage = parser.parse_args().stage
    if stage == "local":
        use_emulator()
    stack = Stack(stage)
    with connect(stack) as http:
        session = Session(http)
        check_everywhere(session)
        if stage == "local":
            check_product(stack, session)
    print(f"all good; correlation id {session.correlation_id}")


if __name__ == "__main__":
    main()
