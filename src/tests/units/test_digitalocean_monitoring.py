"""DigitalOcean monitoring reads and normalizes provider responses."""

from datetime import UTC, datetime

import httpx
import pytest

from src.modules import digitalocean_monitoring as monitoring


async def test_droplet_telemetry_extracts_recent_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    now = int(datetime.now(UTC).timestamp())
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v2/droplets/42":
            return httpx.Response(200, json={"droplet": {"status": "active"}})
        metric = request.url.path.rsplit("/", 1)[-1]
        labels = {"host_id": "42"}
        if metric.startswith("filesystem_"):
            labels["mountpoint"] = "/"
        if metric == "cpu":
            series = [
                {"metric": {"mode": "idle"}, "values": [[now - 120, "100"], [now - 60, "145"]]},
                {"metric": {"mode": "user"}, "values": [[now - 120, "10"], [now - 60, "25"]]},
            ]
        else:
            series = [{"metric": labels, "values": [[now - 60, "50"]]}]
        return httpx.Response(200, json={"status": "success", "data": {"result": series}})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "src.modules.digitalocean_monitoring.httpx.AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(handle), **kw),
    )
    result = await monitoring.fetch_droplet_telemetry("42", "secret-token")
    assert result["status"] == "active"
    assert result["measurements"]["cpu"]["value"] == 25.0
    assert result["measurements"]["filesystem_free"]["value"] == 50
    assert result["errors"] == {}
    assert len(requests) == 9
    assert all(request.url.host == "api.digitalocean.com" for request in requests)
    assert all(request.headers["authorization"] == "Bearer secret-token" for request in requests)
    assert "secret-token" not in repr(result)


async def test_metrics_missing_and_permission_errors_do_not_hide_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/droplets/42":
            return httpx.Response(200, json={"droplet": {"status": "off"}})
        if request.url.path.endswith("/cpu"):
            return httpx.Response(403, json={"message": "secret-token"})
        return httpx.Response(200, json={"status": "success", "data": {"result": []}})

    original = httpx.AsyncClient
    monkeypatch.setattr(
        "src.modules.digitalocean_monitoring.httpx.AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(handle), **kw),
    )
    result = await monitoring.fetch_droplet_telemetry("42", "secret-token")
    assert result["status"] == "off"
    assert result["measurements"] == {}
    assert "HTTP 403" in result["errors"]["cpu"]
    assert "secret-token" not in repr(result)


def test_cpu_rejects_counter_resets_and_stale_or_non_root_samples() -> None:
    now = datetime.now(UTC).timestamp()
    series = [
        {"metric": {"mode": "idle"}, "values": [[now - 120, "50"], [now - 60, "40"]]},
        {"metric": {"mode": "user"}, "values": [[now - 120, "10"], [now - 60, "20"]]},
    ]
    assert monitoring.cpu_usage(series, now - 900, now) is None
    assert (
        monitoring.cpu_usage(
            [{"metric": {"mode": "idle"}, "values": [[now - 120, "10"], [now - 60, "20"]]}],
            now - 900,
            now,
        )
        is None
    )
    assert (
        monitoring.gauge(
            [{"metric": {"mountpoint": "/data"}, "values": [[now - 60, "30"]]}],
            now - 900,
            now,
            root=True,
        )
        is None
    )
    assert (
        monitoring.gauge(
            [{"metric": {}, "values": [[now - 1000, "30"], [now - 30, "NaN"]]}], now - 900, now
        )
        is None
    )


@pytest.mark.parametrize("droplet_id", ["../alerts", "１２３", "-1", ""])
async def test_invalid_droplet_id_rejected(droplet_id: str) -> None:
    with pytest.raises(ValueError, match="Invalid DigitalOcean"):
        await monitoring.fetch_droplet_telemetry(droplet_id, "secret")
