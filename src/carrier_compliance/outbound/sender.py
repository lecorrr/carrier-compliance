"""Posts webhooks to addresses that customers chose.

Such an address is untrusted. Inside Lambda, http://127.0.0.1:9001 is the runtime's own API and
169.254.0.0/16 holds platform endpoints, so only public addresses are called. The name is
resolved once and the connection goes to the address that was checked, which closes the gap a
second lookup would leave open (DNS rebinding).
"""

import asyncio
import ipaddress
import socket
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass

import httpx

_TIMEOUT = httpx.Timeout(10, connect=5)

type Resolver = Callable[[str, int], Awaitable[Sequence[str]]]


class AddressRefusedError(Exception):
    """The endpoint's address is not a public one."""


@dataclass(frozen=True, slots=True)
class SendResult:
    ok: bool
    summary: str


async def resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(address[0]) for *_, address in found]


class WebhookSender:
    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        resolver: Resolver = resolve,
        allow_private_addresses: bool = False,
    ) -> None:
        self._http = http
        self._resolver = resolver
        self._allow_private_addresses = allow_private_addresses

    async def post(self, url: str, body: bytes, headers: Mapping[str, str]) -> SendResult:
        target = httpx.URL(url)
        try:
            address = await self._public_address(target)
            async with self._http.stream(
                "POST",
                target.copy_with(host=address),
                content=body,
                headers={
                    **headers,
                    "host": target.netloc.decode(),
                    "content-type": "application/json",
                },
                # The certificate is still checked against the name, not the address.
                extensions={"sni_hostname": target.host},
                timeout=_TIMEOUT,
                follow_redirects=False,
            ) as response:
                return SendResult(response.is_success, f"HTTP {response.status_code}")
        except AddressRefusedError:
            return SendResult(False, "address refused")
        except socket.gaierror:
            return SendResult(False, "name not found")
        except httpx.TransportError as error:
            return SendResult(False, type(error).__name__)

    async def _public_address(self, target: httpx.URL) -> str:
        port = target.port or (443 if target.scheme == "https" else 80)
        addresses = await self._resolver(target.host, port)
        if self._allow_private_addresses:
            return addresses[0]
        # One private address among several is enough to refuse: which one a connection would
        # use is not ours to choose.
        if not addresses or not all(ipaddress.ip_address(item).is_global for item in addresses):
            raise AddressRefusedError(target.host)
        return addresses[0]
