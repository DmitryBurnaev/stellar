"""SSH collection behavior."""

from pathlib import Path
import gzip
import logging
import os
import subprocess
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.modules import server_checks, ssh
from src.modules.ssh import SSHError
from src.settings.app import AppSettings


@pytest.mark.parametrize(
    "os_release, expected",
    [
        (
            'ID=debian\nPRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nVERSION_ID="12"\n',
            "Debian GNU/Linux 12 (bookworm)",
        ),
        ('ID=ubuntu\nPRETTY_NAME="Ubuntu 24.04 LTS"\nVERSION_ID="24.04"\n', "Ubuntu 24.04 LTS"),
        ('ID=armbian\nID_LIKE=debian\nPRETTY_NAME="Armbian"\nVERSION_ID="24.11"\n', "Armbian"),
    ],
)
def test_os_release_formats(os_release: str, expected: str) -> None:
    assert server_checks.parse_os(os_release)["PRETTY_NAME"] == expected


def test_package_versions_and_docker_metadata() -> None:
    packages = server_checks.parse_packages(
        "openssl\t1.0\tarm64\tii \nlibssl:arm64\t2.0\tarm64\tii \nold\t1\tarm64\trc \n",
        "Listing...\nopenssl/stable 1.1 arm64 [upgradable from: 1.0]\n",
    )
    assert packages == [
        {"name": "openssl", "version": "1.0", "architecture": "arm64", "candidate": "1.1"},
        {"name": "libssl:arm64", "version": "2.0", "architecture": "arm64", "candidate": None},
    ]
    assert server_checks.parse_images('postgres:17\t"sha256:123"\t["postgres@sha256:abc"]\n') == [
        {"name": "postgres:17", "id": "sha256:123", "digests": ["postgres@sha256:abc"]}
    ]


def test_all_docker_images_include_size_and_creation() -> None:
    result = server_checks.parse_images(
        '["app:latest","app:v1"]\t"sha256:123"\t[]\t"2026-12-01T10:00:00Z"\t2048\n'
    )
    assert [item["name"] for item in result] == ["app:latest", "app:v1"]
    assert result[0]["size"] == 2048
    assert result[0]["created"] == "2026-12-01T10:00:00Z"


