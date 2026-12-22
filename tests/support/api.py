from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import httpx

from carrier_compliance.core.access import Permission, Role
from carrier_compliance.entrypoints.ops import create_broker

PASSWORD = "seven green trucks parked"


@dataclass
class Client:
    """One signed-in caller."""

    http: httpx.AsyncClient
    token: str
    refresh_token: str = ""
    email: str = ""

    @classmethod
    async def of_new_broker(cls, http: httpx.AsyncClient, owner_url: str) -> "Client":
        email = f"admin-{uuid4().hex[:10]}@example.com"
        created = await create_broker(owner_url, "Cedar Gate Freight Brokers", email)
        return await cls._accept(http, email, created["invitation"])

    @classmethod
    async def _accept(cls, http: httpx.AsyncClient, email: str, invitation: str) -> "Client":
        response = await http.post(
            "/v1/auth/accept-invitation", json={"invitation": invitation, "password": PASSWORD}
        )
        assert response.status_code == 204, response.text
        return await cls.sign_in(http, email)

    @classmethod
    async def sign_in(cls, http: httpx.AsyncClient, email: str) -> "Client":
        response = await http.post("/v1/auth/sign-in", json={"email": email, "password": PASSWORD})
        assert response.status_code == 200, response.text
        tokens = response.json()
        return cls(http, tokens["access_token"], tokens["refresh_token"], email)

    async def colleague(self, role: Role) -> "Client":
        email = f"{role}-{uuid4().hex[:10]}@example.com"
        invited = await self.post("/v1/users", {"email": email, "role": role}, expect=201)
        return await self._accept(self.http, email, invited["invitation"])

    async def api_key(self, *permissions: Permission) -> "Client":
        body = {"name": "TMS", "permissions": list(permissions)}
        created = await self.post("/v1/api-keys", body, expect=201)
        return Client(self.http, created["key"])

    async def send(self, method: str, path: str, body: Any = None) -> httpx.Response:
        return await self.http.request(
            method, path, json=body, headers={"authorization": f"Bearer {self.token}"}
        )

    async def get(self, path: str, expect: int = 200) -> Any:
        return self._checked(await self.send("GET", path), expect)

    async def post(self, path: str, body: Any = None, expect: int = 200) -> Any:
        return self._checked(await self.send("POST", path, body), expect)

    async def put(self, path: str, body: Any, expect: int = 200) -> Any:
        return self._checked(await self.send("PUT", path, body), expect)

    async def patch(self, path: str, body: Any, expect: int = 200) -> Any:
        return self._checked(await self.send("PATCH", path, body), expect)

    async def delete(self, path: str, expect: int = 204) -> Any:
        return self._checked(await self.send("DELETE", path), expect)

    async def add_carrier(self, usdot_number: int) -> Any:
        return await self.post("/v1/carriers", {"usdot_number": usdot_number}, expect=201)

    @staticmethod
    def _checked(response: httpx.Response, expect: int) -> Any:
        assert response.status_code == expect, f"{response.status_code}: {response.text}"
        return response.json() if response.content else None


async def upload(form: dict[str, Any], data: bytes) -> httpx.Response:
    """What a browser does with the form: the fields first, the file last."""
    async with httpx.AsyncClient() as http:
        return await http.post(
            form["url"],
            data=form["fields"],
            files={"file": ("certificate.pdf", data, "application/pdf")},
        )
