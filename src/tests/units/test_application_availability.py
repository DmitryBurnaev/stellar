"""HTTP responses and connection failures determine application availability."""

import httpx
import pytest

from src.modules.tasks import application_available


@pytest.mark.parametrize("status,expected", [(200, True), (302, True), (404, False), (503, False)])
async def test_application_http_status(status: int, expected: bool) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(status))
    async with httpx.AsyncClient(transport=transport) as client:
        assert await application_available(client, "https://example.test") is expected


async def test_application_connection_failure() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unreachable", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as client:
        assert not await application_available(client, "https://example.test")
