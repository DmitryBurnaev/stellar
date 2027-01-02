"""Build a server's monitoring snapshot from independently collected observations."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import isfinite
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Sequence

    from src.db.models import ServerCheck

Metric = Literal["cpu", "memory", "disk"]
Source = Literal["SSH", "DigitalOcean", "Stellar Agent"]
METRICS: tuple[Metric, ...] = ("cpu", "memory", "disk")
STALE_AFTER = timedelta(minutes=90)


@dataclass(frozen=True)
class Measurement:
    metric: Metric
    percent: float
    sampled_at: datetime
    source: Source
    used: int | None = None
    total: int | None = None
    approximate: bool = False


@dataclass(frozen=True)
class Connectivity:
    state: str
    tone: str
    checked_at: datetime | None = None


@dataclass(frozen=True)
class AgentStatus:
    signal: Connectivity
    version: str = ""
    generated_at: datetime | None = None
    age_seconds: int = 0
    stale: bool = False
    ttl_seconds: int = 0

    @property
    def overdue_at(self) -> datetime | None:
        return self.signal.checked_at + STALE_AFTER if self.signal.checked_at else None


@dataclass(frozen=True)
class Monitoring:
    measurements: dict[Metric, Measurement]
    ssh: Connectivity
    provider: Connectivity | None
    provider_errors: tuple[str, ...]
    now: datetime
    agent: AgentStatus | None = None

    def stale(self, timestamp: datetime) -> bool:
        return self.now - timestamp > STALE_AFTER


def timestamp(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        result = float(value)
    except OverflowError:
        return None
    return result if isfinite(result) else None


def mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def cpu(value: object, at: datetime, source: Source) -> Measurement | None:
    percent = number(value)
    if percent is None or not 0 <= percent <= 100:
        return None
    return Measurement("cpu", percent, at, source)


def usage(
    metric: Metric,
    total: object,
    used: object,
    at: datetime,
    source: Source,
    *,
    approximate: bool = False,
) -> Measurement | None:
    size, occupied = number(total), number(used)
    if size is None or occupied is None or not 0 <= occupied <= size or size == 0:
        return None
    return Measurement(
        metric, 100 * (occupied / size), at, source, int(occupied), int(size), approximate
    )


def ssh_measurements(result: dict[str, Any], finished_at: datetime) -> list[Measurement]:
    sections = mapping(result.get("sections"))
    times = mapping(result.get("ssh_sampled_at"))
    source: Source = "Stellar Agent" if result.get("agent") else "SSH"
    samples = [cpu(sections.get("cpu"), timestamp(times.get("cpu")) or finished_at, source)]
    for metric in METRICS[1:]:
        values = sections.get(metric)
        if not isinstance(values, dict):
            continue
        size = number(values.get("total"))
        available = number(values.get("available"))
        approximate = metric == "disk" and "used" not in values
        if metric == "disk" and not approximate:
            used = values["used"]
        else:
            used = size - available if size is not None and available is not None else None
        samples.append(
            usage(
                metric,
                size,
                used,
                timestamp(times.get(metric)) or finished_at,
                source,
                approximate=approximate,
            )
        )
    return [sample for sample in samples if sample is not None]


def digitalocean_measurements(telemetry: dict[str, Any]) -> list[Measurement]:
    values = mapping(telemetry.get("measurements"))
    cpu_data = mapping(values.get("cpu"))
    at = timestamp(cpu_data.get("sampled_at"))
    samples = [cpu(cpu_data.get("value"), at, "DigitalOcean")] if at else []
    pairs: tuple[tuple[Metric, str, str], ...] = (
        ("memory", "memory_total", "memory_available"),
        ("disk", "filesystem_size", "filesystem_free"),
    )
    for metric, size_key, free_key in pairs:
        total, free = mapping(values.get(size_key)), mapping(values.get(free_key))
        total_at, free_at = timestamp(total.get("sampled_at")), timestamp(free.get("sampled_at"))
        size, available = number(total.get("value")), number(free.get("value"))
        if (
            total_at is not None
            and free_at is not None
            and abs(total_at - free_at) <= timedelta(minutes=3)
            and size is not None
            and available is not None
        ):
            samples.append(
                usage(metric, size, size - available, min(total_at, free_at), "DigitalOcean")
            )
    return [sample for sample in samples if sample is not None]


def ssh_connectivity(check: "ServerCheck | None") -> Connectivity:
    if check is None:
        return Connectivity("Not checked", "unknown")
    at = timestamp(check.finished_at or check.started_at)
    if check.status in ("queued", "running"):
        return Connectivity(check.status.capitalize(), "pending", at)
    result = check.result or {}
    if result.get("available") is True or check.status in ("succeeded", "partial"):
        return Connectivity("Reachable", "ok", timestamp(result.get("ssh_checked_at")) or at)
    return Connectivity("Check failed", "issue", at)


def agent_status(checks: "Sequence[ServerCheck]", alias: str, now: datetime) -> AgentStatus:
    attempts = sorted(
        (
            check
            for check in checks
            if check.kind in ("ssh", "inventory")
            and check.finished_at
            and (check.result or {}).get("agent_alias") == alias
        ),
        key=lambda check: timestamp(check.finished_at) or now,
        reverse=True,
    )
    if not attempts:
        return AgentStatus(Connectivity("Not checked", "unknown"))
    last = next(
        (
            mapping(check.result.get("agent"))
            for check in attempts
            if check.result and check.result.get("agent")
        ),
        {},
    )
    received = timestamp(last.get("received_at"))
    generated = timestamp(last.get("generated_at"))
    if not received or not generated:
        return AgentStatus(Connectivity("Check failed", "issue"))
    if attempts[0].status == "failed":
        signal = Connectivity("Check failed", "issue", received)
    elif now - received > STALE_AFTER:
        signal = Connectivity("Overdue", "unknown", received)
    else:
        signal = Connectivity("Reachable", "ok", received)
    age = max(
        int((now - generated).total_seconds()),
        last["age_seconds"] + max(0, int((now - received).total_seconds())),
    )
    return AgentStatus(
        signal,
        last["agent_version"],
        generated,
        age,
        last["stale"] or age >= last["ttl_seconds"],
        last["ttl_seconds"],
    )


def server_monitoring(
    checks: "Sequence[ServerCheck]",
    *,
    droplet: tuple[int, str] | None = None,
    agent_alias: str | None = None,
    now: datetime | None = None,
) -> Monitoring:
    """Adapt stored snapshots and select one observation per metric."""
    current = timestamp(now) or datetime.now(UTC)
    ssh = next((check for check in checks if check.kind == "ssh"), None)
    provider = Connectivity("Not checked", "unknown") if droplet else None
    provider_errors: tuple[str, ...] = ()
    provider_attempt_at: datetime | None = None
    measurements: dict[Metric, Measurement] = {}
    for check in checks:
        if check.kind != "ssh" or check.status in ("queued", "running") or not check.result:
            continue
        finished_at = timestamp(check.finished_at)
        if finished_at is None:
            continue
        samples = ssh_measurements(check.result, finished_at)
        telemetry = check.result.get("provider_telemetry")
        if (
            droplet is not None
            and isinstance(telemetry, dict)
            and (telemetry.get("provider_id"), telemetry.get("external_id")) == droplet
        ):
            checked_at = timestamp(telemetry.get("checked_at")) or finished_at
            if provider_attempt_at is None or checked_at > provider_attempt_at:
                provider_attempt_at = checked_at
                provider_errors = tuple(
                    dict.fromkeys(
                        error
                        for error in mapping(telemetry.get("errors")).values()
                        if isinstance(error, str)
                    )
                )
            state = telemetry.get("status")
            if (
                state in ("new", "active", "off", "archive")
                and provider is not None
                and (provider.checked_at is None or checked_at > provider.checked_at)
            ):
                tone = {"active": "ok", "new": "pending"}.get(state, "issue")
                provider = Connectivity(state.capitalize(), tone, checked_at)
            samples.extend(digitalocean_measurements(telemetry))
        for sample in samples:
            old = measurements.get(sample.metric)
            if sample.sampled_at <= current and (
                old is None or measurement_rank(sample) > measurement_rank(old)
            ):
                measurements[sample.metric] = sample
    if provider is not None and provider.checked_at is None and provider_attempt_at is not None:
        provider = Connectivity("Unavailable", "unknown", provider_attempt_at)
    agent = agent_status(checks, agent_alias, current) if agent_alias else None
    return Monitoring(
        measurements, ssh_connectivity(ssh), provider, provider_errors, current, agent
    )


def measurement_rank(sample: Measurement) -> tuple[bool, datetime, bool]:
    return not sample.approximate, sample.sampled_at, sample.source != "DigitalOcean"
