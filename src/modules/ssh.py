"""Run non-interactive commands on configured servers through OpenSSH."""

import asyncio
import logging
import re
import errno
import os
import stat
from contextlib import suppress
from pathlib import Path

logger = logging.getLogger(__name__)


class SSHError(Exception):
    """A remote command could not be completed."""

    def __init__(self, message: str, *, safe_reason: str | None = None) -> None:
        super().__init__(message)
        self.safe_reason = safe_reason


def authentication_failure(diagnostic: str, agent_socket: Path | None) -> str:
    """Classify authentication errors without exposing raw SSH or remote output."""
    message = "SSH authentication failed."
    if agent_socket is not None:
        if str(agent_socket).lower() == "none":
            return "SSH authentication failed: the SSH agent is disabled for this worker."
        try:
            socket_mode = agent_socket.stat().st_mode
        except FileNotFoundError:
            return (
                "SSH authentication failed: the configured SSH_AUTH_SOCK does not exist "
                "in the worker environment. Set it to the active agent socket and restart the worker."
            )
        except PermissionError:
            return (
                "SSH authentication failed: the worker cannot access the configured "
                "SSH_AUTH_SOCK. Check the socket and directory permissions."
            )
        except OSError as exc:
            reason = errno.errorcode.get(exc.errno or 0, "OS error")
            return f"SSH authentication failed: cannot inspect SSH_AUTH_SOCK ({reason})."
        if not stat.S_ISSOCK(socket_mode):
            return "SSH authentication failed: the configured SSH_AUTH_SOCK is not a socket."
        if not os.access(agent_socket, os.W_OK):
            return (
                "SSH authentication failed: the worker cannot write to SSH_AUTH_SOCK. "
                "Check the socket and directory permissions."
            )
    if "agent refused operation" in diagnostic or "agent refused signing" in diagnostic:
        return "SSH authentication failed: the agent refused to sign. Check key restrictions."
    methods = re.search(r"permission denied \(([a-z0-9,-]+)\)", diagnostic)
    if methods:
        allowed = {"publickey", "password", "keyboard-interactive", "gssapi-with-mic", "hostbased"}
        names = methods.group(1).split(",")
        if names and all(name in allowed for name in names):
            message += f" Server offered: {', '.join(names)}."
    return message + " Check the agent's loaded keys and the server's authorized keys."


async def resolve_ssh_connection(host: str, config_file: Path, timeout: int) -> dict[str, str]:
    """Resolve the non-secret connection fields using the worker's OpenSSH configuration."""
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}", host) is None:
        raise SSHError("Invalid SSH alias")
    process = await asyncio.create_subprocess_exec(
        "ssh",
        "-G",
        "-F",
        str(config_file),
        "--",
        host,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.CancelledError):
        with suppress(ProcessLookupError):
            process.kill()
        await process.communicate()
        raise
    if process.returncode:
        raise SSHError("SSH configuration could not be resolved")
    result = {"alias": host}
    for line in stdout.decode(errors="replace").splitlines():
        key, separator, value = line.partition(" ")
        if not separator:
            continue
        if key == "hostname" and re.fullmatch(r"[A-Za-z0-9._:%-]{1,253}", value):
            result[key] = value
        elif key == "user" and re.fullmatch(r"[A-Za-z0-9._-]{1,128}", value):
            result[key] = value
        elif key == "port" and value.isdecimal() and 1 <= int(value) <= 65535:
            result[key] = value
    return result


async def read_bounded(stream: asyncio.StreamReader, limit: int) -> bytes:
    data = bytearray()
    while chunk := await stream.read(65536):
        if len(data) + len(chunk) > limit:
            reason = "Stellar Agent response exceeds the size limit."
            raise SSHError(reason, safe_reason=reason)
        data.extend(chunk)
    return bytes(data)


async def agent_output(process: asyncio.subprocess.Process) -> tuple[bytes, bytes]:
    assert process.stdout is not None and process.stderr is not None
    readers = (
        asyncio.create_task(read_bounded(process.stdout, 8 * 1024 * 1024 + 1)),
        asyncio.create_task(read_bounded(process.stderr, 65536)),
    )
    try:
        stdout, stderr = await asyncio.gather(*readers)
    finally:
        for reader in readers:
            reader.cancel()
        await asyncio.gather(*readers, return_exceptions=True)
    await process.wait()
    return stdout, stderr


async def run_ssh_command(
    host: str,
    command: str,
    *,
    config_file: Path,
    known_hosts_file: Path,
    connect_timeout: int = 15,
    command_timeout: int = 40,
    agent_socket: Path | None = None,
    operation: str = "command",
) -> str:
    """Execute a command with host-key verification and bounded execution time."""
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}", host) is None:
        raise SSHError("Invalid SSH alias")
    process = await asyncio.create_subprocess_exec(
        "ssh",
        "-F",
        str(config_file),
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"UserKnownHostsFile={known_hosts_file}",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        *(["-o", f"IdentityAgent={agent_socket}"] if agent_socket else []),
        "--",
        host,
        command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        communication = agent_output(process) if operation == "agent" else process.communicate()
        stdout, stderr = await asyncio.wait_for(communication, timeout=command_timeout)
    except (TimeoutError, asyncio.CancelledError, SSHError):
        with suppress(ProcessLookupError):
            process.kill()
        await process.communicate()
        raise
    decoded_stdout = stdout.decode(errors="replace")
    logger.debug(
        "SSH command output: host=%s operation=%s exit=%s stdout=%s",
        host,
        operation,
        process.returncode,
        f"<agent report, {len(stdout)} bytes>" if operation == "agent" else decoded_stdout,
    )
    if process.returncode != 0:
        diagnostic = stderr.decode(errors="replace").lower()
        if process.returncode != 255:
            message = f"SSH command failed (exit {process.returncode})"
            for detail in (
                "no such file or directory",
                "permission denied",
                "operation not permitted",
                "command not found",
                "no space left on device",
                "read-only file system",
                "cannot connect to the docker daemon",
                "could not get lock",
                "temporary failure resolving",
                "connection refused",
            ):
                if detail in diagnostic:
                    message += f": {detail}"
                    break
        elif (
            "host key verification failed" in diagnostic
            or "remote host identification has changed" in diagnostic
        ):
            message = (
                "SSH host key verification failed. Check the server host key and known hosts file."
            )
        elif "too many authentication failures" in diagnostic:
            message = "SSH authentication failed: too many keys were offered. Check IdentitiesOnly and the configured identity."
        elif "unprotected private key file" in diagnostic or "bad permissions" in diagnostic:
            message = "SSH rejected a key or configuration file because of its permissions. Check the worker's SSH file permissions."
        elif "permission denied" in diagnostic:
            message = authentication_failure(diagnostic, agent_socket)
        elif "could not resolve hostname" in diagnostic:
            message = (
                "SSH host name could not be resolved. Check the alias and worker DNS configuration."
            )
        elif "connection refused" in diagnostic:
            message = "SSH connection was refused. Check the SSH host, port and server listener."
        elif "connection timed out" in diagnostic or "operation timed out" in diagnostic:
            message = "SSH connection timed out. Check network access and firewall rules."
        else:
            message = f"SSH command failed (exit {process.returncode})"
        raise SSHError(message, safe_reason=message)
    return decoded_stdout
