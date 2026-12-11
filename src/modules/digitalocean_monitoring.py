"""Read a bounded DigitalOcean droplet status and monitoring snapshot."""

import asyncio
import math
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

METRICS = (
    "cpu",
    "load_1",
    "load_5",
    "load_15",
    "memory_total",
    "memory_available",
    "filesystem_size",
    "filesystem_free",
)
API = "https://api.digitalocean.com/v2"


def points(series: dict[str, Any], start: float, end: float) -> list[tuple[float, float]]:
    """Reject non-finite, out-of-window and malformed provider samples."""
    result = []
    for pair in series.get("values", []):
        try:
            timestamp, value = float(pair[0]), float(pair[1])
        except (ValueError, TypeError, IndexError, KeyError):
            continue
        if math.isfinite(timestamp) and math.isfinite(value) and start <= timestamp <= end:
            result.append((timestamp, value))
    return sorted(result)


def gauge(
    series: list[dict[str, Any]], start: float, end: float, *, root: bool = False
) -> dict[str, Any] | None:
    candidates = []
    for item in series:
        if root and item.get("metric", {}).get("mountpoint") != "/":
            continue
        samples = points(item, start, end)
        if samples and samples[-1][1] >= 0:
            candidates.append(samples[-1])
    if not candidates:
        return None
    timestamp, value = max(candidates)
    return {"value": value, "sampled_at": datetime.fromtimestamp(timestamp, UTC).isoformat()}


def cpu_usage(series: list[dict[str, Any]], start: float, end: float) -> dict[str, Any] | None:
    """Calculate utilization from counter deltas at two shared sample times."""
    counters = []
    for item in series:
        mode = item.get("metric", {}).get("mode")
        if mode not in {"idle", "user", "system", "nice", "iowait", "irq", "softirq", "steal"}:
            continue
        samples = dict(points(item, start, end))
        if len(samples) < 2:
            return None
        counters.append((mode, samples))
    if not any(mode == "idle" for mode, _ in counters) or not any(
        mode != "idle" for mode, _ in counters
    ):
        return None
    timestamps = set.intersection(*(set(samples) for _, samples in counters))
    if len(timestamps) < 2:
        return None
    earlier, later = sorted(timestamps)[-2:]
    deltas = [(mode, samples[later] - samples[earlier]) for mode, samples in counters]
    if any(delta < 0 for _, delta in deltas):
        return None
    total = sum(delta for _, delta in deltas)
    idle = sum(delta for mode, delta in deltas if mode == "idle")
    if total <= 0:
        return None
    return {
        "value": round(100 * (1 - idle / total), 1),
        "sampled_at": datetime.fromtimestamp(later, UTC).isoformat(),
    }


def safe_error(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in (401, 403):
            return f"DigitalOcean API access denied (HTTP {code}); check token scopes."
        if code == 429:
            return "DigitalOcean API rate limit reached (HTTP 429)."
        return f"DigitalOcean API request failed (HTTP {code})."
    if isinstance(exc, httpx.TimeoutException):
        return "DigitalOcean API request timed out."
    if isinstance(exc, httpx.RequestError):
        return "DigitalOcean API connection failed."
    return "DigitalOcean returned an invalid response."


async def fetch_droplet_telemetry(droplet_id: str, token: str) -> dict[str, Any]:
    if not droplet_id.isascii() or not droplet_id.isdecimal():
        raise ValueError("Invalid DigitalOcean droplet ID")
    now = datetime.now(UTC)
    start = now - timedelta(minutes=15)
    params = {
        "host_id": droplet_id,
        "start": str(int(start.timestamp())),
        "end": str(int(now.timestamp())),
    }
    result: dict[str, Any] = {"checked_at": now.isoformat(), "measurements": {}, "errors": {}}
    async with httpx.AsyncClient(
        timeout=15,
        follow_redirects=False,
        trust_env=False,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:

        async def get(path: str, query: dict[str, str] | None = None) -> dict[str, Any]:
            response = await client.get(f"{API}{path}", params=query)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("Invalid API response")
            return payload

        responses = await asyncio.gather(
            get(f"/droplets/{droplet_id}"),
            *(get(f"/monitoring/metrics/droplet/{metric}", params) for metric in METRICS),
            return_exceptions=True,
        )
    for name, response in zip(("status", *METRICS), responses, strict=True):
        if isinstance(response, BaseException):
            if not isinstance(response, Exception):
                raise response
            result["errors"][name] = safe_error(response)
            continue
        try:
            if name == "status":
                status = response["droplet"]["status"]
                if status not in {"new", "active", "off", "archive"}:
                    raise ValueError("Invalid droplet status")
                result["status"] = status
                continue
            if response["status"] != "success" or not isinstance(response["data"]["result"], list):
                raise ValueError("Invalid metric response")
            series = response["data"]["result"]
            measurement = (
                cpu_usage(series, start.timestamp(), now.timestamp())
                if name == "cpu"
                else gauge(
                    series, start.timestamp(), now.timestamp(), root=name.startswith("filesystem_")
                )
            )
            if measurement is not None:
                result["measurements"][name] = measurement
        except (ValueError, TypeError, KeyError, AttributeError):
            result["errors"][name] = "DigitalOcean returned an invalid response."
    return result
