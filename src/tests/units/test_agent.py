import asyncio
from datetime import UTC, datetime, timedelta
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.db.models import ServerCheck
from src.modules import server_checks, ssh
from src.modules.agent import parse_report
from src.modules.monitoring import server_monitoring
from src.settings.app import AppSettings


@pytest.fixture
def report() -> dict:
    data = json.loads((Path(__file__).parents[1] / "agent-v1.json").read_text())
    data["generated_at"] = (datetime.now(UTC) - timedelta(seconds=15)).isoformat()
    return data


@pytest.mark.parametrize("runtime", [True, False])
async def test_one_restricted_request(
    report: dict, runtime: bool, app_settings_test: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_settings_test.ssh_config_file = Path("/config")
    app_settings_test.ssh_known_hosts_file = Path("/known")
    call = AsyncMock(return_value=json.dumps(report))
    monkeypatch.setattr(server_checks, "run_ssh_command", call)
    result = await server_checks.collect_server(
        "example", app_settings_test, runtime=runtime, use_agent=True
    )
    call.assert_awaited_once()
    assert call.await_args and call.await_args.args == ("example", "stellar-refresh")
    assert result["available"] and not result["errors"]
    sections = result["sections"]
    if runtime:
        assert sections["containers"][0]["ports"] == "80/tcp"
        assert result["ssh_sampled_at"]["cpu"] == report["generated_at"] < result["ssh_checked_at"]
        assert "packages" not in sections
    else:
        assert sections["packages"][0]["candidate"] == "3.0.2"
        assert sections["updates_known"] and sections["apt_checked_unavailable"]
        assert sections["packages_updated_at"] == "2023-11-14T22:13:20+00:00"
        assert "cpu" not in sections


@pytest.mark.parametrize(
    "patch",
    [
        {"schema_version": 2},
        {"schema_version": True},
        {"generated_at": "nope"},
        {"sections": {}},
        {"errors": {"cpu": "failed"}},
        {"errors": {"private": "secret"}},
        {"ttl_seconds": 0},
    ],
)
def test_bad_envelope_is_rejected(report: dict, patch: dict) -> None:
    with pytest.raises(ssh.SSHError, match="Invalid Stellar Agent") as exc:
        parse_report(json.dumps(report | patch), runtime=True)
    assert "secret" not in str(exc.value)


def test_original_v1_without_kernel(report: dict) -> None:
    del report["sections"]["kernel"], report["sections"]["kernel_updates"]
    result = parse_report(json.dumps(report), runtime=True)
    assert not result["errors"] and "kernel" not in result["sections"]


@pytest.mark.parametrize("runtime", [True, False])
def test_kernel_evidence_and_independent_dates(report: dict, runtime: bool) -> None:
    data = report["sections"]
    data["packages"].extend(
        {"name": name, "version": "1", "architecture": "amd64"}
        for name in ("linux-headers-6.1", "linux-image-amd64", "linux-image-6.1.0-26-amd64:amd64")
    )
    data["updates"].append({"name": "linux-image-amd64", "version": "2", "architecture": "amd64"})
    sections = parse_report(json.dumps(report), runtime=runtime)["sections"]
    assert sections["kernel"]["installed"] == [
        {"name": "linux-image-6.1.0-26-amd64", "version": "1"}
    ]
    assert sections["kernel"]["candidates"] == [{"name": "linux-image-amd64", "version": "2"}]
    assert sections["kernel_updated_at"] == "2023-11-14T21:56:40+00:00"
    assert sections["packages_updated_at"] == "2023-11-14T22:13:20+00:00"


def test_kernel_missing_history_and_unavailable_candidates(report: dict) -> None:
    data = report["sections"]
    data["kernel"]["container_detected"] = True
    data["kernel_updates"] = None
    del data["updates"]
    report["errors"]["updates"] = "missing"
    sections = parse_report(json.dumps(report), runtime=True)["sections"]
    assert sections["kernel_updated_at"] is None
    assert sections["kernel"]["installed"] == []
    assert sections["kernel"]["candidates"] is None


def test_partial_results_and_stale_sample(report: dict) -> None:
    for key in ("updates", "containers"):
        del report["sections"][key]
        report["errors"][key] = "missing"
    report["age_seconds"] = 600
    report["stale"] = True
    runtime = parse_report(json.dumps(report), runtime=True)
    inventory = parse_report(json.dumps(report), runtime=False)
    assert set(runtime["errors"]) == {"containers", "agent"}
    assert set(inventory["errors"]) == {"updates", "agent"}
    assert inventory["sections"]["packages"][0]["candidate"] is None
    assert not inventory["sections"]["updates_known"]
    assert runtime["sections"]["cpu"] == 25.5


def test_agent_heartbeat_survives_failure_and_expires(report: dict) -> None:
    result = parse_report(json.dumps(report), runtime=True)
    received = datetime.fromisoformat(result["agent"]["received_at"])
    result["agent_alias"] = "example"
    good = ServerCheck(kind="ssh", status="succeeded", finished_at=received, result=result)
    bad = ServerCheck(
        kind="inventory",
        status="failed",
        finished_at=received + timedelta(seconds=30),
        result={"agent_alias": "example"},
    )
    assert server_monitoring([good]).agent is None
    monitor = server_monitoring([good], agent_alias="example", now=received)
    assert monitor.agent and monitor.agent.signal.state == "Reachable" and not monitor.agent.stale
    assert monitor.measurements["cpu"].source == "Stellar Agent"
    overdue = server_monitoring(
        [good], agent_alias="example", now=received + timedelta(hours=2)
    ).agent
    assert overdue and overdue.stale and overdue.signal.state == "Overdue"
    failed = server_monitoring([bad, good], agent_alias="example").agent
    assert failed and failed.signal.checked_at == received and failed.signal.state == "Check failed"
    changed = server_monitoring([bad, good], agent_alias="other").agent
    assert changed and changed.signal.state == "Not checked"


async def test_agent_output_limit_and_logging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    program = tmp_path / "ssh"
    program.write_text("#!/bin/sh\necho secret-inventory\n")
    program.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    with caplog.at_level(logging.DEBUG, logger="src.modules.ssh"):
        raw = await ssh.run_ssh_command(
            "host",
            "stellar-refresh",
            config_file=tmp_path,
            known_hosts_file=tmp_path,
            operation="agent",
        )
    assert "secret-inventory" in raw and "secret-inventory" not in caplog.text
    stream = asyncio.StreamReader()
    stream.feed_data(b"oversized")
    with pytest.raises(ssh.SSHError, match="size limit"):
        await ssh.read_bounded(stream, 5)
