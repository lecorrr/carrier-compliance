"""Who may call what, and whose data they reach."""

from datetime import timedelta
from typing import Any
from uuid import uuid4

import httpx
import pytest
from fastapi.routing import APIRoute

from carrier_compliance.api.app import ROUTERS, create_app
from carrier_compliance.container import Container
from carrier_compliance.core.access import (
    API_KEY_PERMISSIONS,
    ROLE_PERMISSIONS,
    Permission,
    Role,
)
from samples.world import PRAIRIE_WIND
from tests.support.api import PASSWORD, Client
from tests.support.clock import Clock

pytestmark = pytest.mark.integration

PUBLIC = {
    ("GET", "/health/live"),
    ("GET", "/health/ready"),
    ("POST", "/v1/auth/sign-in"),
    ("POST", "/v1/auth/refresh"),
    ("POST", "/v1/auth/sign-out"),
    ("POST", "/v1/auth/accept-invitation"),
}
SIGNED_IN = {("GET", "/v1/auth/me")}


ROUTES = [route for router in ROUTERS for route in router.routes if isinstance(route, APIRoute)]


def key(route: APIRoute) -> tuple[str, str]:
    (method,) = route.methods or set()
    return method, route.path


def permission_of(route: APIRoute) -> Permission | None:
    for dependency in route.dependant.dependencies:
        permission = getattr(dependency.call, "permission", None)
        if permission is not None:
            return Permission(permission)
    return None


def filled(path: str) -> str:
    for name in ("carrier_id", "certificate_id", "webhook_id", "user_id", "key_id"):
        path = path.replace(f"{{{name}}}", str(uuid4()))
    return path


async def test_the_routes_these_tests_walk_are_the_ones_served(container: Container) -> None:
    served = {
        (method.upper(), path)
        for path, operations in create_app(container).openapi()["paths"].items()
        for method in operations
    }
    assert {key(route) for route in ROUTES} == served
    assert len(served) > 25


def test_every_route_is_public_on_purpose_or_has_a_permission() -> None:
    for route in ROUTES:
        if key(route) not in PUBLIC | SIGNED_IN:
            assert permission_of(route) is not None, f"{key(route)} has no access rule"


async def test_no_route_beyond_the_public_ones_answers_a_stranger(http: httpx.AsyncClient) -> None:
    for route in ROUTES:
        if key(route) in PUBLIC:
            continue
        method, path = key(route)
        for headers in ({}, {"authorization": "Bearer nonsense"}, {"authorization": "Basic eDp5"}):
            response = await http.request(method, filled(path), headers=headers)
            assert response.status_code == 401, f"{method} {path}"
            assert response.json()["code"] == "unauthenticated"
            assert response.headers["www-authenticate"] == "Bearer"


async def test_each_role_reaches_exactly_its_routes(
    admin: Client, compliance: Client, dispatcher: Client
) -> None:
    callers = {Role.ADMIN: admin, Role.COMPLIANCE: compliance, Role.DISPATCHER: dispatcher}
    for role, client in callers.items():
        for route in ROUTES:
            permission = permission_of(route)
            if permission is None:
                continue
            method, path = key(route)
            status = (await client.send(method, filled(path))).status_code
            allowed = permission in ROLE_PERMISSIONS[role]
            assert (status != 403) is allowed, f"{role}: {method} {path} answered {status}"


async def test_an_api_key_has_the_permissions_it_was_given(admin: Client) -> None:
    machine = await admin.api_key(Permission.CARRIERS_READ)
    for route in ROUTES:
        permission = permission_of(route)
        if permission is None:
            continue
        method, path = key(route)
        status = (await machine.send(method, filled(path))).status_code
        assert (status != 403) is (permission is Permission.CARRIERS_READ), f"{method} {path}"


@pytest.mark.parametrize("permission", sorted(set(Permission) - API_KEY_PERMISSIONS))
async def test_some_permissions_are_for_people_only(admin: Client, permission: str) -> None:
    await admin.post("/v1/api-keys", {"name": "x", "permissions": [permission]}, expect=409)


async def test_a_revoked_api_key_stops_working(admin: Client) -> None:
    machine = await admin.api_key(Permission.CARRIERS_READ)
    await machine.get("/v1/carriers")
    (listed,) = await admin.get("/v1/api-keys")
    assert "key" not in listed
    await admin.delete(f"/v1/api-keys/{listed['id']}")
    await machine.get("/v1/carriers", expect=401)
    await admin.delete(f"/v1/api-keys/{listed['id']}", expect=404)


@pytest.fixture
async def belongings(admin: Client) -> dict[str, str]:
    """One object of every kind that has an address."""
    carrier = await admin.add_carrier(PRAIRIE_WIND)
    upload = await admin.post(f"/v1/carriers/{carrier['id']}/certificates", expect=201)
    webhook = await admin.post("/v1/webhooks", {"url": "https://example.com/x"}, expect=201)
    await admin.api_key(Permission.CARRIERS_READ)
    (api_key,) = await admin.get("/v1/api-keys")
    (user,) = await admin.get("/v1/users")
    return {
        "carrier_id": carrier["id"],
        "certificate_id": upload["certificate_id"],
        "webhook_id": webhook["id"],
        "key_id": api_key["id"],
        "user_id": user["id"],
    }


