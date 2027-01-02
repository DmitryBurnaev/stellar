"""Read server package and container metadata using fixed SSH commands."""

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypedDict

from src.modules.agent import parse_report
from src.modules.ssh import SSHError, run_ssh_command
from src.settings.app import AppSettings

logger = logging.getLogger(__name__)


class SSHOptions(TypedDict):
    config_file: Path
    known_hosts_file: Path
    connect_timeout: int
    command_timeout: int
    agent_socket: Path | None


COMMANDS = {
    "os": "cat /etc/os-release",
    "packages": "dpkg-query -W -f='${binary:Package}\\t${Version}\\t${Architecture}\\t${db:Status-Abbrev}\\n'",
    "updates": "LC_ALL=C apt list --upgradable 2>/dev/null",
    "apt_checked": (
        "if [ -e /var/lib/apt/periodic/update-success-stamp ]; then "
        "LC_ALL=C stat -c %Y /var/lib/apt/periodic/update-success-stamp; "
        "else printf 'unavailable\\n'; fi"
    ),
    "package_updates": (
        "set -e; latest=0; "
        "for file in /var/log/apt/history.log /var/log/apt/history.log.[0-9]*; do "
        '[ -e "$file" ] || continue; '
        'if [ ! -r "$file" ]; then printf "APT history: permission denied\\n" >&2; exit 1; fi; '
        'case "$file" in *.gz) history=$(gzip -cd -- "$file") ;; *) history=$(cat -- "$file") ;; esac; '
        "stamp=$(printf '%s\\n' \"$history\" | awk "
        "'/^Start-Date:/{upgrade=0; failed=0} /^Upgrade:/{upgrade=1} /^Error:/{failed=1} "
        "/^End-Date:/ && upgrade && !failed {last=substr($0,11)} END {if (last) print last}'); "
        'if [ -n "$stamp" ]; then epoch=$(LC_ALL=C date -d "$stamp" +%s); '
        '[ "$epoch" -le "$latest" ] || latest=$epoch; fi; done; '
        '[ "$latest" -eq 0 ] && printf "unavailable\\n" || printf "%s\\n" "$latest"'
    ),
    "images": "set -e; images=$(docker ps -a --format '{{.Image}}'); [ -n \"$images\" ] || exit 0; printf '%s\\n' \"$images\" | sort -u | while IFS= read -r image; do printf '%s\\t' \"$image\"; docker image inspect --format '{{json .Id}}\t{{json .RepoDigests}}' \"$image\"; done",
}
COMMANDS["images"] = (
    'set -e; images=$(docker image ls -aq --no-trunc); [ -n "$images" ] || exit 0; printf \'%s\\n\' "$images" | sort -u | while IFS= read -r image; do docker image inspect --format \'{{json .RepoTags}}\t{{json .Id}}\t{{json .RepoDigests}}\t{{json .Created}}\t{{json .Size}}\' "$image" || exit; done'
)
RUNTIME_COMMANDS = {
    "cpu": "set -e; head -n 1 /proc/stat; sleep 1; head -n 1 /proc/stat",
    "load": "cat /proc/loadavg; getconf _NPROCESSORS_ONLN",
    "memory": "cat /proc/meminfo",
    "disk": "df -Pk /",
    "containers": "docker ps --format '{{json .}}'",
}


def parse_cpu_usage(output: str) -> float:
    """Return non-idle CPU time, excluding guest counters already counted in user time."""
    first, last = (line.split() for line in output.splitlines())
    if any(len(row) < 9 or row[0] != "cpu" for row in (first, last)):
        raise ValueError("Invalid CPU counters")
    deltas = [int(end) - int(start) for start, end in zip(first[1:9], last[1:9], strict=True)]
    elapsed = sum(deltas)
    if elapsed <= 0 or any(delta < 0 for delta in deltas):
        raise ValueError("Invalid CPU counter delta")
    return 100 * (elapsed - deltas[3]) / elapsed


