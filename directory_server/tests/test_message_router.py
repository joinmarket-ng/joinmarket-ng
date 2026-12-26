"""
Tests for message router, focusing on relaying and offer tracking.
"""

import asyncio
import math
from unittest.mock import AsyncMock, Mock

import pytest
from jmcore.models import MessageEnvelope, NetworkType, PeerInfo, PeerStatus
from jmcore.protocol import MessageType
from jmcore.rate_limiter import TokenBucket
from loguru import logger

from directory_server.message_router import (
    _MAX_OFFERS_PER_OWNER,
    MessageRouter,
    RelayCallback,
    _FanoutRate,
)
from directory_server.peer_registry import PeerRegistry


@pytest.fixture
def registry():
    return PeerRegistry(max_peers=100)


@pytest.fixture
def sample_peers(registry):
    """Create and register sample peers."""
    peers = []
    # Use different base characters for each peer to get unique onion addresses
    base_chars = ["a", "b", "c", "d", "e"]
    for i, char in enumerate(base_chars):
        peer = PeerInfo(
            nick=f"peer{i}",
            onion_address=f"{char * 56}.onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        registry.register(peer)
        peers.append(peer)
    return peers


def _relay_router(registry: PeerRegistry, relay: RelayCallback) -> MessageRouter:
    return MessageRouter(peer_registry=registry, send_callback=AsyncMock(), relay_callback=relay)


class FakeClock:
    def __init__(self, monkeypatch) -> None:
        self.now = 1000.0
        monkeypatch.setattr("time.monotonic", lambda: self.now)


class TestPrivateMessageRouting:
    @pytest.mark.anyio
    async def test_private_message_content_log_is_sensitive(self, registry, sample_peers):
        records: list[tuple[str, bool]] = []
        levels: list[str] = []

        def capture(message) -> None:
            records.append(
                (
                    str(message.record["message"]),
                    bool(message.record["extra"].get("sensitive", False)),
                )
            )
            levels.append(message.record["level"].name)

        handler = logger.add(capture, level="TRACE")
        from_peer = sample_peers[0]
        to_peer = sample_peers[1]

        def send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            return True

        router = _relay_router(registry, send)
        payload = f"{from_peer.nick}!{to_peer.nick}!private-content-unique"
        try:
            await router._handle_private_message(
                MessageEnvelope(message_type=MessageType.PRIVMSG, payload=payload),
                from_peer.nick,
            )
        finally:
            logger.remove(handler)

        assert {
            sensitive for message, sensitive in records if "private-content-unique" in message
        } == {True}
        # Per-message relay logging stays at DEBUG; operators get an INFO summary.
        assert levels
        assert set(levels) <= {"DEBUG", "TRACE"}

    @pytest.mark.anyio
    async def test_private_message_outcomes_are_counted(self, registry, sample_peers):
        """Relay outcomes feed the periodic traffic summary and reset when taken."""
        from_peer, to_peer = sample_peers[0], sample_peers[1]

        def send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            return True

        router = _relay_router(registry, send)

        def privmsg(to_nick: str) -> MessageEnvelope:
            payload = f"{from_peer.nick}!{to_nick}!cmd pubkey sig"
            return MessageEnvelope(message_type=MessageType.PRIVMSG, payload=payload)

        await router._handle_private_message(privmsg(to_peer.nick), from_peer.nick)
        await router._handle_private_message(privmsg("nobody"), from_peer.nick)
        await router._handle_private_message(
            MessageEnvelope(message_type=MessageType.PRIVMSG, payload="garbage"),
            from_peer.nick,
        )

        counts = router.take_privmsg_counts()
        assert (counts.relayed, counts.unknown_target, counts.invalid) == (1, 1, 1)
        assert not router.take_privmsg_counts().any()

    @pytest.mark.anyio
    async def test_unknown_target_flood_logs_nothing_above_debug(self, registry, sample_peers):
        """Messages to absent nicks must not produce per-message WARNING records."""
        levels: list[str] = []
        handler = logger.add(lambda m: levels.append(m.record["level"].name), level="TRACE")
        from_peer = sample_peers[0]

        def send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            return True

        router = _relay_router(registry, send)
        try:
            for i in range(200):
                payload = f"{from_peer.nick}!absent{i}!cmd pubkey sig"
                await router._handle_private_message(
                    MessageEnvelope(message_type=MessageType.PRIVMSG, payload=payload),
                    from_peer.nick,
                )
        finally:
            logger.remove(handler)

        assert levels
        assert set(levels) <= {"DEBUG", "TRACE"}
        assert router.take_privmsg_counts().unknown_target == 200

    @pytest.mark.anyio
    async def test_private_message_does_not_route_to_pending_owner(self, registry):
        sent_messages: list[tuple[str, str]] = []
        sender = PeerInfo(
            nick="sender",
            onion_address="a" * 56 + ".onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        sender_key = registry.register(sender, "sender-connection").peer_key
        recipient = PeerInfo(
            nick="recipient",
            onion_address="b" * 56 + ".onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.CONNECTED,
        )
        registry.register(recipient, "pending-recipient", verified_pubkey=b"recipient-key")

        def record_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            sent_messages.append((peer_key, connection_id))
            return True

        router = _relay_router(registry, record_send)
        envelope = MessageEnvelope(
            message_type=MessageType.PRIVMSG,
            payload="sender!recipient!fill payload pubkey signature",
        )

        await router.route_message(envelope, sender_key, "sender-connection")

        assert sent_messages == []

    @pytest.mark.anyio
    async def test_private_message_routes_by_nick_when_locations_match(self, registry):
        shared_onion = "a" * 56 + ".onion"
        sender = PeerInfo(
            nick="sender",
            onion_address=shared_onion,
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        recipient = PeerInfo(
            nick="recipient",
            onion_address=shared_onion,
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        sender_key = registry.register(sender, "sender-connection").peer_key
        recipient_key = registry.register(recipient, "recipient-connection").peer_key
        sent_messages: list[tuple[str, int, str]] = []

        def record_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            envelope = MessageEnvelope.from_bytes(data)
            sent_messages.append((peer_key, envelope.message_type, connection_id))
            return True

        router = _relay_router(registry, record_send)
        envelope = MessageEnvelope(
            message_type=MessageType.PRIVMSG,
            payload="sender!recipient!fill payload pubkey signature",
        )

        await router.route_message(envelope, sender_key, "sender-connection")

        assert sent_messages == [
            (recipient_key, MessageType.PRIVMSG, "recipient-connection"),
            (recipient_key, MessageType.PEERLIST, "recipient-connection"),
        ]


class TestMessageRouterSenderBinding:
    """Messages cannot claim a nick other than the handshaked connection."""

    @pytest.mark.anyio
    async def test_drops_public_message_with_forged_sender(self, registry, sample_peers):
        sent_messages = []

        def record_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            sent_messages.append((peer_key, data))
            return True

        router = _relay_router(registry, record_send)
        sender = sample_peers[0]
        forged = sample_peers[1]
        envelope = MessageEnvelope(
            message_type=MessageType.PUBMSG,
            payload=f"{forged.nick}!PUBLIC!sw0reloffer 0 30000 72590 0 0.001",
        )

        await router._handle_public_message(envelope, sender.nick)

        assert sent_messages == []

    @pytest.mark.anyio
    async def test_stale_generation_cannot_route_or_publish_offers(self, registry):
        sent_messages: list[tuple[str, str]] = []

        def record_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            sent_messages.append((peer_key, connection_id))
            return True

        sender = PeerInfo(
            nick="sender",
            onion_address="a" * 56 + ".onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        sender_key = registry.register(sender, "old").peer_key
        recipient = PeerInfo(
            nick="recipient",
            onion_address="b" * 56 + ".onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        recipient_key = registry.register(recipient, "recipient-connection").peer_key
        router = _relay_router(registry, record_send)
        envelope = MessageEnvelope(
            message_type=MessageType.PUBMSG,
            payload="sender!PUBLIC!sw0absoffer 0 30000 72590 0 1000",
        )

        await router.route_message(envelope, sender_key, "old")
        assert router.get_offer_stats()["total_offers"] == 1

        registry.register(sender.model_copy(deep=True), "new", verified_pubkey=b"verified-pubkey")
        sent_messages.clear()
        await router.route_message(envelope, sender_key, "old")

        assert sent_messages == []
        assert router.get_offer_stats()["total_offers"] == 0

        await router.route_message(envelope, sender_key, "new")
        assert sent_messages == [(recipient_key, "recipient-connection")]
        assert router.get_offer_stats()["total_offers"] == 1

    @pytest.mark.anyio
    async def test_drops_private_message_with_forged_sender(self, registry, sample_peers):
        sent_messages = []

        def record_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            sent_messages.append((peer_key, data))
            return True

        router = _relay_router(registry, record_send)
        connection_owner = sample_peers[0]
        forged = sample_peers[1]
        recipient = sample_peers[2]
        envelope = MessageEnvelope(
            message_type=MessageType.PRIVMSG,
            payload=f"{forged.nick}!{recipient.nick}!fill payload pubkey signature",
        )

        await router._handle_private_message(envelope, connection_owner.nick)

        assert sent_messages == []


class TestOfferTracking:
    """Tests for offer tracking functionality."""

    @pytest.mark.anyio
    async def test_tracks_sw0absoffer(self, registry):
        """Should track sw0absoffer messages."""
        sent_messages = []

        def mock_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            sent_messages.append((peer_key, data))
            return True

        router = _relay_router(registry, mock_send)

        # Create maker peer
        maker = PeerInfo(
            nick="maker1",
            onion_address="a" * 56 + ".onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        registry.register(maker)

        # Send offer message
        payload = f"{maker.nick}!PUBLIC!sw0absoffer 0 30000 72590 0 1000"
        envelope = MessageEnvelope(message_type=MessageType.PUBMSG, payload=payload)

        await router._handle_public_message(envelope, maker.nick)

        # Check offer was tracked
        stats = router.get_offer_stats()
        assert stats["total_offers"] == 1
        assert stats["peers_with_offers"] == 1

    @pytest.mark.anyio
    async def test_tracks_multiple_offers_per_peer(self, registry):
        """Should track multiple offers from same peer."""
        sent_messages = []

        def mock_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            sent_messages.append((peer_key, data))
            return True

        router = _relay_router(registry, mock_send)

        # Create maker peer
        maker = PeerInfo(
            nick="maker1",
            onion_address="a" * 56 + ".onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        registry.register(maker)

        # Send multiple offer messages
        for i in range(3):
            payload = f"{maker.nick}!PUBLIC!sw0absoffer {i} 30000 72590 0 1000"
            envelope = MessageEnvelope(message_type=MessageType.PUBMSG, payload=payload)
            await router._handle_public_message(envelope, maker.nick)

        # Check offers were tracked
        stats = router.get_offer_stats()
        assert stats["total_offers"] == 3
        assert stats["peers_with_offers"] == 1

    @pytest.mark.anyio
    @pytest.mark.parametrize("cancel_command", ["cancel", "!cancel"])
    async def test_public_cancel_removes_only_authenticated_owner_offer(
        self, registry, cancel_command
    ):
        sent_messages: list[tuple[str, bytes]] = []

        def mock_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            sent_messages.append((peer_key, data))
            return True

        router = _relay_router(registry, mock_send)
        makers = []
        for index, onion_char in enumerate(("a", "b")):
            maker = PeerInfo(
                nick=f"maker{index}",
                onion_address=f"{onion_char * 56}.onion",
                port=5222,
                network=NetworkType.MAINNET,
                status=PeerStatus.HANDSHAKED,
            )
            registry.register(maker)
            makers.append(maker)

        for maker in makers:
            for oid in (0, 1):
                await router._handle_public_message(
                    MessageEnvelope(
                        message_type=MessageType.PUBMSG,
                        payload=f"{maker.nick}!PUBLIC!sw0absoffer {oid} 30000 72590 0 1000",
                    ),
                    maker.nick,
                )

        sent_messages.clear()
        cancellation = MessageEnvelope(
            message_type=MessageType.PUBMSG,
            payload=f"{makers[0].nick}!PUBLIC!{cancel_command} 0",
        )
        await router._handle_public_message(cancellation, makers[0].nick)

        assert router._peer_offers[
            (makers[0].nick, registry.get_connection_id(makers[0].nick))
        ] == {"1"}
        assert router._peer_offers[
            (makers[1].nick, registry.get_connection_id(makers[1].nick))
        ] == {
            "0",
            "1",
        }
        assert router.get_offer_stats()["total_offers"] == 3
        assert [peer_key for peer_key, _data in sent_messages] == [makers[1].nick]
        relayed = MessageEnvelope.from_bytes(sent_messages[0][1])
        assert relayed.message_type == cancellation.message_type
        assert relayed.payload == cancellation.payload

    @pytest.mark.anyio
    @pytest.mark.parametrize("payload", ["cancel", "cancel -1", "cancel 0 extra"])
    async def test_malformed_or_negative_public_cancel_keeps_offers(self, registry, payload):
        def mock_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            return True

        router = _relay_router(registry, mock_send)
        maker = PeerInfo(
            nick="maker1",
            onion_address="a" * 56 + ".onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        registry.register(maker)
        await router._handle_public_message(
            MessageEnvelope(
                message_type=MessageType.PUBMSG,
                payload=f"{maker.nick}!PUBLIC!sw0absoffer 0 30000 72590 0 1000",
            ),
            maker.nick,
        )

        await router._handle_public_message(
            MessageEnvelope(
                message_type=MessageType.PUBMSG,
                payload=f"{maker.nick}!PUBLIC!{payload}",
            ),
            maker.nick,
        )

        assert router.get_offer_stats()["total_offers"] == 1

    @pytest.mark.anyio
    async def test_peers_with_many_offers(self, registry):
        """Should identify peers with more than 2 offers."""
        sent_messages = []

        def mock_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            sent_messages.append((peer_key, data))
            return True

        router = _relay_router(registry, mock_send)

        # Create maker peers
        for idx in range(2):
            maker = PeerInfo(
                nick=f"maker{idx}",
                onion_address=chr(ord("a") + idx) * 56 + ".onion",
                port=5222,
                network=NetworkType.MAINNET,
                status=PeerStatus.HANDSHAKED,
            )
            registry.register(maker)

            # First maker has 5 offers, second has 2
            num_offers = 5 if idx == 0 else 2
            for i in range(num_offers):
                payload = f"{maker.nick}!PUBLIC!sw0reloffer {i} 30000 72590 0 0.001"
                envelope = MessageEnvelope(message_type=MessageType.PUBMSG, payload=payload)
                await router._handle_public_message(envelope, maker.nick)

        # Check stats
        stats = router.get_offer_stats()
        assert stats["total_offers"] == 7
        assert stats["peers_with_offers"] == 2
        assert len(stats["peers_many_offers"]) == 1  # Only maker0 has >2 offers
        assert stats["peers_many_offers"][0] == ("maker0", 5)

    @pytest.mark.anyio
    async def test_remove_peer_offers(self, registry):
        """Should remove offers when peer disconnects."""
        sent_messages = []

        def mock_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            sent_messages.append((peer_key, data))
            return True

        router = _relay_router(registry, mock_send)

        # Create maker peer
        maker = PeerInfo(
            nick="maker1",
            onion_address="a" * 56 + ".onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        registry.register(maker)

        # Send offer message
        payload = f"{maker.nick}!PUBLIC!sw0absoffer 0 30000 72590 0 1000"
        envelope = MessageEnvelope(message_type=MessageType.PUBMSG, payload=payload)
        await router._handle_public_message(envelope, maker.nick)

        # Verify offer is tracked
        stats = router.get_offer_stats()
        assert stats["total_offers"] == 1

        # Remove peer offers
        router.remove_peer_offers(maker.nick)

        # Verify offers were removed
        stats = router.get_offer_stats()
        assert stats["total_offers"] == 0
        assert stats["peers_with_offers"] == 0


class TestPublicRoutingLimits:
    @pytest.mark.anyio
    async def test_public_ingress_and_fanout_budgets_drop_before_send(self, registry, sample_peers):
        sent_messages: list[tuple[str, bytes]] = []

        def record_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            sent_messages.append((peer_key, data))
            return True

        sender = sample_peers[0]
        sender_connection_id = registry.get_connection_id(sender.nick)
        assert sender_connection_id is not None
        router = _relay_router(registry, record_send)
        envelope = MessageEnvelope(
            message_type=MessageType.PUBMSG,
            payload=f"{sender.nick}!PUBLIC!bounded broadcast",
        )
        serialized_size = len(envelope.to_bytes())
        recipient_count = len(sample_peers) - 1
        owner = (sender.nick, sender_connection_id)

        router._public_ingress_buckets[owner] = TokenBucket(
            capacity=serialized_size - 1,
            refill_rate=0.0,
        )
        await router.route_message(envelope, *owner)
        assert sent_messages == []

        router._public_ingress_buckets[owner] = TokenBucket(
            capacity=serialized_size,
            refill_rate=0.0,
        )
        router._public_outgoing_bucket = TokenBucket(
            capacity=serialized_size * recipient_count - 1,
            refill_rate=0.0,
        )
        await router.route_message(envelope, *owner)
        assert sent_messages == []

        router._public_ingress_buckets[owner] = TokenBucket(
            capacity=serialized_size,
            refill_rate=0.0,
        )
        router._public_outgoing_bucket = TokenBucket(
            capacity=serialized_size * recipient_count,
            refill_rate=0.0,
        )
        await router.route_message(envelope, *owner)

        assert [peer_key for peer_key, _data in sent_messages] == [
            peer.nick for peer in sample_peers[1:]
        ]

    def _fanout_setup(
        self,
        registry: PeerRegistry,
        monkeypatch: pytest.MonkeyPatch,
        sent_messages: list[tuple[str, bytes]],
        tokens_in_message_units: int,
        reserve_in_message_units: int,
    ) -> tuple[MessageRouter, int]:
        monkeypatch.setattr("directory_server.message_router.time.monotonic", lambda: 1000.0)

        def record_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            sent_messages.append((peer_key, data))
            return True

        router = _relay_router(registry, record_send)
        cost = len(self._pubmsg("peer0").to_bytes()) * 4
        monkeypatch.setattr(
            "directory_server.message_router._PUBLIC_OUTGOING_RESERVE_BYTES",
            reserve_in_message_units * cost,
        )
        router._public_outgoing_bucket = TokenBucket(
            capacity=max(tokens_in_message_units, reserve_in_message_units) * cost,
            refill_rate=0.0,
        )
        router._public_outgoing_bucket.tokens = float(tokens_in_message_units * cost)
        return router, cost

    @staticmethod
    def _pubmsg(nick: str) -> MessageEnvelope:
        return MessageEnvelope(
            message_type=MessageType.PUBMSG, payload=f"{nick}!PUBLIC!bounded broadcast"
        )

    async def _broadcast_from(
        self, router: MessageRouter, registry: PeerRegistry, nick: str
    ) -> None:
        connection_id = registry.get_connection_id(nick)
        assert connection_id is not None
        await router.route_message(self._pubmsg(nick), nick, connection_id)

    def _mark_heavy(self, router: MessageRouter, registry: PeerRegistry, nicks: list[str]) -> None:
        for nick in nicks:
            connection_id = registry.get_connection_id(nick)
            assert connection_id is not None
            router._public_fanout_rates[(nick, connection_id)] = _FanoutRate(
                rate=1.0, updated_at=1000.0
            )

    @pytest.mark.anyio
    async def test_light_owner_forwards_below_reserve_while_heavy_owners_drop(
        self, registry, sample_peers, monkeypatch
    ):
        sent_messages: list[tuple[str, bytes]] = []
        router, cost = self._fanout_setup(
            registry,
            monkeypatch,
            sent_messages,
            tokens_in_message_units=3,
            reserve_in_message_units=5,
        )
        self._mark_heavy(router, registry, ["peer0", "peer1", "peer2"])

        await self._broadcast_from(router, registry, "peer0")
        assert sent_messages == []

        await self._broadcast_from(router, registry, "peer3")
        assert sorted(peer_key for peer_key, _data in sent_messages) == [
            "peer0",
            "peer1",
            "peer2",
            "peer4",
        ]
        assert router._public_outgoing_bucket.tokens == 2 * cost

    @pytest.mark.anyio
    async def test_heavy_owner_cannot_draw_bucket_below_reserve(
        self, registry, sample_peers, monkeypatch
    ):
        sent_messages: list[tuple[str, bytes]] = []
        router, cost = self._fanout_setup(
            registry,
            monkeypatch,
            sent_messages,
            tokens_in_message_units=6,
            reserve_in_message_units=5,
        )
        self._mark_heavy(router, registry, ["peer0", "peer1"])

        await self._broadcast_from(router, registry, "peer0")
        assert len(sent_messages) == 4
        assert router._public_outgoing_bucket.tokens == 5 * cost

        await self._broadcast_from(router, registry, "peer1")
        assert len(sent_messages) == 4
        assert router._public_outgoing_bucket.tokens == 5 * cost

    @pytest.mark.anyio
    async def test_single_sender_can_drain_bucket_fully(self, registry, sample_peers, monkeypatch):
        sent_messages: list[tuple[str, bytes]] = []
        router, cost = self._fanout_setup(
            registry,
            monkeypatch,
            sent_messages,
            tokens_in_message_units=2,
            reserve_in_message_units=5,
        )

        for _ in range(3):
            await self._broadcast_from(router, registry, "peer0")

        assert len(sent_messages) == 2 * 4
        assert router._public_outgoing_bucket.tokens == 0

    @pytest.mark.anyio
    async def test_fanout_tracker_is_removed_with_peer(self, registry, sample_peers, monkeypatch):
        sent_messages: list[tuple[str, bytes]] = []
        router, _cost = self._fanout_setup(
            registry,
            monkeypatch,
            sent_messages,
            tokens_in_message_units=10,
            reserve_in_message_units=5,
        )
        await self._broadcast_from(router, registry, "peer0")
        await self._broadcast_from(router, registry, "peer1")
        await self._broadcast_from(router, registry, "peer2")
        assert {owner[0] for owner in router._public_fanout_rates} == {"peer0", "peer1", "peer2"}

        connection_id = registry.get_connection_id("peer0")
        assert connection_id is not None
        router.remove_peer_offers("peer0", connection_id)
        router.remove_peer_offers("peer1")

        assert {owner[0] for owner in router._public_fanout_rates} == {"peer2"}

    @staticmethod
    def _announce(router: MessageRouter, sender: str, size: int, recipients: int) -> bool:
        return router._consume_public_outgoing((sender, "c"), size, recipients)

    def test_reconnecting_senders_cannot_starve_others(self, registry, monkeypatch):
        clock = FakeClock(monkeypatch)
        router = _relay_router(registry, Mock())
        for i in range(100):
            assert self._announce(router, f"maker{i}", 300, 100)
        clock.now += 61

        accepted = 0
        for second in range(120):
            clock.now += 1
            for i in range(6):
                sender = f"churn{i}-{second}"
                for _ in range(280):
                    self._announce(router, sender, 1000, 100)
                router.remove_peer_offers(sender, "c")
            accepted += self._announce(router, f"maker{second % 100}", 300, 100)
            accepted += self._announce(router, f"newmaker{second}", 300, 100)
        # The first seconds pass before the reconnects stand out.
        assert accepted >= 230

    def test_all_makers_can_reannounce_after_directory_restart(self, registry, monkeypatch):
        FakeClock(monkeypatch)
        router = _relay_router(registry, Mock())
        assert all(self._announce(router, f"maker{i}", 300, 300) for i in range(300) for _ in "ab")

    def test_fanout_rate_decays_with_time(self):
        rate = _FanoutRate(rate=600.0, updated_at=0.0)

        assert rate.decayed(0.0) == 600.0
        assert rate.decayed(60.0) == pytest.approx(600.0 / math.e)
        rate.add(60.0, 6000)
        assert rate.rate == pytest.approx(600.0 / math.e + 100.0)

    @pytest.mark.anyio
    async def test_private_messages_bypass_public_byte_budgets(self, registry, sample_peers):
        sent_messages: list[MessageType] = []

        def record_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            sent_messages.append(MessageEnvelope.from_bytes(data).message_type)
            return True

        sender = sample_peers[0]
        recipient = sample_peers[1]
        sender_connection_id = registry.get_connection_id(sender.nick)
        assert sender_connection_id is not None
        router = _relay_router(registry, record_send)
        router._public_ingress_buckets[(sender.nick, sender_connection_id)] = TokenBucket(
            capacity=0,
            refill_rate=0.0,
        )
        router._public_outgoing_bucket = TokenBucket(capacity=0, refill_rate=0.0)

        await router.route_message(
            MessageEnvelope(
                message_type=MessageType.PRIVMSG,
                payload=f"{sender.nick}!{recipient.nick}!fill payload pubkey signature",
            ),
            sender.nick,
            sender_connection_id,
        )

        assert sent_messages == [MessageType.PRIVMSG, MessageType.PEERLIST]

    @pytest.mark.anyio
    async def test_offer_limits_preserve_updates_cancels_and_current_generation(self, registry):
        sent_messages: list[tuple[str, bytes]] = []

        def record_send(peer_key: str, data: bytes, connection_id: str, source: str) -> bool:
            sent_messages.append((peer_key, data))
            return True

        maker = PeerInfo(
            nick="maker",
            onion_address="a" * 56 + ".onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        observer = PeerInfo(
            nick="observer",
            onion_address="b" * 56 + ".onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        maker_key = registry.register(maker, "old").peer_key
        registry.register(observer, "observer-connection")
        router = _relay_router(registry, record_send)

        async def publish(order_id: str) -> None:
            await router.route_message(
                MessageEnvelope(
                    message_type=MessageType.PUBMSG,
                    payload=f"{maker.nick}!PUBLIC!sw0absoffer {order_id} 30000 72590 0 1000",
                ),
                maker_key,
                "old",
            )

        await publish("x" * 65)
        assert sent_messages == []
        assert router.get_offer_stats()["total_offers"] == 0

        for order_id in range(_MAX_OFFERS_PER_OWNER):
            await publish(str(order_id))
        assert router.get_offer_stats()["total_offers"] == _MAX_OFFERS_PER_OWNER

        sent_messages.clear()
        await publish(str(_MAX_OFFERS_PER_OWNER))
        assert sent_messages == []
        assert router.get_offer_stats()["total_offers"] == _MAX_OFFERS_PER_OWNER

        await publish("0")
        assert [peer_key for peer_key, _data in sent_messages] == [observer.nick]

        sent_messages.clear()
        await router.route_message(
            MessageEnvelope(
                message_type=MessageType.PUBMSG,
                payload=f"{maker.nick}!PUBLIC!cancel 0",
            ),
            maker_key,
            "old",
        )
        assert router.get_offer_stats()["total_offers"] == _MAX_OFFERS_PER_OWNER - 1

        sent_messages.clear()
        await publish(str(_MAX_OFFERS_PER_OWNER))
        assert [peer_key for peer_key, _data in sent_messages] == [observer.nick]
        assert router.get_offer_stats()["total_offers"] == _MAX_OFFERS_PER_OWNER

        replacement = maker.model_copy(deep=True)
        registry.register(replacement, "new", verified_pubkey=b"maker-key")
        router._peer_offers[(maker_key, "new")] = {"replacement-offer"}
        router._public_ingress_buckets[(maker_key, "new")] = TokenBucket(
            capacity=1,
            refill_rate=0.0,
        )

        router.remove_peer_offers(maker_key, "old")

        assert (maker_key, "old") not in router._peer_offers
        assert (maker_key, "old") not in router._public_ingress_buckets
        assert (maker_key, "old") not in router._public_drop_counts
        assert router._peer_offers[(maker_key, "new")] == {"replacement-offer"}
        assert (maker_key, "new") in router._public_ingress_buckets


class TestChunkedPeerlist:
    """Tests for chunked peerlist sending."""

    @pytest.mark.anyio
    async def test_send_peerlist_chunks_large_list(self, registry: PeerRegistry) -> None:
        """Should send peerlist in chunks for large peer lists."""
        sent_messages: list[tuple[str, bytes]] = []

        async def mock_send(peer_key: str, data: bytes, connection_id: str | None) -> None:
            sent_messages.append((peer_key, data))

        router = MessageRouter(
            peer_registry=registry,
            send_callback=mock_send,
            relay_callback=Mock(),
        )

        # Create 50 peers (more than default chunk_size=20)
        # Use valid onion address format: 56 chars of [a-z2-7]
        # Valid chars in base32: a-z and 2-7 (no 0, 1, 8, 9)
        valid_chars = "abcdefghijklmnopqrstuvwxyz234567"
        for i in range(50):
            # Generate valid onion address using only valid base32 chars
            # Use different starting chars to make unique addresses
            char1 = valid_chars[i % 32]
            char2 = valid_chars[(i // 32) % 32]
            onion = f"{char1}{char2}{'a' * 54}.onion"
            peer = PeerInfo(
                nick=f"peer{i:02d}",
                onion_address=onion,
                port=5222,
                network=NetworkType.MAINNET,
                status=PeerStatus.HANDSHAKED,
            )
            registry.register(peer)

        # Create requesting peer
        requester = PeerInfo(
            nick="requester",
            onion_address="r" * 56 + ".onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        registry.register(requester)

        # Send peerlist
        await router.send_peerlist(requester.nick, NetworkType.MAINNET, chunk_size=20)

        # Should have sent 3 chunks (50 peers / 20 = 2.5, rounded up)
        # Note: requester is also in the registry so it's 51 total, but requester
        # isn't excluded from peerlist by default
        assert len(sent_messages) >= 3

        # Parse messages to verify content
        total_peers = 0
        for peer_key, data in sent_messages:
            assert peer_key == requester.nick
            envelope = MessageEnvelope.from_bytes(data)
            assert envelope.message_type == MessageType.PEERLIST
            # Count comma-separated entries (each peer is an entry)
            if envelope.payload:
                entries = envelope.payload.split(",")
                total_peers += len(entries)

        # Should have all peers (including requester since it's in the registry)
        assert total_peers >= 50

    @pytest.mark.anyio
    async def test_send_peerlist_single_chunk_for_small_list(self, registry: PeerRegistry) -> None:
        """Should send single chunk for small peer lists."""
        sent_messages: list[tuple[str, bytes]] = []

        async def mock_send(peer_key: str, data: bytes, connection_id: str | None) -> None:
            sent_messages.append((peer_key, data))

        router = MessageRouter(
            peer_registry=registry,
            send_callback=mock_send,
            relay_callback=Mock(),
        )

        # Create 5 peers (less than chunk_size)
        for i in range(5):
            peer = PeerInfo(
                nick=f"peer{i}",
                onion_address=f"{chr(ord('a') + i) * 56}.onion",
                port=5222,
                network=NetworkType.MAINNET,
                status=PeerStatus.HANDSHAKED,
            )
            registry.register(peer)

        # Create requesting peer
        requester = PeerInfo(
            nick="requester",
            onion_address="r" * 56 + ".onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.HANDSHAKED,
        )
        registry.register(requester)

        # Send peerlist
        await router.send_peerlist(requester.nick, NetworkType.MAINNET, chunk_size=20)

        # Should have sent exactly 1 chunk (6 peers including requester < 20)
        assert len(sent_messages) == 1

    @pytest.mark.anyio
    async def test_send_peerlist_empty_registry(self, registry: PeerRegistry) -> None:
        """Should send empty peerlist response when registry is empty."""
        sent_messages: list[tuple[str, bytes]] = []

        async def mock_send(peer_key: str, data: bytes, connection_id: str | None) -> None:
            sent_messages.append((peer_key, data))

        router = MessageRouter(
            peer_registry=registry,
            send_callback=mock_send,
            relay_callback=Mock(),
        )

        # Send peerlist to a non-existent peer (simulating empty registry scenario)
        # We need a valid location string format
        await router.send_peerlist(
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.onion:5222",
            NetworkType.MAINNET,
            chunk_size=20,
        )

        # Should still send one response (empty)
        assert len(sent_messages) == 1
        envelope = MessageEnvelope.from_bytes(sent_messages[0][1])
        assert envelope.message_type == MessageType.PEERLIST
        assert envelope.payload == ""


def _peerlist_nicks(sent: list[bytes]) -> set[str]:
    nicks: set[str] = set()
    for data in sent:
        payload = MessageEnvelope.from_bytes(data).payload
        nicks.update(entry.split(";")[0] for entry in payload.split(",") if entry)
    return nicks


def _register_peer(registry: PeerRegistry, index: int) -> PeerInfo:
    peer = PeerInfo(
        nick=f"snap{index:02d}",
        onion_address=f"{'abcdefghijklmnopqrstuvwxyz234567'[index % 32] * 56}.onion",
        port=5222,
        network=NetworkType.MAINNET,
        status=PeerStatus.HANDSHAKED,
    )
    registry.register(peer)
    return peer


class TestPeerlistSnapshot:
    """Concurrent GETPEERLIST requests share one built list."""

    @pytest.mark.anyio
    async def test_concurrent_requests_build_the_list_once(
        self, registry: PeerRegistry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for index in range(30):
            _register_peer(registry, index)
        builds = 0
        original = registry.get_peerlist_for_network

        def counting(network: NetworkType) -> list[tuple[str, str]]:
            nonlocal builds
            builds += 1
            return original(network)

        monkeypatch.setattr(registry, "get_peerlist_for_network", counting)
        sent: dict[int, list[bytes]] = {}

        async def mock_send(peer_key: str, data: bytes, connection_id: str | None) -> None:
            sent.setdefault(int(peer_key), []).append(data)
            await asyncio.sleep(0)

        router = MessageRouter(
            peer_registry=registry, send_callback=mock_send, relay_callback=Mock()
        )

        await asyncio.gather(
            *(router.send_peerlist(str(i), NetworkType.MAINNET) for i in range(50))
        )

        assert builds == 1
        expected = {f"snap{index:02d}" for index in range(30)}
        assert all(_peerlist_nicks(messages) == expected for messages in sent.values())
        assert len(sent) == 50

    @pytest.mark.anyio
    async def test_registry_changes_are_served_after_the_reuse_window(
        self, registry: PeerRegistry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = [1000.0]
        monkeypatch.setattr("directory_server.message_router.time.monotonic", lambda: clock[0])
        sent: list[bytes] = []

        async def mock_send(peer_key: str, data: bytes, connection_id: str | None) -> None:
            sent.append(data)

        router = MessageRouter(
            peer_registry=registry, send_callback=mock_send, relay_callback=Mock()
        )
        first = _register_peer(registry, 0)
        await router.send_peerlist("requester", NetworkType.MAINNET)

        # An unchanged registry keeps serving the same list indefinitely.
        clock[0] += 3600
        sent.clear()
        await router.send_peerlist("requester", NetworkType.MAINNET)
        assert _peerlist_nicks(sent) == {first.nick}

        joined = _register_peer(registry, 1)
        clock[0] += 3
        sent.clear()
        await router.send_peerlist("requester", NetworkType.MAINNET)
        assert _peerlist_nicks(sent) == {first.nick, joined.nick}

        registry.unregister(first.nick)
        clock[0] += 3
        sent.clear()
        await router.send_peerlist("requester", NetworkType.MAINNET)
        assert _peerlist_nicks(sent) == {joined.nick}

    @pytest.mark.anyio
    async def test_slow_reader_is_abandoned_at_the_send_deadline(
        self, registry: PeerRegistry, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("directory_server.message_router._PEERLIST_SEND_DEADLINE_SEC", 0.2)
        for index in range(30):
            _register_peer(registry, index)
        sends = 0

        async def stalled_send(peer_key: str, data: bytes, connection_id: str | None) -> None:
            nonlocal sends
            sends += 1
            if sends > 1:
                await asyncio.sleep(3600)

        router = MessageRouter(
            peer_registry=registry, send_callback=stalled_send, relay_callback=Mock()
        )

        await asyncio.wait_for(
            router.send_peerlist("slow", NetworkType.MAINNET, chunk_size=10), timeout=5
        )

        assert sends == 2


class TestPingPongRouting:
    """Tests for PING/PONG message routing."""

    @pytest.mark.anyio
    async def test_ping_sends_pong_response(self, registry, sample_peers):
        """When a PING is received, the router should respond with a PONG."""
        sent_messages: list[tuple[str, bytes]] = []

        async def mock_send(peer_key: str, data: bytes, connection_id: str | None) -> None:
            sent_messages.append((peer_key, data))

        router = MessageRouter(
            peer_registry=registry,
            send_callback=mock_send,
            relay_callback=Mock(),
        )

        from_key = sample_peers[0].nick
        envelope = MessageEnvelope(message_type=MessageType.PING, payload="")

        await router.route_message(envelope, from_key)

        assert len(sent_messages) == 1
        peer_key, data = sent_messages[0]
        assert peer_key == from_key
        response = MessageEnvelope.from_bytes(data)
        assert response.message_type == MessageType.PONG
        assert response.payload == ""

    @pytest.mark.anyio
    async def test_pong_calls_on_pong_callback(self, registry, sample_peers):
        """When a PONG is received, the on_pong callback should be invoked."""
        pong_keys: list[tuple[str, str]] = []

        async def mock_send(peer_key: str, data: bytes, connection_id: str | None) -> None:
            pass

        def on_pong(peer_key: str, connection_id: str) -> None:
            pong_keys.append((peer_key, connection_id))

        router = MessageRouter(
            peer_registry=registry,
            send_callback=mock_send,
            relay_callback=Mock(),
            on_pong=on_pong,
        )

        from_key = sample_peers[0].nick
        envelope = MessageEnvelope(message_type=MessageType.PONG, payload="")

        await router.route_message(envelope, from_key)

        connection_id = registry.get_connection_id(from_key)
        assert connection_id is not None
        assert pong_keys == [(from_key, connection_id)]

    @pytest.mark.anyio
    async def test_pong_without_callback_does_not_raise(self, registry, sample_peers):
        """When a PONG is received with no on_pong callback, nothing should happen."""

        async def mock_send(peer_key: str, data: bytes, connection_id: str | None) -> None:
            pass

        router = MessageRouter(
            peer_registry=registry,
            send_callback=mock_send,
            relay_callback=Mock(),
            on_pong=None,
        )

        from_key = sample_peers[0].nick
        envelope = MessageEnvelope(message_type=MessageType.PONG, payload="")

        # Should not raise
        await router.route_message(envelope, from_key)

    @pytest.mark.anyio
    async def test_ping_send_failure_does_not_raise(self, registry, sample_peers):
        """If sending the PONG response fails, it should be handled gracefully."""

        async def failing_send(peer_key: str, data: bytes, connection_id: str | None) -> None:
            raise ConnectionError("Connection closed")

        router = MessageRouter(
            peer_registry=registry,
            send_callback=failing_send,
            relay_callback=Mock(),
        )

        from_key = sample_peers[0].nick
        envelope = MessageEnvelope(message_type=MessageType.PING, payload="")

        # Should not raise
        await router.route_message(envelope, from_key)

    @pytest.mark.anyio
    async def test_connected_peer_cannot_route_before_handshake(self, registry):
        sent_messages: list[str] = []

        async def record_send(peer_key: str, data: bytes, connection_id: str | None) -> None:
            sent_messages.append(peer_key)

        peer = PeerInfo(
            nick="connecting",
            onion_address="a" * 56 + ".onion",
            port=5222,
            network=NetworkType.MAINNET,
            status=PeerStatus.CONNECTED,
        )
        key = registry.register(peer, "connection").peer_key
        router = MessageRouter(
            peer_registry=registry, send_callback=record_send, relay_callback=Mock()
        )

        await router.route_message(
            MessageEnvelope(message_type=MessageType.PING, payload=""), key, "connection"
        )

        assert sent_messages == []
