"""A peer that stops reading must not affect anyone but itself."""

from __future__ import annotations

import asyncio
import contextlib
import json
import socket
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field

import pytest
from jmcore.models import MessageEnvelope, NetworkType
from jmcore.protocol import JM_VERSION, MessageType
from jmcore.settings import DirectoryServerSettings

from directory_server.heartbeat import HeartbeatConfig
from directory_server.server import DirectoryServer


@dataclass
class Client:
    nick: str
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter

    async def send(self, kind: MessageType, payload: str) -> None:
        self.writer.write(MessageEnvelope(message_type=kind, payload=payload).to_bytes() + b"\r\n")
        await self.writer.drain()

    async def privmsg(self, to_nick: str, body: str) -> None:
        await self.send(MessageType.PRIVMSG, f"{self.nick}!{to_nick}!{body} key sig")

    async def wait_for(self, text: bytes, timeout: float) -> None:
        async with asyncio.timeout(timeout):
            while text not in await self.reader.readuntil(b"\n"):
                pass


@dataclass
class Directory:
    server: DirectoryServer
    clients: list[Client] = field(default_factory=list)

    async def join(
        self, nick: str, *, small_buffers: bool = False, features: dict[str, bool] | None = None
    ) -> Client:
        assert self.server.server is not None
        port = self.server.server.sockets[0].getsockname()[1]
        sock = socket.socket()
        if small_buffers:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", port))
        reader, writer = await asyncio.open_connection(
            sock=sock, limit=2048 if small_buffers else 2**17
        )
        client = Client(nick, reader, writer)
        self.clients.append(client)
        handshake = {
            "app-name": "JoinMarket",
            "directory": False,
            "location-string": "NOT-SERVING-ONION",
            "proto-ver": JM_VERSION,
            "features": features or {},
            "nick": nick,
            "network": "mainnet",
        }
        await client.send(MessageType.HANDSHAKE, json.dumps(handshake))
        await reader.readuntil(b"\n")
        await wait_until(lambda: any(p.nick == nick for p in self.connected()))
        return client

    def connected(self) -> list:
        return self.server.peer_registry.get_all_connected()

    def write_buffer(self, nick: str) -> int:
        """Bytes the directory could not hand to the kernel because ``nick`` is not reading."""
        connection_id = self.server.peer_registry.get_connection_id(nick)
        assert connection_id is not None
        connection = self.server.connections.get(connection_id)
        assert connection is not None
        return connection.writer.transport.get_write_buffer_size()  # type: ignore[attr-defined]


async def wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0.01)


@contextlib.asynccontextmanager
async def flooding(sender: Client, to_nick: str) -> AsyncIterator[None]:
    async def flood() -> None:
        while True:
            await sender.privmsg(to_nick, "z" * 50_000)
            await asyncio.sleep(0.001)

    task = asyncio.create_task(flood())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.fixture
async def directory() -> AsyncIterator[Directory]:
    settings = DirectoryServerSettings(host="127.0.0.1", port=0, health_check_port=0)
    server = DirectoryServer(settings, NetworkType.MAINNET, "J5directoryOOOOO")
    task = asyncio.create_task(server.start())
    await wait_until(lambda: server.server is not None)
    directory = Directory(server)
    try:
        yield directory
    finally:
        await asyncio.wait_for(server.stop(), timeout=15)
        for client in directory.clients:
            client.writer.transport.abort()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_sender_continues_after_its_recipient_times_out(
    directory: Directory, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("directory_server.server._DIRECTORY_SEND_TIMEOUT_SEC", 0.3)
    await directory.join("stalled", small_buffers=True)
    sender = await directory.join("sender")
    taker = await directory.join("taker")

    async with flooding(sender, "stalled"):
        await wait_until(lambda: all(p.nick != "stalled" for p in directory.connected()), 10)
    await sender.privmsg("taker", "urgent")

    await taker.wait_for(b"urgent", timeout=3)


@pytest.mark.asyncio
async def test_heartbeat_survives_evicting_a_stalled_peer(directory: Directory) -> None:
    heartbeat = directory.server.heartbeat
    await heartbeat.stop()
    await directory.join("stalled", small_buffers=True)
    filler = await directory.join("filler")
    async with flooding(filler, "stalled"):
        await wait_until(lambda: directory.write_buffer("stalled") > 65536)

    heartbeat.config = HeartbeatConfig(
        sweep_interval_sec=0.05, idle_threshold_sec=100, hard_evict_sec=0.3
    )
    heartbeat.start()
    await wait_until(lambda: all(p.nick != "stalled" for p in directory.connected()))
    await directory.join("idle")

    await wait_until(lambda: all(p.nick != "idle" for p in directory.connected()))


@pytest.mark.asyncio
async def test_shutdown_does_not_wait_for_a_stalled_peer(directory: Directory) -> None:
    await directory.join("stalled", small_buffers=True)
    filler = await directory.join("filler")
    async with flooding(filler, "stalled"):
        await wait_until(lambda: directory.write_buffer("stalled") > 65536)

    await asyncio.wait_for(directory.server.stop(), timeout=8)

    assert len(directory.server.connections) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["PUBLIC", "stalled"])
