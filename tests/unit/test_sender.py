import socket
from collections.abc import Sequence

import httpx
import pytest
import respx

from carrier_compliance.outbound.sender import Resolver, SendResult, WebhookSender

PUBLIC = "93.184.215.14"


def answers(*addresses: str) -> Resolver:
    async def resolve(_host: str, _port: int) -> Sequence[str]:
        return addresses

    return resolve


async def post(resolver: Resolver, url: str = "https://hooks.example.com/in?x=1") -> SendResult:
    async with httpx.AsyncClient() as http:
        return await WebhookSender(http, resolver=resolver).post(url, b"{}", {"webhook-id": "1"})


@respx.mock
async def test_the_request_goes_to_the_address_that_was_checked() -> None:
    route = respx.post(f"https://{PUBLIC}/in?x=1").respond(204)
    assert await post(answers(PUBLIC)) == SendResult(True, "HTTP 204")
    request = route.calls.last.request
    assert request.headers["host"] == "hooks.example.com"
    assert request.extensions["sni_hostname"] == "hooks.example.com"
    assert request.headers["webhook-id"] == "1"


@pytest.mark.parametrize(
    "addresses",
    [
        ("127.0.0.1",),  # inside Lambda, port 9001 here is the runtime's own API
        ("169.254.169.254",),
        ("10.0.0.5",),
        ("192.168.0.70",),
        ("100.64.0.1",),
        ("::1",),
        ("fd00:ec2::254",),
        ("::ffff:127.0.0.1",),
        (PUBLIC, "10.0.0.5"),
        (),
    ],
)
@respx.mock
async def test_addresses_that_are_not_public_are_refused(addresses: tuple[str, ...]) -> None:
    route = respx.route()
    assert await post(answers(*addresses)) == SendResult(False, "address refused")
    assert not route.called


@respx.mock
@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (httpx.Response(500), SendResult(False, "HTTP 500")),
        (
            httpx.Response(302, headers={"location": "http://127.0.0.1"}),
            SendResult(False, "HTTP 302"),
        ),
        (httpx.ReadTimeout("slow"), SendResult(False, "ReadTimeout")),
        (httpx.ConnectError("refused"), SendResult(False, "ConnectError")),
    ],
)
async def test_failures_are_results_and_not_exceptions(
    answer: httpx.Response | Exception, expected: SendResult
) -> None:
    respx.post(host=PUBLIC).mock(side_effect=[answer])
    assert await post(answers(PUBLIC)) == expected


async def test_a_name_that_does_not_exist() -> None:
    async def resolve(_host: str, _port: int) -> Sequence[str]:
        raise socket.gaierror

    assert await post(resolve) == SendResult(False, "name not found")