def test_apt_history_reads_rotated_logs_and_ignores_failed_upgrades(tmp_path: Path) -> None:
    (tmp_path / "history.log").write_text(
        "Start-Date: 2026-01-04  00:00:00\nUpgrade: failed\nError: failure\n"
        "End-Date: 2026-01-04  00:00:00\n",
        encoding="utf-8",
    )
    for suffix, date in (("2", "2026-01-03"), ("10", "2026-01-01")):
        content = f"Start-Date: {date}  00:00:00\nUpgrade: package\nEnd-Date: {date}  00:00:00\n"
        (tmp_path / f"history.log.{suffix}.gz").write_bytes(gzip.compress(content.encode()))
    fake_date = tmp_path / "date"
    fake_date.write_text(
        '#!/bin/sh\ncase "$2" in "2026-01-03"*) echo 300;; "2026-01-01"*) echo 100;; *) exit 1;; esac\n',
        encoding="utf-8",
    )
    fake_date.chmod(0o755)
    command = server_checks.COMMANDS["package_updates"].replace("/var/log/apt", str(tmp_path))
    result = subprocess.run(
        ["sh", "-c", command],
        env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "300"


async def test_runtime_collects_metrics_when_docker_fails(
    app_settings_test: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_settings_test.ssh_config_file = Path("/config")
    app_settings_test.ssh_known_hosts_file = Path("/known_hosts")

    async def run(host: str, command: str, **kwargs: object) -> str:
        outputs = {
            "true": "",
            server_checks.RUNTIME_COMMANDS[
                "cpu"
            ]: "cpu 100 0 20 100 0 0 0 0 30 0\ncpu 125 0 20 175 0 0 0 0 40 0\n",
            server_checks.RUNTIME_COMMANDS["load"]: "0.1 0.2 0.3 1/100 10\n4\n",
            server_checks.RUNTIME_COMMANDS["memory"]: "MemTotal: 1000 kB\nMemAvailable: 600 kB\n",
            server_checks.RUNTIME_COMMANDS[
                "disk"
            ]: "Filesystem 1024-blocks Used Available Capacity Mounted on\n/dev/sda 100 40 60 40% /\n",
        }
        if command == server_checks.RUNTIME_COMMANDS["containers"]:
            raise SSHError("docker error", safe_reason="Docker unavailable")
        return outputs[command]

    monkeypatch.setattr(server_checks, "run_ssh_command", run)
    result = await server_checks.collect_server("example", app_settings_test, runtime=True)
    assert result["sections"]["load"] == {"values": [0.1, 0.2, 0.3], "cpus": 4}
    assert result["sections"]["cpu"] == 25.0
    assert result["ssh_checked_at"] <= result["ssh_sampled_at"]["cpu"]
    assert result["sections"]["memory"] == {"total": 1024000, "available": 614400}
    assert result["sections"]["disk"] == {"total": 102400, "used": 40960, "available": 61440}
    assert result["errors"] == {"containers": "Docker unavailable"}


async def test_resolve_ssh_connection_excludes_private_configuration(tmp_path: Path) -> None:
    config = tmp_path / "config"
    config.write_text(
        "Host test-alias\n  HostName example.test\n  User monitor\n  Port 2222\n"
        "  IdentityFile /private/secret-key\n  ProxyCommand private-proxy-command\n",
        encoding="utf-8",
    )
    result = await ssh.resolve_ssh_connection("test-alias", config, 5)
    assert result == {
        "alias": "test-alias",
        "hostname": "example.test",
        "user": "monitor",
        "port": "2222",
    }


async def test_collection_keeps_successful_sections_when_docker_fails(
    app_settings_test: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_settings_test.ssh_config_file = Path("/config")
    app_settings_test.ssh_known_hosts_file = Path("/known_hosts")

    async def run(host: str, command: str, **kwargs: object) -> str:
        assert host == "server-alias"
        if command == "true":
            return ""
        outputs = {
            server_checks.COMMANDS["os"]: 'ID=debian\nPRETTY_NAME="Debian 12"\n',
            server_checks.COMMANDS["packages"]: "openssl\t1.0\tamd64\tii \n",
            server_checks.COMMANDS["updates"]: "openssl/stable 1.1 amd64\n",
            server_checks.COMMANDS["apt_checked"]: "1700000000\n",
            server_checks.COMMANDS["package_updates"]: "1700000000\n",
        }
        if command == server_checks.COMMANDS["images"]:
            raise SSHError("sensitive remote error")
        return outputs[command]

    monkeypatch.setattr(server_checks, "run_ssh_command", run)
    result = await server_checks.collect_server("server-alias", app_settings_test)
    assert result["available"] is True
    assert result["sections"]["os"]["PRETTY_NAME"] == "Debian 12"
    assert result["sections"]["packages"][0]["candidate"] == "1.1"
    assert result["sections"]["packages_updated_at"] == "2023-11-14T22:13:20+00:00"
    assert result["errors"] == {"images": "Could not collect this section"}


async def test_ssh_unavailable_does_not_claim_success(
    app_settings_test: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_settings_test.ssh_config_file = Path("/config")
    app_settings_test.ssh_known_hosts_file = Path("/known_hosts")
    monkeypatch.setattr(server_checks, "run_ssh_command", AsyncMock(side_effect=SSHError("failed")))
    with pytest.raises(SSHError):
        await server_checks.collect_server("server-alias", app_settings_test)


async def test_ssh_uses_known_hosts_and_redacts_remote_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = MagicMock()
    process.returncode = 255
    process.communicate = AsyncMock(return_value=(b"", b"Permission denied: secret remote detail"))
    start = AsyncMock(return_value=process)
    monkeypatch.setattr("src.modules.ssh.asyncio.create_subprocess_exec", start)
    with pytest.raises(SSHError, match="SSH authentication failed") as error:
        await ssh.run_ssh_command(
            "server-alias",
            "true",
            config_file=Path("/config"),
            known_hosts_file=Path("/known_hosts"),
        )
    assert "secret" not in str(error.value)
    assert start.await_args is not None
    assert "StrictHostKeyChecking=yes" in start.await_args.args
    assert "UserKnownHostsFile=/known_hosts" in start.await_args.args
    assert start.await_args.args[-2:] == ("server-alias", "true")
    with pytest.raises(SSHError):
        await ssh.run_ssh_command(
            "server-alias",
            "true",
            config_file=Path("/config"),
            known_hosts_file=Path("/known_hosts"),
            agent_socket=Path("/run/agent.sock"),
        )
    assert start.await_args is not None
    assert "IdentityAgent=/run/agent.sock" in start.await_args.args
    with pytest.raises(SSHError, match="Invalid SSH alias"):
        await ssh.run_ssh_command(
            "-oProxyCommand=bad",
            "true",
            config_file=Path("/config"),
            known_hosts_file=Path("/known_hosts"),
        )


async def test_ssh_authentication_identifies_missing_agent_without_leaking_stderr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = MagicMock()
    process.returncode = 255
    process.communicate = AsyncMock(
        return_value=(b"", b"root@example.test: Permission denied (publickey,password). SECRET")
    )
    monkeypatch.setattr(
        "src.modules.ssh.asyncio.create_subprocess_exec", AsyncMock(return_value=process)
    )
    with pytest.raises(SSHError) as error:
        await ssh.run_ssh_command(
            "server-alias",
            "true",
            config_file=tmp_path / "config",
            known_hosts_file=tmp_path / "known_hosts",
            agent_socket=tmp_path / "missing.sock",
        )
    assert "SSH_AUTH_SOCK does not exist" in str(error.value)
    assert error.value.safe_reason == str(error.value)
    assert "SECRET" not in str(error.value)
    assert "example.test" not in str(error.value)
    assert str(tmp_path) not in str(error.value)


async def test_remote_command_failure_is_distinct_from_authentication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = MagicMock()
    process.returncode = 1
    process.communicate = AsyncMock(return_value=(b"", b"Permission denied: private data"))
    monkeypatch.setattr(
        "src.modules.ssh.asyncio.create_subprocess_exec", AsyncMock(return_value=process)
    )
    with pytest.raises(SSHError, match=r"SSH command failed \(exit 1\)") as error:
        await ssh.run_ssh_command(
            "server-alias",
            "true",
            config_file=tmp_path / "config",
            known_hosts_file=tmp_path / "known_hosts",
        )
    assert "private data" not in str(error.value)
    assert "permission denied" in str(error.value)


async def test_ssh_logs_stdout_at_debug_and_safe_remote_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    process = MagicMock()
    process.returncode = 1
    process.communicate = AsyncMock(
        return_value=(b"diagnostic stdout", b"stat: private-secret: No such file or directory")
    )
    monkeypatch.setattr(
        "src.modules.ssh.asyncio.create_subprocess_exec", AsyncMock(return_value=process)
    )
    with caplog.at_level(logging.DEBUG, logger="src.modules.ssh"):
        with pytest.raises(SSHError, match="no such file or directory") as error:
            await ssh.run_ssh_command(
                "server-alias",
                "stat",
                config_file=tmp_path / "config",
                known_hosts_file=tmp_path / "known_hosts",
                operation="apt_checked",
            )
    assert "private-secret" not in str(error.value)
    assert "private-secret" not in caplog.text
    assert "diagnostic stdout" in caplog.text
    assert "operation=apt_checked" in caplog.text


async def test_missing_apt_timestamp_does_not_fail_collection(
    app_settings_test: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_settings_test.ssh_config_file = Path("/config")
    app_settings_test.ssh_known_hosts_file = Path("/known_hosts")

    async def run(host: str, command: str, **kwargs: object) -> str:
        if command == server_checks.COMMANDS["apt_checked"]:
            return "unavailable\n"
        if command == server_checks.COMMANDS["package_updates"]:
            return "unavailable\n"
        if command == server_checks.COMMANDS["os"]:
            return "ID=debian\n"
        return ""

    monkeypatch.setattr(server_checks, "run_ssh_command", run)
    result = await server_checks.collect_server("server-alias", app_settings_test)
    assert result["errors"] == {}
    assert result["sections"]["apt_checked_at"] is None
    assert result["sections"]["apt_checked_unavailable"] is True
    assert result["sections"]["packages_updated_at"] is None


def test_ssh_authentication_reports_only_allowed_methods() -> None:
    message = ssh.authentication_failure("permission denied (publickey,password). private", None)
    assert "publickey, password" in message
    assert "private" not in message
    assert "agent refused to sign" in ssh.authentication_failure("agent refused operation", None)


async def test_collector_passes_agent_socket_to_ssh(
    app_settings_test: AppSettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    app_settings_test.ssh_config_file = Path("/config")
    app_settings_test.ssh_known_hosts_file = Path("/known_hosts")
    app_settings_test.ssh_auth_sock = Path("/run/agent.sock")
    run = AsyncMock(side_effect=SSHError("stop after connection attempt"))
    monkeypatch.setattr(server_checks, "run_ssh_command", run)
    with pytest.raises(SSHError):
        await server_checks.collect_server("example", app_settings_test)
    assert run.await_args is not None
    assert run.await_args.kwargs["agent_socket"] == Path("/run/agent.sock")


async def test_real_ssh_collection(app_settings_test: AppSettings, tmp_path: Path) -> None:
    config = os.getenv("STELLAR_TEST_SSH_CONFIG")
    known_hosts = os.getenv("STELLAR_TEST_SSH_KNOWN_HOSTS")
    if not config or not known_hosts:
        pytest.skip(
            "Set STELLAR_TEST_SSH_CONFIG and STELLAR_TEST_SSH_KNOWN_HOSTS for SSH integration"
        )
    app_settings_test.ssh_config_file = Path(config)
    app_settings_test.ssh_known_hosts_file = Path(known_hosts)
    agent_socket = os.getenv("STELLAR_TEST_SSH_AUTH_SOCK")
    if agent_socket:
        app_settings_test.ssh_auth_sock = Path(agent_socket)
    alias = os.getenv("STELLAR_TEST_SSH_ALIAS", "stellar-test")
    expected_os = os.getenv("STELLAR_TEST_SSH_EXPECTED_OS", "debian")
    result = await server_checks.collect_server(alias, app_settings_test)
    assert result["sections"]["os"]["ID"] == expected_os
    assert result["sections"]["packages"]
    assert result["sections"]["updates_known"] is True
    assert "apt_checked" not in result["errors"]
    assert "apt_checked_at" in result["sections"]
    assert "package_updates" not in result["errors"]
    assert "packages_updated_at" in result["sections"]
    if os.getenv("STELLAR_TEST_SSH_REQUIRE_APT_HISTORY") == "1":
        assert result["sections"]["packages_updated_at"] is not None
    assert "images" in result["errors"] or "images" in result["sections"]
    runtime = await server_checks.collect_server(alias, app_settings_test, runtime=True)
    assert {"load", "cpu", "memory", "disk"} <= runtime["sections"].keys()
    assert "containers" in runtime["errors"] or "containers" in runtime["sections"]
    empty_known_hosts = tmp_path / "known_hosts"
    empty_known_hosts.touch()
    app_settings_test.ssh_known_hosts_file = empty_known_hosts
    with pytest.raises(SSHError, match="host key verification"):
        await server_checks.collect_server(alias, app_settings_test)
