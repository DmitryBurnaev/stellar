"""Run bounded TCP scans from the Stellar worker."""

import asyncio
import errno
import ipaddress
import socket
from collections.abc import Awaitable, Callable
from contextlib import suppress
from enum import Enum, auto
from typing import Any

from src.settings import get_task_settings

PORTS = range(1, 65536)
SCANNER = "tcp-service-probe"
Progress = Callable[[int, int, list[int], int], Awaitable[None]]

# Harmless protocol queries where available. Other services may ignore the probe.
UDP_PROBES = {
    53: bytes.fromhex("535401000001000000000000076578616d706c6503636f6d0000010001"),
    123: b"\x1b" + bytes(47),
    137: bytes.fromhex(
        "53540010000100000000000020434b4141414141414141414141414141414141414141414141414141414141410000210001"
    ),
    161: bytes.fromhex(
        "302602010104067075626c6963a01902045354454c020100020100300b300906052b060102010500"
    ),
    443: b"",
    500: bytes.fromhex("5354454c4c415231000000000000000001102200000000010000001c"),
    1194: b"",
    1900: b'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\nST: ssdp:all\r\nMX: 1\r\n\r\n',
    4500: b"",
    51820: b"",
}


async def scan_udp_ports(address: str) -> dict[str, Any]:
    """Probe common UDP ports, retaining ambiguous timeouts."""
    ip = ipaddress.ip_address(address)
    loop = asyncio.get_running_loop()
    timeout = get_task_settings().udp_scan_timeout_seconds

    async def probe(port: int, payload: bytes) -> tuple[int, str]:
        family = socket.AF_INET6 if ip.version == 6 else socket.AF_INET
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            try:
                await loop.sock_connect(sock, (str(ip), port))
                for _ in range(2):
                    await loop.sock_sendall(sock, payload)
                    try:
                        async with asyncio.timeout(timeout):
                            await loop.sock_recv(sock, 4096)
                        return port, "open"
                    except TimeoutError:
                        continue
                return port, "open_or_filtered"
            except OSError as exc:
                if exc.errno == errno.ECONNREFUSED:
                    return port, "closed"
                if exc.errno in {errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EACCES, errno.EPERM}:
                    return port, "filtered"
                raise

    observations = await asyncio.gather(
        *(probe(port, payload) for port, payload in UDP_PROBES.items())
    )
    return {
        "open": [port for port, state in observations if state == "open"],
        "closed": [port for port, state in observations if state == "closed"],
        "filtered": [port for port, state in observations if state == "filtered"],
        "open_or_filtered": [port for port, state in observations if state == "open_or_filtered"],
    }


# Service probes from servers-cfg/stellar. Empty payloads wait for a banner.
SSH_IDENT = b"SSH-2.0-stellar\r\n"
HTTP_GET = b"GET / HTTP/1.0\r\nHost: stellar\r\n\r\n"
HTTP_METRICS = b"GET /metrics HTTP/1.0\r\nHost: stellar\r\n\r\n"
TLS_CLIENT_HELLO = (
    b"\x16\x03\x01\x00\x2e\x01\x00\x00\x2a\x03\x03" + b"\x00" * 32 + b"\x00\x00\x02\x00\x2f\x01\x00"
)
PROBE_PAYLOADS = {
    22: SSH_IDENT,
    25: b"",
    53: b"",
    80: HTTP_GET,
    143: b"",
    443: TLS_CLIENT_HELLO,
    587: b"",
    993: TLS_CLIENT_HELLO,
    1022: SSH_IDENT,
    3306: b"",
    3389: b"",
    5432: b"\x00\x00\x00\x08\x04\xd2\x16\x2f",  # PostgreSQL SSLRequest
    6379: b"*1\r\n$4\r\nPING\r\n",
    7500: HTTP_GET,
    7501: HTTP_METRICS,
    8080: HTTP_GET,
    8443: TLS_CLIENT_HELLO,
    9100: HTTP_METRICS,
    20307: HTTP_GET,
    27017: b"",
}


class ProbeState(Enum):
    OPEN = auto()
    CLOSED = auto()
    FILTERED = auto()
    HANDSHAKE_ONLY = auto()


async def probe_port(
    address: str, port: int, connect_timeout: float, read_timeout: float
) -> ProbeState:
    try:
        async with asyncio.timeout(connect_timeout):
            reader, writer = await asyncio.open_connection(address, port)
    except TimeoutError:
        return ProbeState.FILTERED
    except OSError as exc:
        if exc.errno in {errno.ECONNREFUSED, errno.ECONNRESET}:
            return ProbeState.CLOSED
        if exc.errno in {errno.ETIMEDOUT, errno.EHOSTUNREACH}:
            return ProbeState.FILTERED
        raise OSError(exc.errno, "TCP scan could not continue") from exc

    try:
        async with asyncio.timeout(read_timeout):
            payload = PROBE_PAYLOADS.get(port, b"\n")
            if payload:
                writer.write(payload)
                await writer.drain()
            return ProbeState.OPEN if await reader.read(128) else ProbeState.HANDSHAKE_ONLY
    except (TimeoutError, ConnectionError):
        return ProbeState.HANDSHAKE_ONLY
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


async def scan_tcp_ports(
    address: str,
    *,
    ports: range = PORTS,
    concurrency: int | None = None,
    timeout: float | None = None,
    read_timeout: float | None = None,
    progress: Progress | None = None,
) -> dict[str, Any]:
    """Confirm services that send bytes and count other TCP outcomes."""
    address = str(ipaddress.ip_address(address))
    settings = get_task_settings()
    concurrency = settings.port_scan_concurrency if concurrency is None else concurrency
    connect_timeout = settings.port_scan_connect_timeout_seconds if timeout is None else timeout
    read_deadline = (
        settings.port_scan_read_timeout_seconds if read_timeout is None else read_timeout
    )
    iterator = iter(ports)
    open_ports: list[int] = []
    counts = dict.fromkeys(ProbeState, 0)
    completed = 0
    progress_lock = asyncio.Lock()

    # nosemgrep: useless-inner-function -- workers share the iterator and scan state.
    async def probe() -> None:
        nonlocal completed
        for port in iterator:
            state = await probe_port(address, port, connect_timeout, read_deadline)
            counts[state] += 1
            if state is ProbeState.OPEN:
                open_ports.append(port)
            completed += 1
            if progress is not None and completed % 512 == 0:
                async with progress_lock:
                    await progress(
                        completed, len(ports), sorted(open_ports), counts[ProbeState.FILTERED]
                    )

    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(min(concurrency, len(ports))):
                group.create_task(probe())
    except ExceptionGroup as group:
        network_errors, other_errors = group.split(OSError)
        if network_errors is None:
            raise
        if other_errors is not None:
            raise ExceptionGroup("Port scan failed", [network_errors.exceptions[0], other_errors])
        raise network_errors.exceptions[0]
    return {
        "source": "local",
        "scanner": SCANNER,
        "address": address,
        "open_tcp_ports": sorted(open_ports),
        "closed": counts[ProbeState.CLOSED],
        "timed_out": counts[ProbeState.FILTERED],
        "handshake_only": counts[ProbeState.HANDSHAKE_ONLY],
        "checked": completed,
        "total": len(ports),
    }
