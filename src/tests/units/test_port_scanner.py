"""Port scan results distinguish open, refused and filtered connections."""

import asyncio
import errno
import os
import socket
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.modules import port_scanner
from src.settings import get_task_settings


async def test_tcp_scan_reports_open_refused_and_timed_out(monkeypatch: pytest.MonkeyPatch) -> None:
    writer = MagicMock(spec=asyncio.StreamWriter)

    async def connect(address: str, port: int) -> tuple[MagicMock, MagicMock]:
        assert address == "192.0.2.1"
        if port == 23:
            raise ConnectionRefusedError(errno.ECONNREFUSED, "refused")
        if port == 24:
            raise TimeoutError()
        if port == 25:
            raise OSError(errno.EHOSTUNREACH, "filtered")
        if port == 26:
            raise ConnectionResetError(errno.ECONNRESET, "reset")
        reader = MagicMock(spec=asyncio.StreamReader)
        if port == 28:
            reader.read.side_effect = TimeoutError()
        elif port == 29:
            reader.read.side_effect = ConnectionResetError()
        else:
            reader.read.return_value = b"SSH-2.0-test\r\n" if port == 22 else b""
        return reader, writer

    monkeypatch.setattr("src.modules.port_scanner.asyncio.open_connection", connect)
    result = await port_scanner.scan_tcp_ports("192.0.2.1", ports=range(22, 30), concurrency=2)
    assert result["open_tcp_ports"] == [22]
    assert result["checked"] == 8 and result["timed_out"] == 2
    assert result["handshake_only"] == 3 and result["closed"] == 2
    writer.write.assert_any_call(b"SSH-2.0-stellar\r\n")
    assert writer.close.call_count == 4


async def test_tcp_scan_fails_on_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "src.modules.port_scanner.asyncio.open_connection",
        AsyncMock(side_effect=OSError(errno.ENETUNREACH, "network unavailable")),
    )
    with pytest.raises(OSError) as error:
        await port_scanner.scan_tcp_ports("2001:db8::1", ports=range(1, 3), concurrency=1)
    assert error.value.errno == errno.ENETUNREACH


async def test_tcp_scan_preserves_non_network_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    async def probe(address: str, port: int, connect_timeout: float, read_timeout: float) -> None:
        if port == 1:
            raise OSError(errno.ENETUNREACH, "network unavailable")
        raise ValueError("unexpected failure")

    monkeypatch.setattr(port_scanner, "probe_port", probe)
    with pytest.raises(ExceptionGroup) as error:
        await port_scanner.scan_tcp_ports("192.0.2.1", ports=range(1, 3), concurrency=2)
    network_errors, other_errors = error.value.split(OSError)
    assert network_errors is not None
    assert other_errors is not None and other_errors.subgroup(ValueError) is not None


async def test_tcp_scan_progress_includes_classified_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer = MagicMock(spec=asyncio.StreamWriter)
    reader = MagicMock(spec=asyncio.StreamReader)
    reader.read.return_value = b"some data"

    async def connect(address: str, port: int) -> tuple[MagicMock, MagicMock]:
        if port == 1:
            return reader, writer
        if port == 2:
            raise TimeoutError()
        raise ConnectionRefusedError(errno.ECONNREFUSED, "refused")

    monkeypatch.setattr("src.modules.port_scanner.asyncio.open_connection", connect)
    progress = AsyncMock()
    await port_scanner.scan_tcp_ports("192.0.2.1", ports=range(1, 513), progress=progress)
    progress.assert_awaited_once_with(512, 512, [1], 1)


@pytest.mark.parametrize(("concurrency", "limit"), [(3, 3), (None, 256)])
async def test_tcp_scan_bounds_concurrency(
    monkeypatch: pytest.MonkeyPatch, concurrency: int | None, limit: int
) -> None:
    active = 0
    maximum = 0
    writer = MagicMock(spec=asyncio.StreamWriter)
    reader = MagicMock(spec=asyncio.StreamReader)
    reader.read.return_value = b"some data"

    async def connect(address: str, port: int) -> tuple[MagicMock, MagicMock]:
        nonlocal active, maximum
        active += 1
        maximum = max(maximum, active)
        await asyncio.sleep(0.001)
        active -= 1
        return reader, writer

    monkeypatch.setattr("src.modules.port_scanner.asyncio.open_connection", connect)
    ports = range(1, limit + 3)
    result = await port_scanner.scan_tcp_ports("127.0.0.1", ports=ports, concurrency=concurrency)
    assert maximum == limit
    assert result["checked"] == len(ports) and result["open_tcp_ports"] == list(ports)


@pytest.mark.parametrize("peer_response", ["reply", "close", "silent"])
async def test_real_tcp_connection_on_loopback(peer_response: str) -> None:
    if os.getenv("STELLAR_TEST_LOCAL_NETWORK") != "1":
        pytest.skip("Set STELLAR_TEST_LOCAL_NETWORK=1 to test a real loopback connection")

    async def peer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await reader.readexactly(1)
            if peer_response == "reply":
                writer.write(b"hello")
                await writer.drain()
            elif peer_response == "silent":
                await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(peer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        result = await port_scanner.scan_tcp_ports(
            "127.0.0.1", ports=range(port, port + 1), read_timeout=0.1
        )
        assert result["open_tcp_ports"] == ([port] if peer_response == "reply" else [])
        assert result["handshake_only"] == (0 if peer_response == "reply" else 1)


async def test_real_udp_response_and_silence(monkeypatch: pytest.MonkeyPatch) -> None:
    if os.getenv("STELLAR_TEST_LOCAL_NETWORK") != "1":
        pytest.skip("Set STELLAR_TEST_LOCAL_NETWORK=1 to test real loopback sockets")
    loop = asyncio.get_running_loop()
    with (
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as speaking,
        socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as silent,
    ):
        speaking.bind(("127.0.0.1", 0))
        silent.bind(("127.0.0.1", 0))
        speaking.setblocking(False)
        open_port = speaking.getsockname()[1]
        silent_port = silent.getsockname()[1]
        monkeypatch.setattr(port_scanner, "UDP_PROBES", {open_port: b"test", silent_port: b"test"})
        monkeypatch.setattr(get_task_settings(), "udp_scan_timeout_seconds", 0.05)

        async def respond() -> None:
            _, peer = await loop.sock_recvfrom(speaking, 100)
            await loop.sock_sendto(speaking, b"reply", peer)

        responder = asyncio.create_task(respond())
        try:
            result = await port_scanner.scan_udp_ports("127.0.0.1")
            await responder
        finally:
            responder.cancel()
        assert result["open"] == [open_port]
        assert result["open_or_filtered"] == [silent_port]
