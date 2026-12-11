from datetime import UTC, datetime, timedelta

from src.db.models import ServerCheck
from src.modules.monitoring import server_monitoring

NOW = datetime(2026, 12, 11, 12, tzinfo=UTC)
DROPLET = (1, "42")


def test_selects_each_metric_independently_and_rejects_an_old_droplet_binding() -> None:
    ssh_at = NOW - timedelta(minutes=5)
    sample_at = NOW - timedelta(minutes=1)
    check = ServerCheck(
        kind="ssh",
        status="partial",
        finished_at=NOW,
        result={
            "available": True,
            "sections": {
                "cpu": 12,
                "memory": {"total": 1024, "available": 768},
                "disk": {"total": 4096, "used": 2048, "available": 1024},
            },
            "ssh_sampled_at": {"cpu": ssh_at.isoformat(), "memory": sample_at.isoformat()},
            "provider_telemetry": {
                "provider_id": 1,
                "external_id": "42",
                "status": "active",
                "checked_at": sample_at.isoformat(),
                "measurements": {
                    "cpu": {"value": 0.0, "sampled_at": sample_at.isoformat()},
                    "memory_total": {"value": 1024, "sampled_at": sample_at.isoformat()},
                    "memory_available": {"value": 512, "sampled_at": sample_at.isoformat()},
                },
            },
        },
    )
    monitor = server_monitoring([check], droplet=DROPLET, now=NOW)
    assert monitor.ssh.state == "Reachable"
    assert monitor.provider is not None and monitor.provider.state == "Active"
    assert monitor.measurements["cpu"].percent == 0
    assert monitor.measurements["cpu"].source == "DigitalOcean"
    assert monitor.measurements["memory"].source == "SSH"
    assert monitor.measurements["memory"].used == 256
    assert monitor.measurements["disk"].used == 2048
    rebound = server_monitoring([check], droplet=(1, "43"), now=NOW)
    assert rebound.provider is not None and rebound.provider.state == "Not checked"
    assert rebound.measurements["cpu"].percent == 12


def test_retains_old_sample_without_combining_partial_results_across_runs() -> None:
    then = NOW - timedelta(minutes=91)
    older = ServerCheck(
        kind="ssh",
        status="succeeded",
        finished_at=then.replace(tzinfo=None),
        result={
            "sections": {"disk": {"total": 2048, "available": 1024}},
            "provider_telemetry": {
                "provider_id": 1,
                "external_id": "42",
                "status": "active",
                "measurements": {"memory_total": {"value": 1024, "sampled_at": then.isoformat()}},
            },
        },
    )
    newer = ServerCheck(
        kind="ssh",
        status="failed",
        finished_at=NOW,
        result={
            "provider_telemetry": {
                "provider_id": 1,
                "external_id": "42",
                "measurements": {
                    "memory_available": {"value": 256, "sampled_at": then.isoformat()}
                },
                "errors": {"status": "DigitalOcean API access denied (HTTP 403)."},
            }
        },
    )
    monitor = server_monitoring([newer, older], droplet=DROPLET, now=NOW)
    assert monitor.ssh.state == "Check failed"
    assert monitor.provider is not None and monitor.provider.checked_at == then
    assert monitor.provider_errors == ("DigitalOcean API access denied (HTTP 403).",)
    assert "memory" not in monitor.measurements
    assert monitor.measurements["disk"].approximate
    assert monitor.stale(monitor.measurements["disk"].sampled_at)
    assert not monitor.stale(NOW - timedelta(minutes=90))
