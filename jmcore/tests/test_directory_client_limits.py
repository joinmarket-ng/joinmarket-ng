"""Resource limit regressions for untrusted directory client state."""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from jmcore.directory_client import DirectoryClient, DirectoryClientError
from jmcore.models import Offer, OfferType
from jmcore.protocol import FEATURE_NEUTRINO_COMPAT, MessageType

VALID_MAKER_NICKS = ("J57wPBk1VfjSP5Te", "J57wPBk1VfjSP5Tf")


def _offer(nick: str, oid: int, txfee: int = 500) -> Offer:
    return Offer(
        counterparty=nick,
        oid=oid,
        ordertype=OfferType.SW0_RELATIVE,
        minsize=750_000,
        maxsize=790_107_726_787,
        txfee=txfee,
        cjfee="0.001",
    )


def _message() -> dict[str, Any]:
    return {"type": MessageType.PUBMSG.value, "line": "maker!PUBLIC!not-an-offer"}


def _peerlist_then(noise: int) -> AsyncMock:
    """A connection that sends noise, one PEERLIST chunk, more noise, then goes quiet."""
    frames = [json.dumps(_message()).encode("utf-8")] * noise
    frames.append(
        json.dumps(
            {"type": MessageType.PEERLIST.value, "line": f"{VALID_MAKER_NICKS[0]};loc1.onion:5222"}
        ).encode("utf-8")
    )
    frames.extend([json.dumps(_message()).encode("utf-8")] * noise)

    async def receive() -> bytes:
        if frames:
            return frames.pop(0)
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    connection = AsyncMock()
    connection.receive.side_effect = receive
    return connection


@pytest.mark.asyncio
async def test_peerlist_message_buffer_limit_drops_relayed_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relayed noise beyond the buffer cap is dropped without leaving the directory."""
    monkeypatch.setattr("jmcore.directory_client.MAX_BUFFERED_MESSAGES", 1)
    connection = _peerlist_then(noise=5)
    client = DirectoryClient("host", 1234, "mainnet")
    client.connection = connection
    client._peerlist_chunk_timeout = 0.1

    peers = await client.get_peerlist_with_features()

    assert [nick for nick, _, _ in peers] == [VALID_MAKER_NICKS[0]]
    assert client._message_buffer.qsize() == 1
    connection.close.assert_not_awaited()
    assert client.connection is connection


@pytest.mark.asyncio
async def test_peerlist_message_buffer_byte_limit_drops_relayed_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Buffered JSON accounting includes the serialized UTF-8 message size."""
    message = _message()
    monkeypatch.setattr(
        "jmcore.directory_client.MAX_BUFFERED_MESSAGE_BYTES",
        len(json.dumps(message).encode("utf-8")) - 1,
    )
    connection = _peerlist_then(noise=3)
    client = DirectoryClient("host", 1234, "mainnet")
    client.connection = connection
    client._peerlist_chunk_timeout = 0.1

    peers = await client.get_peerlist_with_features()

    assert [nick for nick, _, _ in peers] == [VALID_MAKER_NICKS[0]]
    assert client._message_buffer.qsize() == 0
    connection.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_peerlist_fetch_ends_despite_continuous_relayed_traffic() -> None:
    """Traffic other than PEERLIST cannot keep the inter-chunk wait open forever."""
    chunk = json.dumps(
        {"type": MessageType.PEERLIST.value, "line": f"{VALID_MAKER_NICKS[0]};loc1.onion:5222"}
    ).encode("utf-8")
    sent_chunk = False

    async def receive() -> bytes:
        nonlocal sent_chunk
        if not sent_chunk:
            sent_chunk = True
            return chunk
        await asyncio.sleep(0.01)
        return json.dumps(_message()).encode("utf-8")

    connection = AsyncMock()
    connection.receive.side_effect = receive
    client = DirectoryClient("host", 1234, "mainnet")
    client.connection = connection
    client._peerlist_chunk_timeout = 0.2

    peers = await asyncio.wait_for(client.get_peerlist_with_features(), timeout=5.0)

    assert [nick for nick, _, _ in peers] == [VALID_MAKER_NICKS[0]]
    connection.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_listen_message_byte_limit_closes_without_returning_partial_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """listen_for_messages fails closed instead of returning a truncated message list."""
    message = _message()
    monkeypatch.setattr(
        "jmcore.directory_client.MAX_COLLECTED_MESSAGE_BYTES",
        len(json.dumps(message).encode("utf-8")) - 1,
    )
    connection = AsyncMock()
    connection.abort = Mock()
    connection.is_connected = Mock(return_value=True)
    connection.receive.return_value = json.dumps(message).encode("utf-8")
    client = DirectoryClient("host", 1234, "mainnet")
    client.connection = connection

    with pytest.raises(DirectoryClientError, match="listen byte limit"):
        await client.listen_for_messages(duration=1.0)

    connection.abort.assert_called_once_with()
    connection.close.assert_not_awaited()
    assert client.connection is None


