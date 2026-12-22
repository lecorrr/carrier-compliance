"""Breaks the local stack on purpose, one part at a time, and shows what a broker and the
person on call would see. Every drill checks its outcome, so a change that makes the system
less robust fails here.

    python -m scripts.drill                    all of them, about three minutes
    python -m scripts.drill federal-outage     only this one
"""

import argparse
import asyncio
import contextlib
import io
import json
import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import asyncpg
import boto3
import httpx

from carrier_compliance.core.ids import new_id
from carrier_compliance.services.checks import US_EASTERN
from samples.certificates import draw, good_sheet
from samples.world import HARBOR_POINT, PRAIRIE_WIND, SILVER_CREEK
from scripts.deploy import cdk
from scripts.local import DATABASE, FEDERAL_PORT, connect_as_admin, use_emulator
from scripts.receiver import Receiver
from scripts.smoke import Session, connect, send_certificate, sign_up
from scripts.stack import Failed, Stack, expect


class Lab:
    """One broker on the local stack, and the tools to break and to look."""

    def __init__(self, stack: Stack, http: httpx.Client) -> None:
        self.stack = stack
        self.session = Session(http)
        self.started = time.monotonic()
        self._logs_from_ms = int(time.time() * 1000)
        self._sqs = boto3.client("sqs")
        self._logs = boto3.client("logs")
        self.broker_id = sign_up(stack, self.session)

    def say(self, text: str) -> None:
        print(f"  {time.monotonic() - self.started:6.1f} s  {text}")

    def add_carrier(self, usdot_number: int) -> str:
        body = {"usdot_number": usdot_number}
        carrier = self.session.call("POST", "/v1/carriers", body, status=201)
        return f"/v1/carriers/{carrier['id']}"

    def wait_until_checked(self, path: str, *, seconds: float) -> str:
        checked = self.session.wait_for(
            path, lambda carrier: carrier["status"] != "unchecked", seconds=seconds
        )
        return str(checked["status"])

    def federal_fault(self, fault: str) -> None:
        url = f"http://127.0.0.1:{FEDERAL_PORT}/_fault"
        httpx.put(url, json={"fault": fault}).raise_for_status()

    def send(self, queue: str, body: str) -> None:
        self._sqs.send_message(QueueUrl=self.stack.outputs[f"{queue}QueueUrl"], MessageBody=body)

    def dead_letters(self, queue: str) -> int:
        answer = self._sqs.get_queue_attributes(
            QueueUrl=self.stack.outputs[f"{queue}DeadLettersUrl"],
            AttributeNames=["ApproximateNumberOfMessages"],
        )
        return int(answer["Attributes"]["ApproximateNumberOfMessages"])

    def replay_dead_letters(self, queue: str) -> None:
        """The same as 'Start DLQ redrive' in the AWS console."""
        url = self.stack.outputs[f"{queue}DeadLettersUrl"]
        answer = self._sqs.get_queue_attributes(QueueUrl=url, AttributeNames=["QueueArn"])
        self._sqs.start_message_move_task(SourceArn=answer["Attributes"]["QueueArn"])

    def drop_dead_letters(self, queue: str) -> None:
        self._sqs.purge_queue(QueueUrl=self.stack.outputs[f"{queue}DeadLettersUrl"])

    def live_version(self) -> str:
        """The version of the API that gets the traffic."""
        answer = boto3.client("lambda").get_alias(
            FunctionName="carrier-compliance-local-api", Name="live"
        )
        return answer["FunctionVersion"]

    @contextlib.contextmanager
    def client_that_keeps_calling(self) -> Iterator[Counter[int]]:
        """Counts what a client gets that calls the API five times a second."""
        answers: Counter[int] = Counter()
        is_over = threading.Event()

        def call() -> None:
            while not is_over.wait(0.2):
                answers[self.session.http.get("/health/ready").status_code] += 1

        client = threading.Thread(target=call)
        client.start()
        try:
            yield answers
        finally:
            is_over.set()
            client.join()

    def logged(self, function: str, message: str) -> list[dict[str, Any]]:
        """This drill's log lines of one function that contain the text."""
        answer = self._logs.filter_log_events(
            logGroupName=f"/aws/lambda/carrier-compliance-local-{function}",
            startTime=self._logs_from_ms,
        )
        lines = [item["message"] for item in answer["events"] if message in item["message"]]
        return [json.loads(line) for line in lines if line.startswith("{")]

    def wait(self, met: Callable[[], bool], what: str, *, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not met():
            expect(time.monotonic() < deadline, f"not within {seconds:.0f} s: {what}")
            time.sleep(0.5)


def federal_outage(lab: Lab) -> None:
    """The federal data portal is down while a carrier is added."""
    lab.federal_fault("down")
    path = lab.add_carrier(PRAIRIE_WIND)
    lab.say("portal down, carrier added: the API accepts it as before")
    lab.wait(lambda: bool(lab.logged("check", "put back")), "the check fails", seconds=30)
    (line, *_) = lab.logged("check", "put back")
    lab.say(f"check put back, next attempt in {line['next_attempt_in_s']} s: {line['message']}")
    status = lab.session.call("GET", path)["status"]
    expect(status == "unchecked", status)
    expect(lab.dead_letters("Checks") == 0, "a message was given up")
    lab.say("the carrier reads 'unchecked', nothing was given up")
    lab.federal_fault("none")
    lab.say("portal back")
    lab.say(f"checked without help: {lab.wait_until_checked(path, seconds=90)}")


def renamed_column(lab: Lab) -> None:
    """The portal renames a column. Retrying cannot help, and guessing would be worse."""
    lab.federal_fault("column_renamed")
    path = lab.add_carrier(SILVER_CREEK)
    lab.say("column renamed, carrier added")
    lab.wait(lambda: lab.dead_letters("Checks") == 1, "a dead letter", seconds=60)
    (line, *_) = lab.logged("check", "message failed")
    lab.say(f"in the dead-letter queue, where the alarm is: {line['exception'].splitlines()[-1]}")
    status = lab.session.call("GET", path)["status"]
    expect(status == "unchecked", status)
    lab.say("the carrier reads 'unchecked' and not 'not registered'")
    lab.federal_fault("none")
    lab.replay_dead_letters("Checks")
    lab.say("column name fixed, dead letters replayed")
    lab.say(f"checked: {lab.wait_until_checked(path, seconds=60)}")
    expect(lab.dead_letters("Checks") == 0, "a dead letter is left")


def poison_message(lab: Lab) -> None:
    """Something that is not a check request lands in the queue."""
    lab.send("Checks", '{"usdot_numbers": "everything"}')
    path = lab.add_carrier(PRAIRIE_WIND)
    lab.say("a broken message sent, then a carrier added")
    lab.say(f"the carrier is checked as usual: {lab.wait_until_checked(path, seconds=30)}")
    lab.wait(lambda: lab.dead_letters("Checks") == 1, "a dead letter", seconds=60)
    attempts = [line["attempt"] for line in lab.logged("check", "message failed")]
    lab.say(f"the broken one is in the dead-letter queue after attempts {attempts}")
    lab.drop_dead_letters("Checks")
    lab.say("looked at and dropped")


def repeated_upload_event(lab: Lab) -> None:
    """S3 announces the same upload three times. A reading costs money, so it happens once."""
    path = lab.add_carrier(PRAIRIE_WIND)
    lab.wait_until_checked(path, seconds=30)
    sheet = good_sheet(datetime.now(tz=US_EASTERN).date())
    certificate = send_certificate(lab.session, path.rsplit("/", 1)[1], draw(sheet))
    expect(certificate["status"] == "accepted", certificate)
    lab.say("certificate uploaded, read and accepted")
    prefix = f"certificates/{lab.broker_id}/{certificate['id']}"
    found = boto3.client("s3").list_object_versions(
        Bucket=lab.stack.outputs["BucketName"], Prefix=prefix
    )
    (stored,) = found["Versions"]
    event = {"detail": {"object": {"key": stored["Key"], "version-id": stored["VersionId"]}}}
    for _ in range(2):
        lab.send("Certificates", json.dumps(event))
    lab.wait(lambda: len(lab.logged("certificate", "already read")) == 2, "two skips", seconds=30)
    lab.say("the same event twice more: both skipped, 'already read'")
    again = lab.session.call("GET", f"/v1/certificates/{certificate['id']}")
    expect(again == certificate, again)
    lab.say("the certificate is unchanged")


def receiver_down(lab: Lab) -> None:
    """A customer's webhook endpoint answers 503 for a while."""
    with Receiver() as receiver:
        receiver.answers = [503]
        hook = lab.session.call("POST", "/v1/webhooks", {"url": receiver.url}, status=201)
        receiver.secret = hook["signing_secret"]
        lab.add_carrier(HARBOR_POINT)
        lab.wait(lambda: len(receiver.message_ids) == 1, "a first attempt", seconds=30)
        lab.say("first attempt answered with 503")
        receiver.wait_for({(HARBOR_POINT, "blocked")}, seconds=60)
        lab.say("second attempt accepted")
        expect(len(set(receiver.message_ids)) == 1, receiver.message_ids)
        expect(receiver.all_signed, "a signature did not match")
        lab.say("both carried the same webhook-id, so the receiver can tell a repeat")
        path = f"/v1/webhooks/{hook['id']}/deliveries"
        (delivery,) = lab.session.wait_for(path, lambda items: items[0]["state"] == "delivered")
        lab.say(f"delivery log: {delivery['state']}, {delivery['attempts']} attempts")


def database_down(lab: Lab) -> None:
    """PostgreSQL ends every connection and accepts no new one."""
    asyncio.run(_as_admin(_close_database))
    try:
        answer = lab.session.http.get("/health/ready")
        expect(answer.status_code == 503, answer.text)
        lab.say(f"database closed: ready answers 503, {answer.json()['checks']}")
        lab.session.call("GET", "/health/live")
        problem = lab.session.call("GET", "/v1/carriers", status=503)
        lab.say(f"the API answers 503 '{problem['code']}' and not an error of its own")
        lab.send("Checks", json.dumps({"usdot_numbers": [PRAIRIE_WIND]}))
        lab.wait(lambda: bool(lab.logged("check", "attempt")), "the check fails", seconds=30)
        lab.say("a check fails and goes back to its queue")
    finally:
        asyncio.run(_as_admin(_open_database))
    lab.session.wait_for("/health/ready", lambda ready: ready["status"] == "ok", seconds=10)
    lab.session.call("GET", "/v1/carriers")
    lab.say("database open: the API works again at once, nothing was restarted")
    expect(lab.dead_letters("Checks") == 0, "a message was given up")


def crash_after_commit(lab: Lab) -> None:
    """The process dies after saving a change and before announcing it."""
    event_id = new_id()
    with Receiver() as receiver:
        hook = lab.session.call("POST", "/v1/webhooks", {"url": receiver.url}, status=201)
        receiver.secret = hook["signing_secret"]

        async def leave_behind(_admin: asyncpg.Connection) -> None:
            connection = await connect_as_admin(DATABASE)
            await connection.execute(
                "INSERT INTO outbox_events (id, broker_id, type, data, correlation_id, "
                "occurred_at) VALUES ($1, $2, 'carrier.compliance_changed', $3, 'drill', $4)",
                event_id,
                lab.broker_id,
                json.dumps({"usdot_number": PRAIRIE_WIND, "status": "blocked"}),
                datetime.now(tz=UTC),
            )
            await connection.close()

        asyncio.run(_as_admin(leave_behind))
        lab.say("a saved event that nobody announced")
        answer = boto3.client("lambda").invoke(
            FunctionName="carrier-compliance-local-routine",
            Payload=json.dumps({"job": "publish_outbox"}),
        )
        published = json.loads(answer["Payload"].read())["events"]
        expect(published >= 1, published)
        lab.say("the half-hourly job, started by hand here, publishes it")
        receiver.wait_for({(PRAIRIE_WIND, "blocked")}, seconds=30)
        expect(receiver.message_ids == [str(event_id)], receiver.message_ids)
        lab.say("it reached the webhook, once")


def broken_release(lab: Lab) -> None:
    """A release with a typo in a setting goes out while a client keeps calling."""
    version = lab.live_version()
    with lab.client_that_keeps_calling() as answers:
        went_through = _release(federal_base_url="http//127.0.0.1")
        expect(not went_through, "the broken release went through; make up repairs it")
        lab.say("released, refused and undone")
    (*_, line) = lab.logged("release", "new version is not ready")
    lab.say(f"the new version was asked and said: {line['reason'][:100]}")
    expect(set(answers) == {200}, answers)
    lab.say(f"the client called {answers.total()} times and always got an answer")
    expect(lab.live_version() == version, lab.live_version())
    path = lab.add_carrier(PRAIRIE_WIND)
    lab.say(
        f"version {version} still answers, checks work: {lab.wait_until_checked(path, seconds=30)}"
    )


def _release(**settings: str) -> bool:
    with contextlib.redirect_stdout(io.StringIO()):
        try:
            cdk("deploy", "carrier-compliance-local-service", stage="local", context=settings)
        except SystemExit:
            return False
    return True


async def _as_admin(work: Callable[[asyncpg.Connection], Awaitable[None]]) -> None:
    connection = await connect_as_admin()
    try:
        await work(connection)
    finally:
        await connection.close()


async def _close_database(admin: asyncpg.Connection) -> None:
    await admin.execute(f"ALTER DATABASE {DATABASE} ALLOW_CONNECTIONS false")
    await admin.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = $1", DATABASE
    )


async def _open_database(admin: asyncpg.Connection) -> None:
    await admin.execute(f"ALTER DATABASE {DATABASE} ALLOW_CONNECTIONS true")


DRILLS: dict[str, Callable[[Lab], None]] = {
    drill.__name__.replace("_", "-"): drill
    for drill in (
        federal_outage,
        renamed_column,
        poison_message,
        repeated_upload_event,
        receiver_down,
        database_down,
        crash_after_commit,
        broken_release,
    )
}


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("drill", nargs="?", choices=list(DRILLS))
    chosen = parser.parse_args().drill
    use_emulator()
    stack = Stack("local")
    for name, drill in DRILLS.items() if chosen is None else [(chosen, DRILLS[chosen])]:
        print(f"{name}: {(drill.__doc__ or '').strip()}")
        with connect(stack) as http:
            lab = Lab(stack, http)
            try:
                drill(lab)
            except (Failed, httpx.HTTPError) as error:
                raise SystemExit(f"FAIL  {name}: {error}") from error
            finally:
                lab.federal_fault("none")
        print()


if __name__ == "__main__":
    main()