BODIES: dict[tuple[str, str], Any] = {
    ("PATCH", "/v1/users/{user_id}"): {"active": False},
    ("POST", "/v1/certificates/{certificate_id}/accept"): {},
    ("POST", "/v1/certificates/{certificate_id}/reject"): {"note": "no"},
}


async def test_another_broker_finds_none_of_it(
    belongings: dict[str, str], other_broker: Client
) -> None:
    tried = 0
    for route in ROUTES:
        method, path = key(route)
        if "{" not in path:
            continue
        for name, value in belongings.items():
            path = path.replace(f"{{{name}}}", value)
        response = await other_broker.send(method, path, BODIES.get(key(route)))
        assert response.status_code == 404, f"{method} {path} answered {response.status_code}"
        tried += 1
    assert tried >= 11
    assert (await other_broker.get("/v1/carriers"))["items"] == []
    assert await other_broker.get("/v1/webhooks") == []


async def test_a_wrong_password_and_an_unknown_address_look_the_same(
    admin: Client, http: httpx.AsyncClient
) -> None:
    answers = [
        await http.post("/v1/auth/sign-in", json={"email": email, "password": "wrong"})
        for email in (admin.email, "nobody@example.com")
    ]
    assert [response.status_code for response in answers] == [401, 401]
    assert answers[0].json()["detail"] == answers[1].json()["detail"]


async def test_guessing_a_password_is_slowed_down(admin: Client, http: httpx.AsyncClient) -> None:
    for _ in range(9):  # signing in once has used the first of ten attempts
        await http.post("/v1/auth/sign-in", json={"email": admin.email, "password": "guess"})
    response = await http.post(
        "/v1/auth/sign-in", json={"email": admin.email, "password": PASSWORD}
    )
    assert response.status_code == 429
    assert 0 < int(response.headers["retry-after"]) <= 900


async def test_a_refresh_token_works_once(admin: Client, http: httpx.AsyncClient) -> None:
    first = {"refresh_token": admin.refresh_token}
    renewed = await http.post("/v1/auth/refresh", json=first)
    assert renewed.status_code == 200
    # The old one again: someone has a copy, so the new one stops working as well.
    assert (await http.post("/v1/auth/refresh", json=first)).status_code == 401
    second = {"refresh_token": renewed.json()["refresh_token"]}
    assert (await http.post("/v1/auth/refresh", json=second)).status_code == 401


async def test_a_session_ends_by_signing_out_or_by_age(
    admin: Client, http: httpx.AsyncClient, clock: Clock
) -> None:
    other = await Client.sign_in(http, admin.email)
    body = {"refresh_token": admin.refresh_token}
    assert (await http.post("/v1/auth/sign-out", json=body)).status_code == 204
    assert (await http.post("/v1/auth/refresh", json=body)).status_code == 401
    clock.advance(timedelta(days=31))
    aged = {"refresh_token": other.refresh_token}
    assert (await http.post("/v1/auth/refresh", json=aged)).status_code == 401


async def test_access_tokens_run_out(admin: Client, clock: Clock) -> None:
    clock.advance(timedelta(minutes=15))
    await admin.get("/v1/auth/me", expect=401)


async def test_a_deactivated_user_cannot_come_back(
    admin: Client, dispatcher: Client, http: httpx.AsyncClient
) -> None:
    me = await dispatcher.get("/v1/auth/me")
    await admin.patch(f"/v1/users/{me['id']}", {"active": False})
    body = {"refresh_token": dispatcher.refresh_token}
    assert (await http.post("/v1/auth/refresh", json=body)).status_code == 401
    response = await http.post(
        "/v1/auth/sign-in", json={"email": dispatcher.email, "password": PASSWORD}
    )
    assert response.status_code == 401


async def test_the_last_admin_cannot_lock_everyone_out(admin: Client) -> None:
    me = await admin.get("/v1/auth/me")
    for change in ({"active": False}, {"role": "dispatcher"}):
        await admin.patch(f"/v1/users/{me['id']}", change, expect=409)
    await admin.patch(f"/v1/users/{me['id']}", {}, expect=422)


async def test_an_invitation_works_once_and_expires(
    admin: Client, http: httpx.AsyncClient, clock: Clock
) -> None:
    body = {"email": f"{uuid4().hex}@example.com", "role": "dispatcher"}
    invited = await admin.post("/v1/users", body, expect=201)
    accept = {"invitation": invited["invitation"], "password": PASSWORD}
    short = {**accept, "password": "short"}
    assert (await http.post("/v1/auth/accept-invitation", json=short)).status_code == 422
    assert (await http.post("/v1/auth/accept-invitation", json=accept)).status_code == 204
    assert (await http.post("/v1/auth/accept-invitation", json=accept)).status_code == 401

    late = await admin.post(
        "/v1/users", {"email": f"{uuid4().hex}@example.com", "role": "admin"}, expect=201
    )
    clock.advance(timedelta(days=3))
    accept["invitation"] = late["invitation"]
    assert (await http.post("/v1/auth/accept-invitation", json=accept)).status_code == 401


async def test_an_email_address_belongs_to_one_user(admin: Client, other_broker: Client) -> None:
    body = {"email": admin.email.upper(), "role": "dispatcher"}
    await other_broker.post("/v1/users", body, expect=409)