@pytest.mark.asyncio
async def test_orderbook_fetch_ignores_noise_and_drops_beyond_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Noise does not count toward the orderbook limit, and overflow is dropped."""
    monkeypatch.setattr("jmcore.directory_client.MAX_COLLECTED_MESSAGES", 2)
    connection = AsyncMock()
    client = DirectoryClient("host", 1234, "mainnet")
    client.connection = connection
    client.get_peerlist_with_features = AsyncMock(return_value=[])  # type: ignore[method-assign]
    offer_lines = [
        f"{nick}!PUBLIC!sw0reloffer {oid} 750000 790107726787 500 0.001"
        for oid, nick in enumerate((*VALID_MAKER_NICKS, VALID_MAKER_NICKS[0]))
    ]
    chunks = [
        [_message()] * 50 + [{"type": MessageType.PUBMSG.value, "line": offer_lines[0]}],
        [_message()] * 50 + [{"type": MessageType.PUBMSG.value, "line": offer_lines[1]}],
        [{"type": MessageType.PUBMSG.value, "line": offer_lines[2]}],
    ]

    async def listen_once(duration: float = 5.0, *, keep: Any = None) -> list[dict[str, Any]]:
        chunk = chunks.pop(0) if chunks else []
        return [message for message in chunk if keep is None or keep(message)]

    client.listen_for_messages = listen_once  # type: ignore[method-assign]

    offers, _bonds = await client.fetch_orderbooks(max_wait=3.0, min_wait=0.0, quiet_period=0.0)

    assert sorted((offer.counterparty, offer.oid) for offer in offers) == [
        (VALID_MAKER_NICKS[0], 0),
        (VALID_MAKER_NICKS[1], 1),
    ]
    connection.close.assert_not_awaited()
    assert client.connection is connection


@pytest.mark.asyncio
async def test_orderbook_fetch_survives_flood_within_one_listen_chunk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A flood through the real receive path is filtered and capped, not fatal."""
    monkeypatch.setattr("jmcore.directory_client.MAX_COLLECTED_MESSAGES", 2)
    offers_sent = [
        f"{nick}!PUBLIC!sw0reloffer {oid} 750000 790107726787 500 0.001"
        for oid, nick in enumerate((*VALID_MAKER_NICKS, VALID_MAKER_NICKS[0]))
    ]
    frames = [json.dumps(_message()).encode("utf-8")] * 50
    frames += [
        json.dumps({"type": MessageType.PUBMSG.value, "line": line}).encode("utf-8")
        for line in offers_sent
    ]

    async def receive() -> bytes:
        if frames:
            return frames.pop(0)
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    connection = AsyncMock()
    connection.receive.side_effect = receive
    connection.is_connected = Mock(return_value=True)
    client = DirectoryClient("host", 1234, "mainnet")
    client.connection = connection
    client.get_peerlist_with_features = AsyncMock(return_value=[])  # type: ignore[method-assign]

    offers, _bonds = await client.fetch_orderbooks(max_wait=0.5, min_wait=0.0, quiet_period=0.0)

    assert sorted((offer.counterparty, offer.oid) for offer in offers) == [
        (VALID_MAKER_NICKS[0], 0),
        (VALID_MAKER_NICKS[1], 1),
    ]
    connection.close.assert_not_awaited()
    assert client.connection is connection


