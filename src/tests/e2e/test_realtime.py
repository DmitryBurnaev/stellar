"""Verify WebSocket authorization and notifications through a real server."""

import os
from urllib.parse import urlparse

import httpx
import pytest
from redis import Redis
from websockets.typing import Origin
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import connect

from src.tests.e2e.test_api_access import Harness

pytest_plugins = ("src.tests.e2e.test_api_access",)

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.getenv("RUN_API_E2E") != "1" or os.getenv("RUN_REDIS_E2E") != "1",
        reason="Set RUN_API_E2E=1 and RUN_REDIS_E2E=1 to test live WebSockets",
    ),
]


def test_websocket_origin_notifications_and_revocation(harness: Harness) -> None:
    realtime_harness = harness
    account = realtime_harness.accounts["superuser"]
    with httpx.Client(
        base_url=realtime_harness.client.base_url,
        headers={"Origin": str(realtime_harness.client.base_url).rstrip("/")},
        trust_env=False,
    ) as browser:
        assert (
            browser.post(
                "/login", data={"username": account.name, "password": account.password}
            ).status_code
            == 303
        )
        url = urlparse(str(realtime_harness.client.base_url))
        target = f"ws://{url.netloc}/ws/inventory"
        headers = {"Cookie": "; ".join(f"{key}={value}" for key, value in browser.cookies.items())}
        with pytest.raises(InvalidStatus):
            with connect(
                target, origin=Origin("http://untrusted.test"), additional_headers=headers
            ):
                pass
        try:
            with connect(
                target, origin=Origin(f"http://{url.netloc}"), additional_headers=headers
            ) as ws:
                assert ws.recv(timeout=10) == "changed"
                with Redis.from_url(os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")) as redis:
                    redis.publish("stellar:inventory:changed", "changed")
                assert ws.recv(timeout=10) == "changed"
                realtime_harness.update_account(account, ())
                with pytest.raises(ConnectionClosed):
                    for _ in range(20):
                        ws.recv(timeout=10)
        finally:
            realtime_harness.update_account(account, (), superuser=True)


def test_websocket_requires_inventory_grant(harness: Harness) -> None:
    account = harness.accounts["admin_panel"]
    url = urlparse(str(harness.client.base_url))
    target = f"ws://{url.netloc}/ws/inventory"
    origin = Origin(f"http://{url.netloc}")
    with pytest.raises(InvalidStatus):
        with connect(target, origin=origin):
            pass
    with httpx.Client(
        base_url=harness.client.base_url,
        headers={"Origin": str(harness.client.base_url).rstrip("/")},
        trust_env=False,
    ) as browser:
        assert (
            browser.post(
                "/login", data={"username": account.name, "password": account.password}
            ).status_code
            == 303
        )
        headers = {"Cookie": "; ".join(f"{key}={value}" for key, value in browser.cookies.items())}
        with pytest.raises(InvalidStatus):
            with connect(target, origin=origin, additional_headers=headers):
                pass
        try:
            harness.update_account(account, ("can_view_inventory",))
            with connect(target, origin=origin, additional_headers=headers) as ws:
                assert ws.recv(timeout=10) == "changed"
                harness.update_account(account, ())
                with pytest.raises(ConnectionClosed):
                    for _ in range(20):
                        ws.recv(timeout=10)
        finally:
            harness.update_account(account, ("can_access_admin",))


def test_server_events_deliver_updates_and_revoke_access(harness: Harness) -> None:
    provider = harness.query("INSERT INTO providers (name) VALUES ('SSE test') RETURNING id")[0][
        "id"
    ]
    server = harness.query(
        "INSERT INTO servers (name, ssh_alias, provider_id) VALUES ('sse-test', 'sse-test', :provider) RETURNING id",
        provider=provider,
    )[0]["id"]
    path = f"/servers/{server}/events"
    assert harness.client.get(path, follow_redirects=False).status_code == 303
    account = harness.accounts["admin_panel"]
    with httpx.Client(
        base_url=harness.client.base_url,
        headers={"Origin": str(harness.client.base_url).rstrip("/")},
        trust_env=False,
        timeout=10,
    ) as browser:
        assert (
            browser.post(
                "/login", data={"username": account.name, "password": account.password}
            ).status_code
            == 303
        )
        assert browser.get(path).status_code == 403
        try:
            harness.update_account(account, ("can_view_inventory",))
            assert browser.get("/servers/999999999/events").status_code == 404
            with browser.stream("GET", path) as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                lines = response.iter_lines()
                assert next(lines) == "data: changed"
                with Redis.from_url(os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")) as redis:
                    redis.publish("stellar:inventory:changed", "changed")
                assert any(line == "data: changed" for line in lines)
                harness.update_account(account, ())
                assert any(line == "event: unauthorized" for line in lines)
        finally:
            harness.update_account(account, ("can_access_admin",))
