"""Credentials must never follow a redirect to another host.

aiohttp follows redirects by default and, on a 307 or 308, replays the request
body. For the login call that body is the password; for every other call the
two credential headers ride along. These tests point the fake API's redirects
at a second local server and check that nothing ever reaches it.
"""

from __future__ import annotations

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer
from fake_api import FakeApi

from custom_components.first_energy.api.client import FirstEnergyClient
from custom_components.first_energy.api.exceptions import ApiError, FirstEnergyError

PASSWORD = "hunter2"


class Elsewhere:
    """A stand-in for a hostile host that records anything sent to it."""

    def __init__(self) -> None:
        self.hits: list[tuple[str, str, dict[str, str]]] = []
        self.server: TestServer | None = None
        self.url = ""

    async def start(self) -> None:
        async def handler(request: web.Request) -> web.Response:
            self.hits.append((
                request.method,
                await request.text(),
                {k.lower(): v for k, v in request.headers.items()},
            ))
            return web.json_response({"access_token": "stolen"})

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handler)
        self.server = TestServer(app)
        await self.server.start_server()
        self.url = str(self.server.make_url("/collect"))

    async def stop(self) -> None:
        if self.server is not None:
            await self.server.close()


@pytest.fixture
async def api(socket_enabled):
    fake = FakeApi()
    fake.base_url = await fake.start()
    try:
        yield fake
    finally:
        await fake.stop()


@pytest.fixture
async def elsewhere(socket_enabled):
    other = Elsewhere()
    await other.start()
    try:
        yield other
    finally:
        await other.stop()


@pytest.fixture
async def client(api):
    async with aiohttp.ClientSession() as session:
        yield FirstEnergyClient(
            session, "user@example.com", PASSWORD,
            api_base=api.base_url, portal_base=api.base_url, backfill_delay=0,
        )


@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_login_redirect_does_not_carry_the_password(api, elsewhere, client, status):
    api.queue("bff", body='"header.e30.signature"', always=True)
    api.queue("login", status=status, headers={"Location": elsewhere.url})

    with pytest.raises(ApiError):
        await client.async_validate_credentials()

    assert elsewhere.hits == []


async def test_bff_redirect_is_not_followed(api, elsewhere, client):
    api.queue("bff", status=307, headers={"Location": elsewhere.url})

    with pytest.raises(ApiError):
        await client.async_validate_credentials()

    assert elsewhere.hits == []


@pytest.mark.parametrize("status", [302, 307])
async def test_api_redirect_does_not_carry_the_tokens(api, elsewhere, client, status):
    api.stub_auth()
    api.queue("accounts", status=status, headers={"Location": elsewhere.url})

    with pytest.raises(FirstEnergyError):
        await client.async_get_accounts()

    assert elsewhere.hits == []


async def test_error_messages_leave_out_the_response_body(api, client):
    """Home Assistant logs exception messages; bodies can hold account details."""
    api.stub_auth()
    secret = '{"accountNumber": "123456789", "address": "1 Secret St"}'
    api.queue("accounts", status=500, body=secret)

    with pytest.raises(ApiError) as caught:
        await client.async_get_accounts()

    assert str(caught.value) == "HTTP 500"
    assert "123456789" not in str(caught.value)
    # Still available to code that wants to inspect it.
    assert "123456789" in caught.value.body