async def test_stalled_recipient_does_not_delay_other_messages(
    directory: Directory, target: str
) -> None:
    await directory.join("stalled", small_buffers=True)
    filler = await directory.join("filler")
    maker = await directory.join("maker")
    taker = await directory.join("taker")

    async with flooding(filler, "stalled"):
        await wait_until(lambda: directory.server._backlog_drops > 0)
        kind = MessageType.PUBMSG if target == "PUBLIC" else MessageType.PRIVMSG
        await maker.send(kind, f"maker!{target}!hello key sig")
        await maker.privmsg("taker", "urgent")
        await taker.wait_for(b"urgent", timeout=3)

    assert any(p.nick == "stalled" for p in directory.connected())


@pytest.mark.asyncio
@pytest.mark.parametrize("flooders", [1, 5])
async def test_flooders_cannot_crowd_out_an_honest_sender(
    directory: Directory, flooders: int
) -> None:
    victim = await directory.join("victim", small_buffers=True)
    maker = await directory.join("maker")
    messages = 20

    async with contextlib.AsyncExitStack() as stack:
        for index in range(flooders):
            flooder = await directory.join(f"flooder{index}")
            await stack.enter_async_context(flooding(flooder, "victim"))
        await wait_until(lambda: directory.server._backlog_drops > 0)
        for index in range(messages):
            await maker.privmsg("victim", f"honest-{index}-")
        await maker.send(MessageType.PING, "")
        await maker.reader.readuntil(b"\n")

    received = b""
    async with asyncio.timeout(20):
        while f"honest-{messages - 1}-".encode() not in received:
            received += await victim.reader.read(2**16)
    positions = [received.find(f"honest-{index}-".encode()) for index in range(messages)]
    assert -1 not in positions
    assert positions == sorted(positions)


@pytest.mark.asyncio
async def test_heartbeat_probe_reaches_a_slow_peer_before_the_backlog(
    directory: Directory,
) -> None:
    heartbeat = directory.server.heartbeat
    await heartbeat.stop()
    slow = await directory.join("slow", small_buffers=True, features={"ping": True})
    async with contextlib.AsyncExitStack() as stack:
        for index in range(5):
            flooder = await directory.join(f"flooder{index}")
            await stack.enter_async_context(flooding(flooder, "slow"))
        await wait_until(lambda: directory.server._backlog_drops > 0)
        heartbeat.config = HeartbeatConfig(idle_threshold_sec=0, pong_wait_sec=30)
        sweep = asyncio.create_task(heartbeat._sweep())
        await wait_until(lambda: len(heartbeat.pong_pending) > 0)

        received = b""
        async with asyncio.timeout(20):
            while b'"type": 798' not in received:
                received += await slow.reader.read(2**16)
        sweep.cancel()
        await asyncio.gather(sweep, return_exceptions=True)

    # At 30 kB/s this leaves time to answer within the default PONG limit.
    assert len(received) < 600_000


@pytest.mark.asyncio
async def test_disconnect_notice_follows_the_departed_peers_messages(directory: Directory) -> None:
    observer = await directory.join("observer")
    leaving = await directory.join("leaving")
    for index in range(50):
        await leaving.privmsg("observer", f"last-{index}-")
    leaving.writer.close()

    lines: list[bytes] = []
    async with asyncio.timeout(5):
        while not lines or b"leaving;NOT-SERVING-ONION;D" not in lines[-1]:
            lines.append(await observer.reader.readuntil(b"\n"))
    assert sum(b"!last-" in line for line in lines[:-1]) == 50


@pytest.mark.asyncio
async def test_backlog_is_discarded_when_the_peer_leaves(directory: Directory) -> None:
    stalled = await directory.join("stalled", small_buffers=True)
    filler = await directory.join("filler")
    async with flooding(filler, "stalled"):
        await wait_until(lambda: directory.server._backlog_drops > 0)
        assert len(directory.server._outboxes) == 1
        stalled.writer.transport.abort()
        await wait_until(lambda: all(p.nick != "stalled" for p in directory.connected()))

    # Only the filler remains, and it received the disconnect notice.
    filler_connection = directory.server.peer_registry.get_connection_id("filler")
    assert set(directory.server._outboxes) <= {filler_connection}
