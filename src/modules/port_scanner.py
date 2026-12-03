"""Run bounded TCP scans from the Stellar worker."""

import asyncio
import errno
import ipaddress
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

PORTS = range(1, 65536)
CONCURRENCY = 128
CONNECT_TIMEOUT = 0.75
Progress = Callable[[int, int, list[int], int], Awaitable[None]]


async def scan_tcp_ports(
    address: str,
    *,
    ports: range = PORTS,
    concurrency: int = CONCURRENCY,
    timeout: float = CONNECT_TIMEOUT,
    progress: Progress | None = None,
) -> dict[str, Any]:
    """Connect to each port, distinguishing timeouts from refused connections."""
    address = str(ipaddress.ip_address(address))
    iterator = iter(ports)
    open_ports: list[int] = []
    timed_out = 0
    completed = 0
    progress_lock = asyncio.Lock()

    async def probe() -> None:
        nonlocal completed, timed_out
        for port in iterator:
            try:
                _, writer = await asyncio.wait_for(asyncio.open_connection(address, port), timeout)
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()
                open_ports.append(port)
            except TimeoutError:
                timed_out += 1
            except OSError as exc:
                if exc.errno in {errno.ECONNREFUSED, errno.ECONNRESET}:
                    pass
                elif exc.errno in {errno.ETIMEDOUT, errno.EHOSTUNREACH}:
                    timed_out += 1
                else:
                    raise OSError(exc.errno, "TCP scan could not continue") from exc
            completed += 1
            if progress is not None and completed % 512 == 0:
                async with progress_lock:
                    await progress(completed, len(ports), sorted(open_ports), timed_out)

    try:
        async with asyncio.TaskGroup() as group:
            for _ in range(min(concurrency, len(ports))):
                group.create_task(probe())
    except* OSError as group:
        raise group.exceptions[0]
    return {
        "source": "local",
        "address": address,
        "open_tcp_ports": sorted(open_ports),
        "timed_out": timed_out,
        "checked": completed,
        "total": len(ports),
    }
