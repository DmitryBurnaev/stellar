"""Provider adapters read server metadata without making real API calls."""

import httpx
import pytest

from src.modules import providers


async def test_selectel_fetches_servers_and_tag_membership(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/tags"):
            return httpx.Response(200, json=[{"name": "prod", "scalets": [42]}])
        return httpx.Response(
            200,
            json=[
                {
                    "ctid": 42,
                    "name": "web",
                    "status": "started",
                    "public_address": {"address": "192.0.2.1"},
                    "location": "test",
                }
            ],
        )

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "src.modules.providers.httpx.AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs),
    )
    result = await providers.fetch_servers(providers.ProviderType.SELECTEL_VDS, "test-token")
    assert result[0].external_id == "42"
    assert result[0].tags == ("prod",)
    assert result[0].ip_address == "192.0.2.1"
    assert all(request.headers["X-Token"] == "test-token" for request in seen)


async def test_digitalocean_fetches_each_page(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.params["type"] == "gpus":
            return httpx.Response(200, json={"droplets": [], "links": {}})
        page = int(request.url.params["page"])
        return httpx.Response(
            200,
            json={
                "droplets": [
                    {
                        "id": page,
                        "name": f"host-{page}",
                        "status": "active",
                        "tags": [],
                        "networks": {"v4": []},
                    }
                ],
                "links": {"pages": {"next": "https://untrusted.invalid/"} if page == 1 else {}},
            },
        )

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "src.modules.providers.httpx.AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(handle), **kwargs),
    )
    result = await providers.fetch_servers(providers.ProviderType.DIGITALOCEAN, "test-token")
    assert [item.external_id for item in result] == ["1", "2"]
    assert all(request.url.host == "api.digitalocean.com" for request in seen)


async def test_selectel_cloud_does_not_claim_to_support_import() -> None:
    with pytest.raises(ValueError, match="not available"):
        await providers.fetch_servers(providers.ProviderType.SELECTEL_CLOUD, "test-token")


def test_provider_addresses_are_validated_and_normalized() -> None:
    item = providers.ProviderServer("1", "server", "active", "2001:0db8::1", (), {})
    assert item.ip_address == "2001:db8::1"
    with pytest.raises(ValueError):
        providers.ProviderServer("2", "server", "active", "not-an-ip", (), {})