@pytest.mark.asyncio
async def test_listener_peerlist_sink_limit_wakes_stalled_fetcher(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full sink fails closed and leaves a wake marker for its sole reader."""
    monkeypatch.setattr("jmcore.directory_client.MAX_INFLIGHT_PEERLIST_CHUNKS", 1)
    on_disconnect = Mock()
    client = DirectoryClient("host", 1234, "mainnet", on_disconnect=on_disconnect)
    connection = AsyncMock()
    connection.abort = Mock()
    connection.receive.side_effect = [
        json.dumps({"type": MessageType.PEERLIST.value, "line": "peer1;loc1.onion:5222"}).encode(
            "utf-8"
        ),
        json.dumps({"type": MessageType.PEERLIST.value, "line": "peer2;loc2.onion:5222"}).encode(
            "utf-8"
        ),
    ]
    client.connection = connection
    client.get_peerlist_with_features = AsyncMock(return_value=[])  # type: ignore[method-assign]
    client._peerlist_inflight = asyncio.Queue(maxsize=1)

    with pytest.raises(DirectoryClientError, match="peerlist in-flight queue limit"):
        await asyncio.wait_for(client.listen_continuously(request_orderbook=False), timeout=1.0)

    assert client._listen_loop_active is False
    assert client.running is False
    assert client._peerlist_inflight is not None
    assert client._peerlist_inflight.get_nowait() is None
    connection.abort.assert_called_once_with()
    connection.close.assert_not_awaited()
    assert client.connection is None
    on_disconnect.assert_called_once_with()
    client._notify_disconnect()
    on_disconnect.assert_called_once_with()


def test_retained_state_limits_preserve_existing_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Existing offers, peers, and features remain updateable at their fixed caps."""
    monkeypatch.setattr("jmcore.directory_client.MAX_RETAINED_OFFERS", 1)
    monkeypatch.setattr("jmcore.directory_client.MAX_RETAINED_PEERS", 1)
    monkeypatch.setattr("jmcore.directory_client.MAX_PEER_FEATURES", 1)
    client = DirectoryClient("host", 1234, "mainnet")
    maker, other_maker = VALID_MAKER_NICKS

    client._merge_peer_features(maker, {FEATURE_NEUTRINO_COMPAT: True})
    assert client._store_offer((maker, 0), _offer(maker, 0))
    assert client._store_offer((maker, 0), _offer(maker, 0, txfee=600))
    client._handle_peerlist_response(f"{maker};updated.onion:5222;F:{FEATURE_NEUTRINO_COMPAT}")

    assert len(client.offers) == 1
    assert client.offers[(maker, 0)].offer.txfee == 600
    assert client._active_peers == {maker: "updated.onion:5222"}
    assert client.peer_features == {maker: {FEATURE_NEUTRINO_COMPAT: True}}

    assert not client._store_offer((other_maker, 0), _offer(other_maker, 0))
    with pytest.raises(DirectoryClientError, match="peer feature cache limit"):
        client._merge_peer_features(other_maker, {})
    with pytest.raises(DirectoryClientError, match="peer feature limit"):
        client._merge_peer_features(maker, {"another-feature": True})

    assert set(client.offers) == {(maker, 0)}
    assert set(client.peer_features) == {maker}


def test_full_offer_cache_accepts_new_offers_once_a_peer_leaves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("jmcore.directory_client.MAX_RETAINED_OFFERS", 1)
    client = DirectoryClient("host", 1234, "mainnet")
    maker, other_maker = VALID_MAKER_NICKS

    assert client._store_offer((maker, 0), _offer(maker, 0))
    assert not client._store_offer((other_maker, 0), _offer(other_maker, 0))
    assert client.remove_offers_for_nick(maker) == 1
    assert client._store_offer((other_maker, 0), _offer(other_maker, 0))


def test_per_nick_offer_cap_ignores_excess_and_reclaims_capacity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Excess new oids are ignored quietly; every removal path frees capacity."""
    monkeypatch.setattr("jmcore.directory_client.MAX_RETAINED_OFFERS_PER_NICK", 2)
    client = DirectoryClient("host", 1234, "mainnet")
    maker, other_maker = VALID_MAKER_NICKS

    assert client._store_offer((maker, 0), _offer(maker, 0))
    assert client._store_offer((maker, 1), _offer(maker, 1))
    assert client._store_offer((maker, 1), _offer(maker, 1, txfee=600))
    assert client.offers[(maker, 1)].offer.txfee == 600
    assert not client._store_offer((maker, 2), _offer(maker, 2))
    assert not client._store_offer((maker, 3), _offer(maker, 3))
    assert set(client.offers) == {(maker, 0), (maker, 1)}
    assert client._store_offer((other_maker, 0), _offer(other_maker, 0))

    client._handle_public_offer_cancellation("cancel 0", maker)
    assert client._store_offer((maker, 2), _offer(maker, 2))
    assert not client._store_offer((maker, 3), _offer(maker, 3))

    assert client.remove_offers_for_nick(maker) == 2
    assert client._store_offer((maker, 3), _offer(maker, 3))
    assert client._store_offer((maker, 4), _offer(maker, 4))
    assert not client._store_offer((maker, 5), _offer(maker, 5))

    client.offers[(maker, 3)].received_at = 0.0
    assert client.cleanup_stale_offers(max_age_seconds=60.0) == 1
    assert client._store_offer((maker, 5), _offer(maker, 5))
    assert not client._store_offer((maker, 6), _offer(maker, 6))


def test_per_nick_offer_cap_reclaims_when_bond_moves_to_new_nick(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rebonding removes the old nick's offer through the same accounting."""
    monkeypatch.setattr("jmcore.directory_client.MAX_RETAINED_OFFERS_PER_NICK", 1)
    client = DirectoryClient("host", 1234, "mainnet")
    maker, other_maker = VALID_MAKER_NICKS

    assert client._store_offer((maker, 0), _offer(maker, 0), "claim")
    assert not client._store_offer((maker, 1), _offer(maker, 1))
    assert client._store_offer((other_maker, 0), _offer(other_maker, 0), "claim")
    assert set(client.offers) == {(other_maker, 0)}
    assert client._store_offer((maker, 1), _offer(maker, 1))


def test_storage_field_byte_limits_reject_untrusted_values() -> None:
    """Storage checks backstop protocol parsing for untrusted directory fields."""
    client = DirectoryClient("host", 1234, "mainnet")

    with pytest.raises(DirectoryClientError, match="peer nick exceeds"):
        client._store_offer(("n" * 65, 0), _offer("n" * 65, 0))
    with pytest.raises(DirectoryClientError, match="peer location exceeds"):
        client._validate_peer_storage(VALID_MAKER_NICKS[0], "l" * 301)
    with pytest.raises(DirectoryClientError, match="feature identifier exceeds"):
        client._merge_peer_features(VALID_MAKER_NICKS[0], {"f" * 129: True})


def test_oversized_peerlist_entry_is_skipped_without_dropping_valid_peers() -> None:
    client = DirectoryClient("host", 1234, "mainnet")
    good = VALID_MAKER_NICKS[0]
    multibyte_nick = "\u20ac" * 22  # 22 characters, 66 UTF-8 bytes
    chunk = ",".join(
        [
            f"{multibyte_nick};big.onion:5222",
            f"{good};good.onion:5222",
            f"{VALID_MAKER_NICKS[1]};{'l' * 301}",
        ]
    )

    peers, malformed = client._process_peerlist_response(chunk)

    assert [(nick, location) for nick, location, _features in peers] == [(good, "good.onion:5222")]
    # Skipped entries still mark the snapshot incomplete so nothing is pruned.
    assert malformed is True
    assert client._active_peers == {good: "good.onion:5222"}


def test_feature_merge_preflights_all_caches_before_any_mutation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("jmcore.directory_client.MAX_PEER_FEATURES", 1)
    client = DirectoryClient("host", 1234, "regtest")
    maker = VALID_MAKER_NICKS[0]
    first, second = _offer(maker, 0), _offer(maker, 1)
    second.features = {"existing": True}
    client._store_offer((maker, 0), first)
    client._store_offer((maker, 1), second)
    client.peer_features[maker] = {}
    with pytest.raises(DirectoryClientError, match="feature limit"):
        client._merge_peer_features(maker, {"new": True})
    assert client.peer_features[maker] == {}
    assert first.features == {}
    assert second.features == {"existing": True}


def test_invalid_offer_metadata_does_not_abort_other_peer_announcements() -> None:
    client = DirectoryClient("host", 1234, "regtest")
    bad, good = VALID_MAKER_NICKS
    invalid = _offer(bad, 0)
    invalid.features = {"€" * 43: True}
    assert not client._cache_offer_announcement(bad, invalid, None)
    assert client.peer_features == {}
    valid = _offer(good, 0)
    valid.features = {"future.v1": True}
    assert client._cache_offer_announcement(good, valid, None)
    assert set(client.offers) == {(good, 0)}
    assert valid.features == {"future.v1": True}


@pytest.mark.asyncio
@pytest.mark.parametrize("features", [["€" * 43], ["f" * 129], [f"f{i}" for i in range(65)]])
async def test_invalid_individual_features_do_not_disconnect_or_prune(features: list[str]) -> None:
    good, bad = VALID_MAKER_NICKS
    connection = AsyncMock()
    connection.receive.side_effect = [
        json.dumps(
            {
                "type": MessageType.PEERLIST.value,
                "line": f"{good};good.onion:5222;F:future.v1,{bad};bad.onion:5222;F:{'+'.join(features)}",
            }
        ).encode(),
        TimeoutError(),
    ]
    client = DirectoryClient("host", 1234, "regtest")
    client.connection = connection
    client._active_peers[bad] = "original.onion:5222"
    client._store_offer((bad, 0), _offer(bad, 0))
    snapshot = await client.get_authoritative_peerlist_snapshot()
    assert snapshot is None
    assert client._active_peers == {bad: "original.onion:5222", good: "good.onion:5222"}
    assert client.peer_features == {good: {"future.v1": True}}
    assert (bad, 0) in client.offers
    connection.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_cumulative_feature_overflow_keeps_valid_peer_presence_authoritative() -> None:
    maker, good = VALID_MAKER_NICKS
    connection = AsyncMock()
    connection.receive.side_effect = [
        json.dumps(
            {
                "type": MessageType.PEERLIST.value,
                "line": f"{maker};maker.onion:5222;F:new,{good};good.onion:5222;F:future.v1",
            }
        ).encode(),
        TimeoutError(),
    ]
    client = DirectoryClient("host", 1234, "regtest")
    client.connection = connection
    existing = {f"f{i}": True for i in range(64)}
    client._merge_peer_features(maker, existing)
    offer = _offer(maker, 0)
    offer.features = dict(existing)
    client._store_offer((maker, 0), offer)
    snapshot = await client.get_authoritative_peerlist_snapshot()
    assert snapshot is not None
    assert snapshot.nicks == {maker, good}
    assert client.peer_features[maker] == existing
    assert offer.features == existing
    assert client.peer_features[good] == {"future.v1": True}
    connection.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_authoritative_peerlist_limit_never_returns_partial_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A peerlist that exceeds its retained peer limit is not authoritative."""
    monkeypatch.setattr("jmcore.directory_client.MAX_RETAINED_PEERS", 1)
    connection = AsyncMock()
    connection.abort = Mock()
    connection.receive.side_effect = [
        json.dumps({"type": MessageType.PEERLIST.value, "line": "peer1;loc1.onion:5222"}).encode(
            "utf-8"
        ),
        json.dumps({"type": MessageType.PEERLIST.value, "line": "peer2;loc2.onion:5222"}).encode(
            "utf-8"
        ),
    ]
    client = DirectoryClient("host", 1234, "mainnet")
    client.connection = connection

    with pytest.raises(DirectoryClientError, match="active peer limit"):
        await client.get_authoritative_peerlist_snapshot()

    connection.abort.assert_called_once_with()
    connection.close.assert_not_awaited()
    assert client.connection is None
    assert client.get_active_nicks() == {"peer1"}
