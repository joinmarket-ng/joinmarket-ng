"""
Main directory server implementation using asyncio.

Implements Open/Closed Principle: extensible without modification.
"""

import asyncio
import contextlib
import json
import secrets
import socket
from datetime import UTC, datetime
from functools import partial
from typing import Literal
from uuid import uuid4
from weakref import WeakValueDictionary

from jmcore.models import MessageEnvelope, NetworkType, PeerInfo, PeerStatus
from jmcore.network import Connection, ConnectionPool, TCPConnection, close_or_abort
from jmcore.network import ConnectionError as PeerConnectionError
from jmcore.nick_auth import (
    NickAuthChallenge,
    NickAuthMode,
    NickAuthProof,
    NickAuthResult,
    parse_strict_json_object,
    verify_nick_auth_proof,
)
from jmcore.notifications import get_notifier
from jmcore.protocol import MessageType
from jmcore.rate_limiter import RateLimitAction, RateLimiter
from jmcore.settings import DirectoryServerSettings
from jmcore.tasks import spawn_task
from jmcore.version import __version__
from loguru import logger

from directory_server.handshake_handler import HandshakeError, HandshakeHandler
from directory_server.health import HealthCheckServer
from directory_server.heartbeat import HeartbeatConfig, HeartbeatManager
from directory_server.message_router import MessageRouter
from directory_server.outbox import BacklogBudget, Outbox
from directory_server.peer_registry import (
    PeerOwnershipConflictError,
    PeerRegistry,
    RegistrationResult,
)

_DIRECTORY_SEND_TIMEOUT_SEC = 30.0
# Outbox source for the directory's own messages. No peer can have an empty nick.
_DIRECTORY_SOURCE = ""
# Linux may otherwise buffer megabytes per connection. A slow peer would receive a
# heartbeat probe only after reading all of that, too late to answer it in time.
_SOCKET_SEND_BUFFER_BYTES = 128 * 1024
_MAX_PENDING_HANDSHAKES = 128
_TRAFFIC_SUMMARY_INTERVAL_SEC = 60.0


def build_motd(user_motd: str) -> str:
    """
    Build the MOTD string with version information.

    If the user-provided MOTD doesn't contain version info, append it.
    This ensures clients can see the JoinMarket NG version like:
    "JoinMarket NG version: 0.9.0"
    """
    version_line = f"JoinMarket NG version: {__version__}"

    # If user already included version info, use their MOTD as-is
    if "VERSION" in user_motd.upper():
        return user_motd

    # Append version info to user's MOTD
    return f"{user_motd}\n{version_line}"