def parse_os(output: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if separator and key in {"ID", "ID_LIKE", "PRETTY_NAME", "VERSION_ID"}:
            values[key] = value.strip().strip("\"'")
    return values


def parse_packages(installed: str, upgrades: str) -> list[dict[str, Any]]:
    candidates: dict[tuple[str, str], str] = {}
    for line in upgrades.splitlines():
        parts = line.split()
        if len(parts) >= 3 and "/" in parts[0]:
            candidates[(parts[0].split("/", 1)[0], parts[2])] = parts[1]
    packages: list[dict[str, Any]] = []
    for line in installed.splitlines():
        parts = line.split("\t")
        if len(parts) != 4 or not parts[3].startswith("ii"):
            continue
        name, version, architecture = parts[:3]
        candidate = candidates.get((name.split(":", 1)[0], architecture))
        packages.append(
            {"name": name, "version": version, "architecture": architecture, "candidate": candidate}
        )
    return packages


def parse_images(output: str) -> list[dict[str, Any]]:
    images: list[dict[str, Any]] = []
    for line in output.splitlines():
        parts = line.split("\t")
        if len(parts) not in (3, 5):
            raise ValueError("Invalid Docker image response")
        if len(parts) == 5:
            tags, image_id, digests, created, size = (json.loads(part) for part in parts)
            if not isinstance(image_id, str) or not isinstance(size, int):
                raise ValueError("Invalid Docker image metadata")
            for name in tags or [image_id]:
                images.append(
                    {
                        "name": name,
                        "id": image_id,
                        "digests": digests or [],
                        "created": created,
                        "size": size,
                    }
                )
            continue
        image_id = json.loads(parts[1])
        digests = json.loads(parts[2])
        if not isinstance(image_id, str) or not isinstance(digests, (list, type(None))):
            raise ValueError("Invalid Docker image metadata")
        images.append({"name": parts[0], "id": image_id, "digests": digests or []})
    return images


async def collect_server(
    alias: str, settings: AppSettings, *, runtime: bool = False, use_agent: bool = False
) -> dict[str, Any]:
    """Preserve independently successful sections when another command fails."""
    if settings.ssh_config_file is None or settings.ssh_known_hosts_file is None:
        raise ValueError("SSH configuration and known hosts files are required")
    kwargs: SSHOptions = {
        "config_file": settings.ssh_config_file,
        "known_hosts_file": settings.ssh_known_hosts_file,
        "connect_timeout": settings.ssh_connect_timeout,
        "command_timeout": settings.ssh_command_timeout,
        "agent_socket": settings.ssh_auth_sock,
    }
    if use_agent:
        raw = await run_ssh_command(alias, "stellar-refresh", operation="agent", **kwargs)
        return parse_report(raw, runtime=runtime)
    await run_ssh_command(alias, "true", operation="connection", **kwargs)
    result: dict[str, Any] = {"available": True, "sections": {}, "errors": {}}
    sampled_at: dict[str, str] = {}
    if runtime:
        result["ssh_checked_at"] = datetime.now(UTC).isoformat()
        result["ssh_sampled_at"] = sampled_at
    output: dict[str, str] = {}
    for section, command in (RUNTIME_COMMANDS if runtime else COMMANDS).items():
        try:
            output[section] = await run_ssh_command(alias, command, operation=section, **kwargs)
            if runtime and section in ("cpu", "memory", "disk"):
                sampled_at[section] = datetime.now(UTC).isoformat()
        except SSHError as exc:
            reason = exc.safe_reason or "Could not collect this section"
            logger.warning(
                "Server check section failed: host=%s section=%s reason=%s", alias, section, reason
            )
            result["errors"][section] = reason
        except (OSError, TimeoutError) as exc:
            reason = (
                "Command timed out"
                if isinstance(exc, TimeoutError)
                else "SSH process could not be started"
            )
            logger.warning(
                "Server check section failed: host=%s section=%s reason=%s", alias, section, reason
            )
            result["errors"][section] = reason
    sections = result["sections"]
    if runtime:
        if "cpu" in output:
            try:
                sections["cpu"] = parse_cpu_usage(output["cpu"])
            except ValueError:
                result["errors"]["cpu"] = "Invalid CPU counters"
        if "load" in output:
            try:
                lines = output["load"].splitlines()
                sections["load"] = {
                    "values": [float(value) for value in lines[0].split()[:3]],
                    "cpus": int(lines[1]),
                }
            except (ValueError, IndexError):
                result["errors"]["load"] = "Invalid CPU load response"
        if "memory" in output:
            try:
                memory = {
                    line.split(":", 1)[0]: int(line.split(":", 1)[1].split()[0])
                    for line in output["memory"].splitlines()
                    if ":" in line and line.split(":", 1)[1].split()
                }
                sections["memory"] = {
                    "total": memory["MemTotal"] * 1024,
                    "available": memory["MemAvailable"] * 1024,
                }
            except (ValueError, KeyError):
                result["errors"]["memory"] = "Invalid memory response"
        if "disk" in output:
            try:
                fields = output["disk"].splitlines()[-1].split()
                sections["disk"] = {
                    "total": int(fields[1]) * 1024,
                    "used": int(fields[2]) * 1024,
                    "available": int(fields[3]) * 1024,
                }
            except (ValueError, IndexError):
                result["errors"]["disk"] = "Invalid disk response"
        if "containers" in output:
            try:
                containers = [
                    json.loads(line) for line in output["containers"].splitlines() if line.strip()
                ]
                sections["containers"] = [
                    {
                        "name": item["Names"],
                        "image": item["Image"],
                        "ports": item.get("Ports", ""),
                        "uptime": item["Status"],
                    }
                    for item in containers
                ]
            except (ValueError, KeyError, TypeError):
                result["errors"]["containers"] = "Invalid Docker container response"
        return result
    if "os" in output:
        sections["os"] = parse_os(output["os"])
    if "packages" in output:
        sections["packages"] = parse_packages(output["packages"], output.get("updates", ""))
        sections["updates_known"] = "updates" in output
    if "apt_checked" in output:
        if output["apt_checked"].strip() == "unavailable":
            sections["apt_checked_at"] = None
            sections["apt_checked_unavailable"] = True
            logger.info(
                "APT update timestamp unavailable: host=%s stamp file does not exist", alias
            )
        else:
            try:
                sections["apt_checked_at"] = datetime.fromtimestamp(
                    int(output["apt_checked"].strip()), UTC
                ).isoformat()
                sections["apt_checked_unavailable"] = False
            except (ValueError, OverflowError, OSError):
                result["errors"]["apt_checked"] = "Invalid APT index timestamp"
    if "package_updates" in output:
        if output["package_updates"].strip() == "unavailable":
            sections["packages_updated_at"] = None
        else:
            try:
                sections["packages_updated_at"] = datetime.fromtimestamp(
                    int(output["package_updates"].strip()), UTC
                ).isoformat()
            except (ValueError, OverflowError, OSError):
                result["errors"]["package_updates"] = "Invalid package update timestamp"
    if "images" in output:
        try:
            sections["images"] = parse_images(output["images"])
        except (ValueError, json.JSONDecodeError):
            result["errors"]["images"] = "Invalid Docker image metadata"
    return result
