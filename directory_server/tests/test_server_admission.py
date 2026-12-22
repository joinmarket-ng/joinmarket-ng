from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable

import pytest
from jmcore.crypto import NickIdentity
from jmcore.models import MessageEnvelope, NetworkType
from jmcore.protocol import FEATURE_NICK_AUTH, JM_VERSION, MessageType
from jmcore.settings import DirectoryServerSettings

from directory_server.server import DirectoryServer


async def _wait_until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(1.0):
        while not predicate():
            await asyncio.sleep(0.01)


async def _connect_without_handshake(
    port: int,
) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection("127.0.0.1", port)


async def _closed_by_server(reader: asyncio.StreamReader) -> bool:
    try:
        return await asyncio.wait_for(reader.read(), timeout=0.2) == b""
    except ConnectionResetError:
        return True
    except TimeoutError:
        return False


@pytest.mark.anyio
async def test_pending_handshake_admission_is_bounded_and_reclaimed() -> None:
    settings = DirectoryServerSettings(
        host="127.0.0.1",
        port=0,
        max_peers=2,
        health_check_port=0,
    )
    server = DirectoryServer(settings, NetworkType.MAINNET, "J5TestNickOOOOOO")
    server.server = await asyncio.start_server(
        server._client_connected, settings.host, settings.port
    )
    port = server.server.sockets[0].getsockname()[1]
    writers: list[asyncio.StreamWriter] = []

    try:
        established_reader, established_writer = await _connect_without_handshake(port)
        writers.append(established_writer)
        handshake = MessageEnvelope(
            message_type=MessageType.HANDSHAKE,
            payload=json.dumps(
                {
                    "app-name": "joinmarket",
                    "directory": False,
                    "location-string": "NOT-SERVING-ONION",
                    "proto-ver": JM_VERSION,
                    "features": {},
                    "nick": "established",
                    "network": "mainnet",
                }
            ),
        )
        established_writer.write(handshake.to_bytes() + b"\n")
        await established_writer.drain()
        response = MessageEnvelope.from_bytes(
            (await asyncio.wait_for(established_reader.readuntil(b"\n"), timeout=1.0)).rstrip(b"\n")
        )
        assert response.message_type == MessageType.DN_HANDSHAKE
        await _wait_until(lambda: server.peer_registry.count() == 1)
        await _wait_until(lambda: len(server._pending_handshakes) == 0)

        pending_reader_one, pending_writer_one = await _connect_without_handshake(port)
        pending_reader_two, pending_writer_two = await _connect_without_handshake(port)
        writers.extend((pending_writer_one, pending_writer_two))
        await _wait_until(lambda: len(server._pending_handshakes) == 2)
        assert server.connections.max_connections == 4
        assert len(server.connections) == 3

        established_connection_id = server.peer_registry.get_connection_id("established")
        assert established_connection_id is not None
        await server._send_to_peer("established", b"still-connected", established_connection_id)
        assert await asyncio.wait_for(established_reader.readuntil(b"\n"), timeout=1.0) == (
            b"still-connected\r\n"
        )

        pending_reader_three, pending_writer_three = await _connect_without_handshake(port)
        writers.append(pending_writer_three)
        assert await _closed_by_server(pending_reader_one)
        assert not await _closed_by_server(pending_reader_two)
        assert not await _closed_by_server(pending_reader_three)
        assert len(server._pending_handshakes) == 2
        assert len(server.connections) == 3

        pending_writer_two.close()
        await pending_writer_two.wait_closed()
        await _wait_until(lambda: len(server._pending_handshakes) == 1)
    finally:
        for writer in writers:
            writer.close()
        for writer in writers:
            with contextlib.suppress(Exception):
                await writer.wait_closed()
        await server.stop()


@pytest.mark.anyio
async def test_peer_stalling_nick_authentication_cannot_keep_a_slot() -> None:
    settings = DirectoryServerSettings(
        host="127.0.0.1",
        port=0,
        max_peers=1,
        health_check_port=0,
        nick_auth_directory_id="test:directory",
    )
    server = DirectoryServer(settings, NetworkType.MAINNET, "J5TestNickOOOOOO")
    server.server = await asyncio.start_server(
        server._client_connected, settings.host, settings.port
    )
    port = server.server.sockets[0].getsockname()[1]
    handshake = MessageEnvelope(
        message_type=MessageType.HANDSHAKE,
        payload=json.dumps(
            {
                "app-name": "joinmarket",
                "directory": False,
                "location-string": "NOT-SERVING-ONION",
                "proto-ver": JM_VERSION,
                "features": {FEATURE_NICK_AUTH: True},
                "nick": NickIdentity(JM_VERSION).nick,
                "network": "mainnet",
            }
        ),
    )
    stalled_reader, stalled_writer = await _connect_without_handshake(port)
    try:
        stalled_writer.write(handshake.to_bytes() + b"\n")
        await stalled_writer.drain()
        for expected in (MessageType.DN_HANDSHAKE, MessageType.NICK_AUTH_CHALLENGE):
            line = await asyncio.wait_for(stalled_reader.readuntil(b"\n"), timeout=1.0)
            assert MessageEnvelope.from_bytes(line.rstrip()).message_type == expected
        await _wait_until(lambda: len(server._awaited_connections) == 1)

        new_reader, new_writer = await _connect_without_handshake(port)
        assert await _closed_by_server(stalled_reader)
        assert not await _closed_by_server(new_reader)
        new_writer.close()
    finally:
        stalled_writer.close()
        await server.stop()


def test_read_buffer_is_bounded_by_line_length_not_message_size() -> None:
    settings = DirectoryServerSettings(host="127.0.0.1", port=0, health_check_port=0)
    server = DirectoryServer(settings, NetworkType.MAINNET, "J5TestNickOOOOOO")

    assert settings.max_message_size > settings.max_line_length
    assert server.stream_read_limit == settings.max_line_length + 2


@pytest.mark.anyio
async def test_maximum_length_line_with_crlf_still_fits_the_read_buffer() -> None:
    settings = DirectoryServerSettings(host="127.0.0.1", port=0, health_check_port=0)
    server = DirectoryServer(settings, NetworkType.MAINNET, "J5TestNickOOOOOO")
    reader = asyncio.StreamReader(limit=server.stream_read_limit)
    reader.feed_data(b"x" * settings.max_line_length + b"\r\n")

    line = await reader.readuntil(b"\n")

    assert len(line) == settings.max_line_length + 2


@pytest.mark.anyio
async def test_unterminated_input_past_the_line_limit_disconnects_promptly() -> None:
    settings = DirectoryServerSettings(host="127.0.0.1", port=0, health_check_port=0)
    server = DirectoryServer(settings, NetworkType.MAINNET, "J5TestNickOOOOOO")
    server.server = await asyncio.start_server(
        server._client_connected,
        settings.host,
        settings.port,
        limit=server.stream_read_limit,
    )
    port = server.server.sockets[0].getsockname()[1]
    reader, writer = await _connect_without_handshake(port)
    try:
        writer.write(b"x" * (settings.max_line_length * 2))
        await writer.drain()

        # Without the bound this waits for the 30 second handshake timeout. The
        # server closes with our bytes unread, so the close may arrive as a reset.
        try:
            remaining = await asyncio.wait_for(reader.read(), timeout=5.0)
        except ConnectionResetError:
            remaining = b""
        assert remaining == b""
    finally:
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        await server.stop()