class DirectoryServer:
    def __init__(self, settings: DirectoryServerSettings, network: NetworkType, server_nick: str):
        self.settings = settings
        self.network = network
        self.server_nick = server_nick

        self.peer_registry = PeerRegistry(max_peers=settings.max_peers)
        self._pending_handshake_cap = min(settings.max_peers, _MAX_PENDING_HANDSHAKES)
        self._pending_handshakes: set[str] = set()
        # Pending connections that owe us a message, longest wait first.
        self._awaited_connections: dict[str, TCPConnection] = {}
        self._pending_handshake_rejections = 0
        self.connections = ConnectionPool(
            max_connections=settings.max_peers + self._pending_handshake_cap
        )
        self.peer_key_to_conn_id: dict[str, str] = {}
        self._owner_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # Relayed messages by connection ID, created on the first relay to a peer.
        self._outboxes: dict[str, Outbox] = {}
        self._backlog_budget = BacklogBudget()
        self._backlog_drops = 0

        # Heartbeat manager for peer liveness detection
        heartbeat_config = HeartbeatConfig(
            sweep_interval_sec=settings.heartbeat_sweep_interval,
            idle_threshold_sec=settings.heartbeat_idle_threshold,
            hard_evict_sec=settings.heartbeat_hard_evict,
            pong_wait_sec=settings.heartbeat_pong_wait,
        )
        self.heartbeat = HeartbeatManager(
            peer_registry=self.peer_registry,
            send_callback=self._send_probe,
            evict_callback=self._evict_peer,
            config=heartbeat_config,
            server_nick=server_nick,
        )

        self.message_router = MessageRouter(
            peer_registry=self.peer_registry,
            send_callback=self._send_to_peer,
            relay_callback=self._relay_to_peer,
            broadcast_batch_size=settings.broadcast_batch_size,
            on_pong=self.heartbeat.handle_pong,
        )
        self.handshake_handler = HandshakeHandler(
            network=self.network,
            server_nick=server_nick,
            motd=build_motd(settings.motd),
            nick_auth_mode=settings.nick_auth_mode,
            nick_auth_directory_id=settings.nick_auth_directory_id,
        )
        if (
            settings.nick_auth_mode is not NickAuthMode.DISABLED
            and settings.nick_auth_directory_id is None
        ):
            logger.warning(
                "Directory nick authentication is not advertised because "
                "nick_auth_directory_id is unset"
            )
        configured_auth_timeout = float(settings.nick_auth_timeout)
        self.nick_auth_timeout = min(max(configured_auth_timeout, 0.1), 30.0)
        # Rate limit by connection ID to prevent nick spoofing attacks.
        # A malicious peer could claim another's nick and spam to get them rate limited.
        # Using connection ID ensures each physical connection has its own bucket.
        self.rate_limiter = RateLimiter(
            rate_limit=settings.message_rate_limit,
            burst_limit=settings.message_burst_limit,
            disconnect_threshold=settings.rate_limit_disconnect_threshold
            if settings.rate_limit_disconnect_threshold > 0
            else None,
        )

        self.server: asyncio.Server | None = None
        self._shutdown = False
        self._start_time = datetime.now(UTC)
        self._client_tasks: set[asyncio.Task[None]] = set()
        self._traffic_summary_task: asyncio.Task[None] | None = None
        self._summarized_rate_limit_violations = 0
        self.health_server = HealthCheckServer(
            host=settings.health_check_host, port=settings.health_check_port
        )

    @property
    def stream_read_limit(self) -> int:
        """Bytes a peer may buffer before its line must end.

        Lines longer than ``max_line_length`` are rejected after reading, so a
        larger buffer only lets each connection park unparsed bytes; at the
        peer cap that sum exceeds the deployment memory limit. The extra two
        bytes keep a maximum-length line terminated by CRLF readable.
        """
        return min(self.settings.max_message_size, self.settings.max_line_length + 2)

    async def start(self) -> None:
        self.server = await asyncio.start_server(
            self._client_connected,
            self.settings.host,
            self.settings.port,
            limit=self.stream_read_limit,
        )

        addr = self.server.sockets[0].getsockname()
        logger.info(
            f"Directory server started on {addr[0]}:{addr[1]} (network: {self.network.value})"
        )

        self.health_server.start(self)
        self.heartbeat.start()
        self._traffic_summary_task = asyncio.create_task(self._periodic_traffic_summary())

        async with self.server:
            await self.server.serve_forever()

    async def _periodic_traffic_summary(self) -> None:
        """Log one INFO line per window with relay outcomes, only when there was traffic.

        Per-message relay logging is DEBUG, so this is the operator's view of
        load under normal and flood conditions without a log volume that
        scales with the message rate.
        """
        while not self._shutdown:
            await asyncio.sleep(_TRAFFIC_SUMMARY_INTERVAL_SEC)
            self.log_traffic_summary()

    def log_traffic_summary(self) -> None:
        counts = self.message_router.take_privmsg_counts()
        total_violations = self.rate_limiter.get_recorded_violations()
        violations = max(0, total_violations - self._summarized_rate_limit_violations)
        self._summarized_rate_limit_violations = total_violations
        backlog_drops, self._backlog_drops = self._backlog_drops, 0
        if not counts.any() and not violations and not backlog_drops:
            return
        logger.info(
            f"Traffic (last {_TRAFFIC_SUMMARY_INTERVAL_SEC:.0f}s): "
            f"privmsg relayed={counts.relayed} unknown_target={counts.unknown_target} "
            f"invalid={counts.invalid}; backlog_drops={backlog_drops}; "
            f"rate_limit_drops={violations}; peers={len(self.connections)}"
        )

    async def _client_connected(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Wrapper to track client handler tasks for proper shutdown."""
        task = asyncio.current_task()
        if task:
            self._client_tasks.add(task)
            task.add_done_callback(self._client_tasks.discard)
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, _SOCKET_SEND_BUFFER_BYTES)
        await self._handle_client(reader, writer)

    async def stop(self) -> None:
        logger.info("Shutting down directory server...")
        self._shutdown = True

        if self._traffic_summary_task is not None:
            self._traffic_summary_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._traffic_summary_task
            self._traffic_summary_task = None
        await self.heartbeat.stop()
        self.health_server.stop()

        # Cancel all client handler tasks before closing server
        # This is required for Python 3.12+ where wait_closed() waits for handlers
        if self._client_tasks:
            logger.debug(f"Cancelling {len(self._client_tasks)} client handler tasks...")
            for task in self._client_tasks:
                task.cancel()
            # Wait for tasks to finish cancellation with timeout
            await asyncio.wait(self._client_tasks, timeout=5.0)
            self._client_tasks.clear()

        if self.server:
            self.server.close()
            # Use timeout on wait_closed() as safety net for edge cases
            try:
                await asyncio.wait_for(self.server.wait_closed(), timeout=5.0)
            except TimeoutError:
                logger.warning("Server wait_closed() timed out after 5s")

        for connection_id in list(self._outboxes):
            self._close_outbox(connection_id)
        await self.connections.close_all()
        logger.info("Directory server stopped")

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        peer_addr = writer.get_extra_info("peername")
        remote_id = f"{peer_addr[0]}:{peer_addr[1]}"
        conn_id = uuid4().hex
        logger.bind(sensitive=True).trace(f"New connection {conn_id} from {remote_id}")

        transport = writer.transport
        # Set reasonable write buffer limits (64KB high, 16KB low)
        # This allows some buffering while preventing memory bloat
        transport.set_write_buffer_limits(high=65536, low=16384)  # type: ignore[union-attr]
        sock = transport.get_extra_info("socket")
        if sock:
            import socket

            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

        connection = TCPConnection(reader, writer, self.settings.max_message_size)
        peer_key: str | None = None

        if (
            len(self._pending_handshakes) >= self._pending_handshake_cap
            and not self._evict_longest_awaited_connection()
        ):
            self._pending_handshake_rejections += 1
            if self._pending_handshake_rejections % 50 == 1:
                logger.debug("Rejecting connection because pending handshake capacity is full")
            with contextlib.suppress(Exception):
                await connection.close()
            return

        # Reserve before the first await so concurrent callbacks cannot over-admit.
        self._pending_handshakes.add(conn_id)

        try:
            try:
                self.connections.add(conn_id, connection)
                peer_key = await self._perform_handshake(connection, conn_id)
            finally:
                self._pending_handshakes.discard(conn_id)
            if not peer_key:
                return

            await self._handle_peer_messages(connection, conn_id, peer_key)

        except Exception as e:
            logger.error("Error handling client connection")
            logger.bind(sensitive=True).error(f"Error handling client {conn_id}: {e}")
        finally:
            await self._cleanup_peer(connection, conn_id, peer_key)

    def _evict_longest_awaited_connection(self) -> bool:
        """Free one handshake slot held by a peer that is not talking to us.

        Holding a slot costs a peer nothing, so refusing newcomers instead would
        let a few idle sockets lock everyone out.
        """
        conn_id = next(iter(self._awaited_connections), None)
        if conn_id is None:
            return False
        self._awaited_connections.pop(conn_id).abort()
        self._pending_handshakes.discard(conn_id)
        self.connections.remove(conn_id)
        return True

    async def _receive_while_pending(
        self, connection: TCPConnection, conn_id: str, timeout: float
    ) -> bytes:
        self._awaited_connections[conn_id] = connection
        try:
            return await asyncio.wait_for(connection.receive(), timeout=timeout)
        finally:
            self._awaited_connections.pop(conn_id, None)

    async def _perform_handshake(self, connection: TCPConnection, conn_id: str) -> str | None:
        try:
            logger.bind(sensitive=True).trace(f"[{conn_id}] Waiting for handshake message...")
            data = await self._receive_while_pending(connection, conn_id, 30.0)
            logger.bind(sensitive=True).trace(f"[{conn_id}] Received {len(data)} handshake bytes")

            envelope = MessageEnvelope.from_bytes(
                data,
                max_line_length=self.settings.max_line_length,
                max_json_nesting_depth=self.settings.max_json_nesting_depth,
            )
            logger.bind(sensitive=True).trace(
                f"[{conn_id}] Parsed envelope: type={envelope.message_type}, payload_len={len(envelope.payload)}"
            )

            if envelope.message_type != MessageType.HANDSHAKE:
                logger.bind(sensitive=True).warning(
                    f"[{conn_id}] Expected handshake, got {envelope.message_type}"
                )
                return None

            peer_info, response = self.handshake_handler.process_handshake(
                envelope.payload, conn_id
            )
            logger.bind(sensitive=True).trace(
                f"[{conn_id}] Handshake processed: peer_nick={peer_info.nick}, location={peer_info.location_string}"
            )

            response_envelope = MessageEnvelope(
                message_type=MessageType.DN_HANDSHAKE, payload=json.dumps(response)
            )
            response_bytes = response_envelope.to_bytes()
            logger.bind(sensitive=True).trace(
                f"[{conn_id}] Sending handshake response: {len(response_bytes)} bytes"
            )

            if response.get("accepted") is not True:
                await connection.send(response_bytes)
                return None

            if self.handshake_handler.negotiates_nick_auth(peer_info):
                await connection.send(response_bytes)
                verified_pubkey = await self._perform_nick_auth(
                    connection,
                    conn_id,
                    peer_info,
                    envelope.payload,
                )
                if verified_pubkey is None:
                    return None
                try:
                    registration = await self._register_peer(
                        peer_info,
                        conn_id,
                        verified_pubkey=verified_pubkey,
                    )
                except (PeerOwnershipConflictError, ValueError):
                    await self._send_nick_auth_result(connection, "policy", safe=True)
                    logger.bind(sensitive=True).info(
                        f"[{conn_id}] Rejected verified ownership collision for {peer_info.nick}"
                    )
                    return None
                await self._close_displaced_connections(registration)
                try:
                    async with self._owner_lock(registration.peer_key):
                        if not self.peer_registry.is_current_owner(
                            registration.peer_key,
                            conn_id,
                        ):
                            return None
                        await self._send_nick_auth_result(connection, "ok")
                        if not self.peer_registry.update_status(
                            registration.peer_key,
                            PeerStatus.HANDSHAKED,
                            expected_connection_id=conn_id,
                        ):
                            return None
                except Exception:
                    await self._rollback_registration(registration.peer_key, conn_id)
                    raise
                return registration.peer_key

            try:
                registration = await self._register_peer(peer_info, conn_id)
            except (PeerOwnershipConflictError, ValueError) as e:
                rejection = MessageEnvelope(
                    message_type=MessageType.DN_HANDSHAKE,
                    payload=json.dumps(self.handshake_handler.create_rejection_response(str(e))),
                )
                await connection.send(rejection.to_bytes())
                logger.bind(sensitive=True).info(
                    f"[{conn_id}] Rejected duplicate peer ownership for {peer_info.nick}"
                )
                return None

            peer_key = registration.peer_key
            logger.bind(sensitive=True).trace(f"[{conn_id}] Peer registered in registry")

            try:
                async with self._owner_lock(peer_key):
                    if not self.peer_registry.is_current_owner(peer_key, conn_id):
                        return None
                    await connection.send(response_bytes)
                logger.bind(sensitive=True).trace(
                    f"[{conn_id}] Handshake response sent successfully"
                )
                # Small delay to let client process the handshake response
                await asyncio.sleep(0.05)
            except Exception as e:
                logger.error("Failed to send handshake response")
                logger.bind(sensitive=True).error(
                    f"[{conn_id}] Failed to send handshake response: {e}"
                )
                await self._rollback_registration(peer_key, conn_id)
                raise

            async with self._owner_lock(peer_key):
                if not self.peer_registry.update_status(
                    peer_key, PeerStatus.HANDSHAKED, expected_connection_id=conn_id
                ):
                    return None
            logger.bind(sensitive=True).trace(f"[{conn_id}] Peer key mapped: {peer_key}")

            logger.bind(sensitive=True).trace(
                f"[{conn_id}] Handshake complete for {peer_key} (nick={peer_info.nick})"
            )

            return peer_key

        except HandshakeError as e:
            logger.warning("Peer handshake failed")
            logger.bind(sensitive=True).warning(f"[{conn_id}] Handshake failed: {e}")
            return None
        except TimeoutError:
            logger.bind(sensitive=True).warning(f"[{conn_id}] Handshake timeout (30s)")
            return None
        except PeerConnectionError as e:
            logger.bind(sensitive=True).debug(f"[{conn_id}] Closed during handshake: {e}")
            return None
        except Exception as e:
            logger.error("Peer handshake error")
            logger.bind(sensitive=True).error(f"[{conn_id}] Handshake error: {e}", exc_info=True)
            return None

    async def _perform_nick_auth(
        self,
        connection: TCPConnection,
        conn_id: str,
        peer_info: PeerInfo,
        handshake_line: str,
    ) -> str | None:
        directory_id = self.handshake_handler.nick_auth_directory_id
        if directory_id is None:
            return None

        challenge = NickAuthChallenge.from_payload(
            {
                "challenge": secrets.token_hex(32),
                "directory-id": directory_id,
            }
        )
        challenge_envelope = MessageEnvelope(
            message_type=MessageType.NICK_AUTH_CHALLENGE,
            payload=challenge.to_json(),
        )
        await asyncio.wait_for(
            connection.send(challenge_envelope.to_bytes()),
            timeout=self.nick_auth_timeout,
        )

        try:
            data = await self._receive_while_pending(connection, conn_id, self.nick_auth_timeout)
        except TimeoutError:
            logger.bind(sensitive=True).info(f"[{conn_id}] Nick authentication timed out")
            await self._send_nick_auth_result(connection, "expired", safe=True)
            return None

        try:
            parse_strict_json_object(data)
            proof_envelope = MessageEnvelope.from_bytes(
                data,
                max_line_length=self.settings.max_line_length,
                max_json_nesting_depth=self.settings.max_json_nesting_depth,
            )
            if proof_envelope.message_type != MessageType.NICK_AUTH_PROOF:
                raise ValueError("unexpected nick authentication message type")
            proof = NickAuthProof.parse(proof_envelope.payload)
        except Exception:
            logger.bind(sensitive=True).info(
                f"[{conn_id}] Nick authentication payload was malformed"
            )
            await self._send_nick_auth_result(connection, "malformed", safe=True)
            return None

        if not verify_nick_auth_proof(
            proof,
            expected_challenge=challenge.challenge,
            expected_directory_id=directory_id,
            handshake_line=handshake_line,
            nick=peer_info.nick,
            protocol_version=peer_info.protocol_version,
        ):
            logger.bind(sensitive=True).info(f"[{conn_id}] Nick authentication proof was invalid")
            await self._send_nick_auth_result(connection, "invalid", safe=True)
            return None

        return proof.pubkey

    async def _send_nick_auth_result(
        self,
        connection: TCPConnection,
        code: Literal["ok", "malformed", "expired", "invalid", "policy"],
        *,
        safe: bool = False,
    ) -> None:
        result = NickAuthResult(code=code, verified=code == "ok")
        envelope = MessageEnvelope(
            message_type=MessageType.NICK_AUTH_RESULT,
            payload=result.to_json(),
        )
        send_result = connection.send(envelope.to_bytes())
        if safe:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(send_result, timeout=self.nick_auth_timeout)
            return
        await asyncio.wait_for(send_result, timeout=self.nick_auth_timeout)

    def _owner_lock(self, peer_key: str) -> asyncio.Lock:
        lock = self._owner_locks.get(peer_key)
        if lock is None:
            lock = asyncio.Lock()
            self._owner_locks[peer_key] = lock
        return lock

    async def _register_peer(
        self,
        peer: PeerInfo,
        connection_id: str,
        *,
        verified_pubkey: bytes | str | None = None,
    ) -> RegistrationResult:
        """Serialize registration with writes to the affected nick owner."""
        async with self._owner_lock(peer.nick):
            registration = self.peer_registry.register(
                peer,
                connection_id,
                verified_pubkey=verified_pubkey,
            )
            self._activate_registration(registration)
            return registration

    def _activate_registration(self, registration: RegistrationResult) -> None:
        for displaced in registration.displaced:
            self._close_outbox(displaced.connection_id)
            self.heartbeat.forget_owner(displaced.peer_key, displaced.connection_id)
            self.message_router.remove_peer_offers(
                displaced.peer_key,
                displaced.connection_id,
            )
            if self.peer_key_to_conn_id.get(displaced.peer_key) == displaced.connection_id:
                del self.peer_key_to_conn_id[displaced.peer_key]
        self.peer_key_to_conn_id[registration.peer_key] = registration.connection_id

    async def _close_displaced_connections(self, registration: RegistrationResult) -> None:
        for displaced in registration.displaced:
            await self.message_router.broadcast_displaced_peer_disconnect(
                displaced.peer,
                displaced.connection_id,
            )
            connection = self.connections.get(displaced.connection_id)
            if connection is not None:
                await close_or_abort(connection)

    async def _rollback_registration(self, peer_key: str, connection_id: str) -> None:
        await self._remove_owned_peer_state(
            peer_key,
            connection_id,
            broadcast_disconnect=False,
        )

    async def _remove_owned_peer_state(
        self,
        peer_key: str,
        connection_id: str,
        *,
        broadcast_disconnect: bool = True,
    ) -> PeerInfo | None:
        """Remove all state for one exact owner while blocking replacement and routing writes."""
        peer: PeerInfo | None = None
        disconnect_snapshot: PeerInfo | None = None
        was_visible = False
        async with self._owner_lock(peer_key):
            if not self.peer_registry.is_current_owner(peer_key, connection_id):
                return None
            peer = self.peer_registry.get_by_key(peer_key)
            if peer is None:
                return None

            was_visible = peer.status is PeerStatus.HANDSHAKED
            if was_visible:
                disconnect_snapshot = peer.model_copy()
            self.peer_registry.update_status(peer_key, PeerStatus.DISCONNECTED, connection_id)
            self.peer_registry.unregister(peer_key, connection_id)
            self._close_outbox(connection_id)
            self.message_router.remove_peer_offers(peer_key, connection_id)
            self.heartbeat.forget_owner(peer_key, connection_id)
            if self.peer_key_to_conn_id.get(peer_key) == connection_id:
                del self.peer_key_to_conn_id[peer_key]

        # Never hold an owner lock while sending to other owners. Concurrent
        # disconnects could otherwise deadlock by each waiting on the other's
        # lock. The snapshot form also remains valid after registry removal.
        if broadcast_disconnect and disconnect_snapshot is not None:
            try:
                await self.message_router.broadcast_displaced_peer_disconnect(
                    disconnect_snapshot,
                    connection_id,
                )
            except Exception as exc:
                logger.bind(sensitive=True).debug(
                    f"Failed to broadcast disconnect for {peer_key}: {exc}"
                )
        return peer

    def _abort_connection(self, connection_id: str) -> None:
        """Disconnect an unresponsive peer without waiting for it to read anything.

        This also wakes any send blocked on the peer, which may hold its owner lock.
        """
        self.rate_limiter.remove_peer(connection_id)
        connection = self.connections.get(connection_id)
        if connection is None:
            return
        self.connections.remove(connection_id)
        connection.abort()

    async def _handle_peer_messages(
        self, connection: TCPConnection, conn_id: str, peer_key: str
    ) -> None:
        peer_info = self.peer_registry.get_by_key(peer_key)
        if not peer_info:
            return

        logger.bind(sensitive=True).info(
            f"Peer {peer_info.nick} connected from {peer_info.location_string}"
        )

        # Fire-and-forget notification for peer connect
        total_peers = self.peer_registry.count()
        spawn_task(
            get_notifier().notify_peer_connected(
                peer_info.nick, peer_info.location_string, total_peers
            )
        )

        while connection.is_connected() and not self._shutdown:
            try:
                if not self.peer_registry.is_current_owner(peer_key, conn_id):
                    break
                data = await connection.receive()

                # Update last_seen on every received message for heartbeat liveness
                if not self.peer_registry.update_last_seen(peer_key, conn_id):
                    break

                # Rate limiting by connection ID to prevent nick spoofing attacks.
                # A malicious peer could claim another's nick in handshake and spam
                # to get the legitimate peer rate-limited. Using conn_id ensures
                # each physical connection is rate-limited independently.
                # It runs before parsing so a limited line costs no JSON work.
                action, delay = self.rate_limiter.check(conn_id)

                if action == RateLimitAction.DISCONNECT:
                    violations = self.rate_limiter.get_violation_count(conn_id)
                    logger.bind(sensitive=True).warning(
                        f"Rate limit exceeded for {peer_info.nick} ({conn_id}): "
                        f"{violations} violations, disconnecting"
                    )
                    # Fire-and-forget notification for rate limit ban
                    spawn_task(
                        get_notifier().notify_peer_banned(
                            peer_info.nick,
                            "Rate limit exceeded",
                            self.settings.rate_limit_disconnect_threshold,
                        )
                    )
                    break
                elif action == RateLimitAction.DELAY:
                    violations = self.rate_limiter.get_violation_count(conn_id)
                    if violations % 50 == 1:  # Log every 50th violation to avoid spam
                        logger.bind(sensitive=True).debug(
                            f"Rate limiting {peer_info.nick} ({conn_id}): "
                            f"{violations} violations, delay={delay:.2f}s"
                        )
                    # Drop message but stay connected - this is the "slowdown" approach
                    continue

                envelope = MessageEnvelope.from_bytes(
                    data,
                    max_line_length=self.settings.max_line_length,
                    max_json_nesting_depth=self.settings.max_json_nesting_depth,
                )

                if envelope.message_type in {
                    MessageType.NICK_AUTH_CHALLENGE,
                    MessageType.NICK_AUTH_PROOF,
                    MessageType.NICK_AUTH_RESULT,
                }:
                    logger.bind(sensitive=True).warning(
                        f"Out-of-order nick authentication message from {peer_info.nick}"
                    )
                    break

                await self.message_router.route_message(envelope, peer_key, conn_id)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Error processing peer message")
                logger.bind(sensitive=True).error(
                    f"Error processing message from {peer_info.nick}: {e}"
                )
                break

    async def _cleanup_peer(
        self, connection: TCPConnection, conn_id: str, peer_key: str | None
    ) -> None:
        # When called from a cancelled task (e.g. during server.stop()),
        # pending cancellation causes every await to raise CancelledError,
        # preventing connection.close() from completing and leaking
        # StreamWriter objects.  Suppress pending cancellation so cleanup
        # awaits can finish; the task will end naturally after this returns.
        task = asyncio.current_task()
        if task is not None:
            while task.cancelling() > 0:
                task.uncancel()

        try:
            if peer_key:
                peer_info = await self._remove_owned_peer_state(peer_key, conn_id)
                if peer_info:
                    logger.bind(sensitive=True).info(f"Peer {peer_info.nick} disconnected")
                    total_peers = self.peer_registry.count()
                    spawn_task(get_notifier().notify_peer_disconnected(peer_info.nick, total_peers))

            # Clean up rate limiter state (keyed by conn_id, not peer_key)
            self.rate_limiter.remove_peer(conn_id)
        finally:
            self.connections.remove(conn_id)
            await close_or_abort(connection)

    async def _send_to_peer(
        self,
        peer_key: str,
        data: bytes,
        expected_connection_id: str | None = None,
    ) -> None:
        async with self._owner_lock(peer_key):
            conn_id = self.peer_key_to_conn_id.get(peer_key)
            if not conn_id:
                raise ValueError(f"No connection for peer: {peer_key}")

            expected_connection_id = expected_connection_id or conn_id
            peer = self.peer_registry.get_by_key(peer_key)
            if (
                conn_id != expected_connection_id
                or peer is None
                or peer.status is not PeerStatus.HANDSHAKED
                or not self.peer_registry.is_current_owner(peer_key, expected_connection_id)
            ):
                raise ValueError(f"Stale connection for peer: {peer_key}")

            connection = self.connections.get(expected_connection_id)
            if not connection:
                raise ValueError(f"No connection for conn_id: {expected_connection_id}")

            await self._send_within_timeout(connection, data)

    @staticmethod
    async def _send_within_timeout(connection: Connection, data: bytes) -> None:
        await asyncio.wait_for(connection.send(data), timeout=_DIRECTORY_SEND_TIMEOUT_SEC)

    def _relay_to_peer(self, peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
        """Queue a message for a peer without waiting for it, or return False if it is gone."""
        peer = self.peer_registry.get_by_key(peer_key)
        connection = self.connections.get(connection_id)
        if (
            connection is None
            or peer is None
            or peer.status is not PeerStatus.HANDSHAKED
            or not self.peer_registry.is_current_owner(peer_key, connection_id)
        ):
            return False
        outbox = self._outboxes.get(connection_id)
        if outbox is None:
            outbox = self._outboxes[connection_id] = Outbox(
                send=partial(self._send_within_timeout, connection),
                on_failed=partial(self._disconnect_unresponsive_peer, peer_key, connection_id),
                budget=self._backlog_budget,
            )
        self._backlog_drops += outbox.enqueue(source, data, first=source == _DIRECTORY_SOURCE)
        return True

    def _disconnect_unresponsive_peer(
        self, peer_key: str, connection_id: str, error: Exception
    ) -> None:
        """Abort the connection, which makes the peer's own handler remove its state."""
        logger.bind(sensitive=True).info(f"Disconnecting {peer_key}: send failed: {error!r}")
        self._abort_connection(connection_id)

    def _close_outbox(self, connection_id: str) -> None:
        outbox = self._outboxes.pop(connection_id, None)
        if outbox is not None:
            outbox.close()

    async def _send_probe(self, peer_key: str, data: bytes, connection_id: str) -> None:
        """Queue a heartbeat probe, so one stalled peer cannot delay the whole sweep."""
        if not self._relay_to_peer(peer_key, data, connection_id, _DIRECTORY_SOURCE):
            raise ValueError(f"No connection for peer: {peer_key}")

    async def _evict_peer(
        self,
        peer_key: str,
        reason: str,
        expected_connection_id: str | None = None,
    ) -> None:
        """Evict a peer due to heartbeat timeout.

        Aborts the underlying TCP connection, unregisters from registry,
        broadcasts disconnect, and cleans up all mappings.
        """
        expected_connection_id = expected_connection_id or self.peer_registry.get_connection_id(
            peer_key
        )
        peer_info = self.peer_registry.get_by_key(peer_key)
        if (
            not peer_info
            or expected_connection_id is None
            or not self.peer_registry.is_current_owner(peer_key, expected_connection_id)
        ):
            return

        logger.bind(sensitive=True).info(f"Evicting peer {peer_info.nick} ({peer_key}): {reason}")
        self._abort_connection(expected_connection_id)
        removed_peer = await self._remove_owned_peer_state(peer_key, expected_connection_id)
        if removed_peer is None:
            return
        spawn_task(
            get_notifier().notify_peer_disconnected(
                removed_peer.nick,
                self.peer_registry.count(),
            )
        )

    def is_healthy(self) -> bool:
        return (
            self.server is not None
            and not self._shutdown
            and self.peer_registry.count() < self.settings.max_peers
        )

    def get_stats(self) -> dict:
        return {
            "network": self.network.value,
            "connected_peers": self.peer_registry.count(),
            "max_peers": self.settings.max_peers,
            "active_connections": len(self.connections),
            "rate_limit_violations": self.rate_limiter.get_stats()["total_violations"],
        }

    def get_detailed_stats(self) -> dict:
        uptime = (datetime.now(UTC) - self._start_time).total_seconds()
        registry_stats = self.peer_registry.get_stats()

        connected_peers = self.peer_registry.get_all_connected()
        passive_peers = self.peer_registry.get_passive_peers()
        active_peers = self.peer_registry.get_active_peers()

        offer_stats = self.message_router.get_offer_stats()

        return {
            "network": self.network.value,
            "uptime_seconds": uptime,
            "server_status": "running" if not self._shutdown else "stopping",
            "max_peers": self.settings.max_peers,
            "stats": registry_stats,
            "rate_limiter": self.rate_limiter.get_stats(),
            "offers": offer_stats,
            "connected_peers": {
                "total": len(connected_peers),
                "nicks": [p.nick for p in connected_peers],
            },
            "passive_peers": {
                "total": len(passive_peers),
                "nicks": [p.nick for p in passive_peers],
            },
            "active_peers": {
                "total": len(active_peers),
                "nicks": [p.nick for p in active_peers],
            },
            "active_connections": len(self.connections),
        }

    def log_status(self) -> None:
        stats = self.get_detailed_stats()
        logger.info("=== Directory Server Status ===")
        logger.info(f"Network: {stats['network']}")
        logger.info(f"Uptime: {stats['uptime_seconds']:.0f}s")
        logger.info(f"Status: {stats['server_status']}")
        logger.info(f"Connected peers: {stats['connected_peers']['total']}/{stats['max_peers']}")
        logger.bind(sensitive=True).info(
            f"  Nicks: {', '.join(stats['connected_peers']['nicks'][:10])}"
        )
        if len(stats["connected_peers"]["nicks"]) > 10:
            logger.info(f"  ... and {len(stats['connected_peers']['nicks']) - 10} more")
        logger.info(f"Passive peers (orderbook watchers): {stats['passive_peers']['total']}")
        logger.bind(sensitive=True).info(
            f"  Nicks: {', '.join(stats['passive_peers']['nicks'][:10])}"
        )
        if len(stats["passive_peers"]["nicks"]) > 10:
            logger.info(f"  ... and {len(stats['passive_peers']['nicks']) - 10} more")
        logger.info(f"Active peers (makers): {stats['active_peers']['total']}")
        logger.bind(sensitive=True).info(
            f"  Nicks: {', '.join(stats['active_peers']['nicks'][:10])}"
        )
        if len(stats["active_peers"]["nicks"]) > 10:
            logger.info(f"  ... and {len(stats['active_peers']['nicks']) - 10} more")
        logger.info(f"Active connections: {stats['active_connections']}")
        logger.info("===============================")
