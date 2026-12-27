"""
Unit tests for Taker protocol handling.

Tests:
- NaCl encryption setup and message exchange
- PoDLE commitment generation and revelation
- Fill, Auth, TX phases
- Signature collection
- Multi-maker coordination
"""

from __future__ import annotations

import asyncio
import base64
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from _taker_test_helpers import (
    initialize_test_commitment_history,
    make_crypto_pair,
    make_directory_client,
    make_taker_config,
    make_utxo,
    register_direct_peer,
)
from jmcore.bitcoin import TxInput, TxOutput, parse_transaction_bytes, serialize_transaction
from jmcore.constants import DUST_THRESHOLD
from jmcore.crypto import NickIdentity
from jmcore.directory_pool import DirectoryConnectionResult
from jmcore.encryption import CryptoSession
from jmcore.models import NetworkType, Offer, OfferType
from jmcore.network import ONION_HOSTID
from jmcore.protocol import MakerError, MessageType
from jmwallet.backends.base import Transaction
from jmwallet.wallet.models import UTXOInfo
from loguru import logger

from taker.multi_directory import ChannelBinding
from taker.podle_manager import CommitmentHistoryError, PoDLEManager
from taker.taker import (
    MakerSession,
    PhaseResult,
    Taker,
    TakerState,
    _estimate_initial_tx_shape,
    _initial_fee_confirmation_values,
)
from taker.tx_builder import build_coinjoin_tx


@pytest.fixture(autouse=True)
def prepared_round_history(tmp_path: Path) -> None:
    """Protocol rounds use tmp_path for explicit data-directory overrides."""
    initialize_test_commitment_history(tmp_path)


@pytest.fixture
def mock_wallet():
    """Mock wallet service."""
    wallet = AsyncMock()
    wallet.mixdepth_count = 5
    wallet.sync_all = AsyncMock()
    wallet.get_total_balance = AsyncMock(return_value=100_000_000)
    wallet.get_balance = AsyncMock(return_value=50_000_000)
    wallet.get_utxos = AsyncMock(
        return_value=[
            make_utxo(txid_char="a", address="bcrt1qtest1"),
            make_utxo(txid_char="b", address="bcrt1qtest2", path="m/84'/1'/0'/0/1"),
        ]
    )
    wallet.get_receive_address = Mock(return_value="bcrt1qdest")
    wallet.get_new_internal_address = Mock(return_value="bcrt1qchange")
    wallet.get_key_for_address = Mock()
    wallet.select_utxos = Mock(return_value=[make_utxo(txid_char="a", address="bcrt1qtest1")])
    # Sync method on the real WalletService; the pre-flight eligibility check
    # (issue #528) calls it without awaiting, so it must not be an AsyncMock.
    wallet.get_locked_input_outpoints = Mock(return_value=set())
    wallet.close = AsyncMock()
    wallet.wallet_fingerprint = "deadbeef"
    return wallet


@pytest.fixture
def mock_backend():
    """Mock blockchain backend."""
    backend = AsyncMock()
    backend.get_utxo = AsyncMock(
        return_value=make_utxo(txid_char="c", value=10_000_000, address="bcrt1qmaker")
    )
    backend.get_transaction = AsyncMock()
    backend.get_block_height = AsyncMock(return_value=840_000)
    backend.broadcast_transaction = AsyncMock(return_value="txid123")
    # can_provide_neutrino_metadata is a synchronous method, not async
    backend.can_provide_neutrino_metadata = Mock(return_value=True)
    backend.requires_neutrino_metadata = Mock(return_value=False)
    backend.can_estimate_fee = Mock(return_value=False)
    backend.get_mempool_min_fee = AsyncMock(return_value=None)
    return backend


@pytest.fixture
def mock_config():
    """Mock taker config."""
    return make_taker_config(
        counterparty_count=2,
        minimum_makers=2,
        taker_utxo_age=1,
        taker_utxo_amtpercent=20,
        tx_fee_factor=1.0,
        maker_timeout_sec=30.0,
        order_wait_time=10.0,
    )


@pytest.fixture
def sample_offer():
    """Sample maker offer."""
    return Offer(
        ordertype=OfferType.SW0_RELATIVE,
        oid=0,
        minsize=10000,
        maxsize=100_000_000,
        txfee=500,
        cjfee="0.00025",  # 0.025% relative
        counterparty="J5TestMaker",
    )


@pytest.fixture
def sample_offer2():
    """Second sample maker offer."""
    return Offer(
        ordertype=OfferType.SW0_RELATIVE,
        oid=1,
        minsize=10000,
        maxsize=100_000_000,
        txfee=500,
        cjfee="0.0003",  # 0.03% relative
        counterparty="J5TestMaker2",
    )


def test_initial_tx_shape_matches_fee_budget_assumptions() -> None:
    """Initial confirmations use the same shapes as fee budgeting."""
    assert _estimate_initial_tx_shape(3, 9, is_sweep=True, max_maker_utxos=15) == (30, 19)
    assert _estimate_initial_tx_shape(3, 9, is_sweep=False, max_maker_utxos=15) == (14, 20)


@pytest.mark.parametrize(("cap", "inputs"), [(0, 30), (1, 12), (2, 21), (3, 30), (15, 30)])
def test_sweep_tx_shape_budgets_normal_inputs_within_admission_cap(cap: int, inputs: int) -> None:
    assert _estimate_initial_tx_shape(3, 9, is_sweep=True, max_maker_utxos=cap) == (inputs, 19)


@pytest.mark.asyncio
async def test_connect_reports_partial_directory_availability(
    mock_wallet, mock_backend, mock_config
) -> None:
    taker = Taker(mock_wallet, mock_backend, mock_config)
    directory_client = MagicMock()
    directory_client.connect_all = AsyncMock(return_value=2)
    directory_client.last_connection_result = DirectoryConnectionResult(connected=2, total=3)
    taker.directory_client = directory_client
    taker._monitor_pending_transactions = AsyncMock()
    taker._periodic_rescan = AsyncMock()
    taker._periodic_directory_connection_status = AsyncMock()

    records = []
    sink_id = logger.add(lambda message: records.append(message.record), level="INFO")
    try:
        await taker.connect()
    finally:
        logger.remove(sink_id)

    assert any(
        record["level"].name == "WARNING"
        and record["message"] == "Connected to 2/3 directory servers (1 unavailable)"
        for record in records
    )
    assert not any(record["level"].name == "ERROR" for record in records)
    await asyncio.gather(*taker._background_tasks)


@pytest.mark.asyncio
async def test_connect_raises_when_no_directory_is_available(
    mock_wallet, mock_backend, mock_config
) -> None:
    taker = Taker(mock_wallet, mock_backend, mock_config)
    directory_client = MagicMock()
    directory_client.connect_all = AsyncMock(return_value=0)
    directory_client.last_connection_result = DirectoryConnectionResult(connected=0, total=3)
    taker.directory_client = directory_client

    with pytest.raises(RuntimeError, match="Failed to connect to any directory server"):
        await taker.connect()

    assert taker.running is False


def test_initial_fee_confirmation_uses_committed_sweep_budget(
    mock_wallet, mock_backend, mock_config
) -> None:
    """Sweep confirmation discloses its budget; normal mode uses randomization."""
    session = Taker(mock_wallet, mock_backend, mock_config)._session
    session.is_sweep = True
    session._sweep_tx_fee_budget = 1_421
    session._fee_rate = 0.6

    assert _initial_fee_confirmation_values(session, 3, 9, 15) == (30, 19, 1_421, 0.6)

    session.is_sweep = False
    session._randomized_fee_rate = 0.63
    with patch.object(session, "_estimate_tx_fee", return_value=1_004) as estimate:
        values = _initial_fee_confirmation_values(session, 3, 9, 15)

    assert values == (14, 20, 1_004, 0.63)
    estimate.assert_called_once_with(14, 20)


@pytest.mark.asyncio
async def test_taker_initialization(mock_wallet, mock_backend, mock_config):
    """Test taker initialization."""
    taker = Taker(mock_wallet, mock_backend, mock_config)

    assert taker.wallet == mock_wallet
    assert taker.backend == mock_backend
    assert taker.config == mock_config
    assert taker.state == TakerState.IDLE
    # v5 nicks for reference implementation compatibility
    assert taker.nick.startswith("J5")
    assert len(taker._session.maker_sessions) == 0


@pytest.mark.asyncio
async def test_encryption_session_setup():
    """Test NaCl encryption session setup between taker and maker."""
    taker_crypto, maker_crypto = make_crypto_pair()

    # Test encryption/decryption
    plaintext = "test message"
    encrypted = taker_crypto.encrypt(plaintext)
    assert encrypted != plaintext

    # Maker decrypts
    decrypted = maker_crypto.decrypt(encrypted)
    assert decrypted == plaintext

    # Test reverse direction
    plaintext2 = "response message"
    encrypted2 = maker_crypto.encrypt(plaintext2)
    decrypted2 = taker_crypto.decrypt(encrypted2)
    assert decrypted2 == plaintext2


@pytest.mark.asyncio
async def test_podle_generation(mock_wallet, tmp_path):
    """Test PoDLE commitment generation using PoDLEManager."""
    # Create sample UTXOs
    utxos = [
        make_utxo(txid_char="a", address="bcrt1qtest1"),
        make_utxo(
            txid_char="b",
            vout=1,
            value=30_000_000,
            address="bcrt1qtest2",
            path="m/84'/1'/0'/0/1",
        ),
    ]

    # Mock private key getter
    def get_private_key(addr: str) -> bytes | None:
        # Return a dummy private key
        return b"\x01" * 32

    # Use PoDLEManager with temporary data directory
    manager = PoDLEManager(data_dir=tmp_path)

    # Generate PoDLE commitment
    commitment = manager.generate_fresh_commitment(
        wallet_utxos=utxos,
        cj_amount=10_000_000,
        private_key_getter=get_private_key,
        min_confirmations=1,
        min_percent=20,
    )

    assert commitment is not None
    assert commitment.p is not None
    assert commitment.p2 is not None
    assert commitment.sig is not None
    assert commitment.e is not None
    assert len(commitment.utxo) > 0

    # Test commitment serialization
    # Format: 'P' + 64 hex chars = 65 chars (P prefix for standard PoDLE)
    commitment_str = commitment.to_commitment_str()
    assert len(commitment_str) == 65  # 'P' + 32 bytes in hex
    assert commitment_str.startswith("P")

    # Test revelation serialization
    revelation = commitment.to_revelation()
    assert "utxo" in revelation
    assert "P" in revelation
    assert "P2" in revelation
    assert "sig" in revelation
    assert "e" in revelation

    # Verify commitment was tracked
    assert len(manager.used_commitments) == 1
    assert commitment.to_commitment_str()[1:] in manager.used_commitments  # Strip 'P' prefix


@pytest.mark.asyncio
async def test_podle_retry_limit(mock_wallet, tmp_path):
    """Test that PoDLE respects max_retries limit."""
    # Create a single UTXO
    utxos = [make_utxo(txid_char="a", address="bcrt1qtest1")]

    def get_private_key(addr: str) -> bytes | None:
        return b"\x01" * 32

    from taker.podle_manager import PoDLEManager

    manager = PoDLEManager(data_dir=tmp_path)

    # Generate 3 commitments with max_retries=3 (indices 0,1,2)
    for i in range(3):
        commitment = manager.generate_fresh_commitment(
            wallet_utxos=utxos,
            cj_amount=10_000_000,
            private_key_getter=get_private_key,
            min_confirmations=1,
            min_percent=20,
            max_retries=3,
        )
        assert commitment is not None
        assert commitment.index == i

    # 4th attempt should fail - UTXO exhausted
    commitment = manager.generate_fresh_commitment(
        wallet_utxos=utxos,
        cj_amount=10_000_000,
        private_key_getter=get_private_key,
        min_confirmations=1,
        min_percent=20,
        max_retries=3,
    )
    assert commitment is None  # No fresh commitment available


@pytest.mark.asyncio
async def test_podle_utxo_deprioritization(mock_wallet, tmp_path):
    """Test that fresh UTXOs are naturally preferred via lazy evaluation.

    The implementation uses lazy evaluation: it tries UTXOs in order (sorted by
    confirmations/value) and for each UTXO tries indices 0..max_retries-1 until
    finding an unused commitment. Fresh UTXOs succeed faster (at index 0).
    """
    # Create two UTXOs: UTXO_B has more confirmations, so it's tried first
    utxos = [
        make_utxo(txid_char="a", address="bcrt1qtest1"),
        make_utxo(
            txid_char="b",
            vout=1,
            address="bcrt1qtest2",
            confirmations=20,
            path="m/84'/1'/0'/0/1",
        ),
    ]

    # Use different private keys for different addresses
    def get_private_key(addr: str) -> bytes | None:
        if addr == "bcrt1qtest1":
            return b"\x01" * 32
        elif addr == "bcrt1qtest2":
            return b"\x02" * 32
        return None

    from taker.podle_manager import PoDLEManager

    manager = PoDLEManager(data_dir=tmp_path)

    # Use UTXO_B twice (indices 0, 1) - higher confirmations means tried first
    for _ in range(2):
        commitment = manager.generate_fresh_commitment(
            wallet_utxos=[utxos[1]],  # Only UTXO_B (higher confs)
            cj_amount=10_000_000,
            private_key_getter=get_private_key,
            min_confirmations=1,
            min_percent=20,
            max_retries=3,
        )
        assert commitment is not None
        assert commitment.utxo.startswith("bbbb")

    # Now with both UTXOs, UTXO_B is still tried first (higher confs)
    # But indices 0,1 are used, so it will use index 2
    commitment = manager.generate_fresh_commitment(
        wallet_utxos=utxos,  # Both UTXOs
        cj_amount=10_000_000,
        private_key_getter=get_private_key,
        min_confirmations=1,
        min_percent=20,
        max_retries=3,
    )
    assert commitment is not None
    # UTXO_B should still be selected (higher confirmations, uses index 2)
    assert commitment.utxo.startswith("bbbb")
    assert commitment.index == 2


@pytest.mark.asyncio
async def test_fill_phase_encryption():
    """Test !fill phase with encryption setup."""
    taker_crypto, maker_crypto = make_crypto_pair()

    # Now both can communicate securely
    test_msg = "encrypted test"
    encrypted = taker_crypto.encrypt(test_msg)
    decrypted = maker_crypto.decrypt(encrypted)
    assert decrypted == test_msg


@pytest.mark.asyncio
async def test_auth_phase_encryption():
    """Test !auth phase with encrypted revelation."""
    taker_crypto, maker_crypto = make_crypto_pair()

    # Taker creates revelation and encrypts it
    revelation_str = "txid:vout|P_hex|P2_hex|sig_hex|e_hex"
    encrypted_revelation = taker_crypto.encrypt(revelation_str)

    # Maker receives and decrypts
    decrypted_revelation = maker_crypto.decrypt(encrypted_revelation)
    assert decrypted_revelation == revelation_str

    # Maker creates ioauth response
    ioauth_data = "txid1:0,txid2:1 auth_pub cj_addr change_addr btc_sig"
    encrypted_ioauth = maker_crypto.encrypt(ioauth_data)

    # Taker decrypts ioauth
    decrypted_ioauth = taker_crypto.decrypt(encrypted_ioauth)
    assert decrypted_ioauth == ioauth_data


@pytest.mark.asyncio
async def test_tx_phase_encryption():
    """Test !tx phase with encrypted transaction."""
    taker_crypto, maker_crypto = make_crypto_pair()

    # Taker encodes and encrypts transaction
    tx_bytes = b"\x01\x00\x00\x00" * 10  # Dummy transaction
    tx_b64 = base64.b64encode(tx_bytes).decode("ascii")
    encrypted_tx = taker_crypto.encrypt(tx_b64)

    # Maker decrypts and decodes
    decrypted_tx_b64 = maker_crypto.decrypt(encrypted_tx)
    decoded_tx = base64.b64decode(decrypted_tx_b64)
    assert decoded_tx == tx_bytes

    # Maker creates signature
    sig_bytes = b"\x30\x44" + b"\x00" * 70  # Dummy DER signature
    pub_bytes = b"\x02" + b"\x00" * 33  # Dummy compressed pubkey

    # Encode signature: varint(sig_len) + sig + varint(pub_len) + pub
    sig_len = len(sig_bytes)
    pub_len = len(pub_bytes)
    sig_data = bytes([sig_len]) + sig_bytes + bytes([pub_len]) + pub_bytes
    sig_b64 = base64.b64encode(sig_data).decode("ascii")

    # Encrypt signature
    encrypted_sig = maker_crypto.encrypt(sig_b64)

    # Taker decrypts
    decrypted_sig_b64 = taker_crypto.decrypt(encrypted_sig)
    assert decrypted_sig_b64 == sig_b64


@pytest.mark.asyncio
async def test_maker_session_tracking():
    """Test tracking multiple maker sessions."""
    offer1 = Offer(
        ordertype=OfferType.SW0_RELATIVE,
        oid=0,
        minsize=10000,
        maxsize=100_000_000,
        txfee=500,
        cjfee="0.0001",
        counterparty="J5Maker1",
    )

    offer2 = Offer(
        ordertype=OfferType.SW0_RELATIVE,
        oid=1,
        minsize=10000,
        maxsize=100_000_000,
        txfee=500,
        cjfee="0.0002",
        counterparty="J5Maker2",
    )

    # Create sessions
    session1 = MakerSession(nick="J5Maker1", offer=offer1)
    session2 = MakerSession(nick="J5Maker2", offer=offer2)

    # Simulate fill phase responses
    session1.pubkey = "aabb" * 16
    session1.responded_fill = True

    session2.pubkey = "ccdd" * 16
    session2.responded_fill = True

    # Simulate auth phase responses
    session1.utxos = [{"txid": "tx1", "vout": 0, "value": 10000000, "address": "addr1"}]
    session1.cj_address = "bcrt1qmaker1cj"
    session1.change_address = "bcrt1qmaker1change"
    session1.responded_auth = True

    session2.utxos = [{"txid": "tx2", "vout": 0, "value": 10000000, "address": "addr2"}]
    session2.cj_address = "bcrt1qmaker2cj"
    session2.change_address = "bcrt1qmaker2change"
    session2.responded_auth = True

    # Verify session state
    assert session1.responded_fill
    assert session1.responded_auth
    assert len(session1.utxos) == 1

    assert session2.responded_fill
    assert session2.responded_auth
    assert len(session2.utxos) == 1


@pytest.mark.asyncio
async def test_message_encryption_roundtrip():
    """Test complete message encryption/decryption roundtrip."""
    # Simulate taker-maker communication
    sessions = {}

    # Maker 1
    sessions["maker1"] = make_crypto_pair()

    # Maker 2
    sessions["maker2"] = make_crypto_pair()

    # Test auth messages to both makers
    revelation = "utxo|P|P2|sig|e"

    for maker_id, (taker_crypto, maker_crypto) in sessions.items():
        # Taker encrypts and sends
        encrypted = taker_crypto.encrypt(revelation)

        # Maker decrypts
        decrypted = maker_crypto.decrypt(encrypted)
        assert decrypted == revelation

        # Maker responds with ioauth
        ioauth = f"{maker_id}_utxo:0 pubkey cj_addr change_addr sig"
        encrypted_ioauth = maker_crypto.encrypt(ioauth)

        # Taker decrypts
        decrypted_ioauth = taker_crypto.decrypt(encrypted_ioauth)
        assert decrypted_ioauth == ioauth


if __name__ == "__main__":
    pytest.main([__file__, "-v"])


# --- Tests for PhaseResult and Maker Replacement Logic ---


class TestPhaseResult:
    """Tests for PhaseResult dataclass."""

    def test_phase_result_success(self):
        """Test successful phase result."""
        result = PhaseResult(success=True)
        assert result.success
        assert result.failed_makers == []
        assert not result.blacklist_error
        assert not result.needs_replacement

    def test_phase_result_failure_with_failed_makers(self):
        """Test failed phase result with failed makers."""
        result = PhaseResult(
            success=False, failed_makers=["maker1", "maker2"], blacklist_error=False
        )
        assert not result.success
        assert result.failed_makers == ["maker1", "maker2"]
        assert not result.blacklist_error
        assert result.needs_replacement  # Has failed makers, so needs replacement

    def test_phase_result_blacklist_error(self):
        """Test phase result with blacklist error."""
        result = PhaseResult(success=False, failed_makers=["maker1"], blacklist_error=True)
        assert not result.success
        assert result.blacklist_error
        assert result.needs_replacement

    def test_phase_result_success_with_some_failures(self):
        """Test successful phase even with some failed makers (but enough remaining)."""
        # Success can have failed makers if enough responded
        result = PhaseResult(success=True, failed_makers=["maker1"])
        assert result.success
        assert result.failed_makers == ["maker1"]
        # Even though we have failed makers, we don't need replacement since we succeeded
        assert not result.needs_replacement


class TestMakerReplacementConfig:
    """Tests for maker replacement configuration."""

    def test_max_maker_replacement_default(self):
        """Test default max_maker_replacement_attempts value."""
        config = make_taker_config()
        assert config.max_maker_replacement_attempts == 3

    def test_max_maker_replacement_custom(self):
        """Test custom max_maker_replacement_attempts value."""
        config = make_taker_config(max_maker_replacement_attempts=5)
        assert config.max_maker_replacement_attempts == 5

    def test_max_maker_replacement_disabled(self):
        """Test disabled maker replacement (set to 0)."""
        config = make_taker_config(max_maker_replacement_attempts=0)
        assert config.max_maker_replacement_attempts == 0

    def test_max_maker_replacement_bounds(self):
        """Test max_maker_replacement_attempts bounds validation."""
        # Should accept max value of 10
        config = make_taker_config(max_maker_replacement_attempts=10)
        assert config.max_maker_replacement_attempts == 10

        # Should reject value > 10
        with pytest.raises(ValueError):
            make_taker_config(max_maker_replacement_attempts=11)


# --- Tests for MultiDirectoryClient Direct Peer Connections ---


class TestMultiDirectoryClientDirectConnections:
    """Tests for MultiDirectoryClient direct peer connection feature."""

    def test_direct_connections_enabled_by_default(self):
        """Test that direct connections are enabled by default."""
        client = make_directory_client()

        assert client.prefer_direct_connections is True
        assert client.our_location == "NOT-SERVING-ONION"
        assert client._peer_connections == {}

    def test_resolves_configured_directory_identity(self):
        client = make_directory_client()

        kwargs = client._build_client_kwargs("localhost", 5222)

        assert kwargs["nick_auth_directory_id"] == "test:taker-directory"

    def test_direct_connections_can_be_disabled(self):
        """Test that direct connections can be disabled."""
        client = make_directory_client(prefer_direct_connections=False)

        assert client.prefer_direct_connections is False

    def test_get_peer_location_returns_none_when_not_found(self):
        """Test _get_peer_location returns None for unknown nicks."""
        client = make_directory_client()

        location = client._get_peer_location("J5unknown")
        assert location is None

    def test_should_try_direct_connect_disabled(self):
        """Test _should_try_direct_connect returns False when disabled."""
        client = make_directory_client(prefer_direct_connections=False)

        assert not client._should_try_direct_connect("J5maker")

    def test_get_connected_peer_returns_none_when_not_connected(self):
        """Test _get_connected_peer returns None when no connection exists."""
        client = make_directory_client()

        peer = client._get_connected_peer("J5maker")
        assert peer is None

    @pytest.mark.asyncio
    async def test_cleanup_peer_connections(self):
        """Test that peer connections are cleaned up on close."""
        from unittest.mock import AsyncMock

        from jmcore.network import OnionPeer

        client = make_directory_client()

        # Add a mock peer
        mock_peer = Mock(spec=OnionPeer)
        mock_peer.disconnect = AsyncMock()
        client._peer_connections["J5maker"] = mock_peer

        # Cleanup
        await client._cleanup_peer_connections()

        mock_peer.disconnect.assert_called_once()
        assert client._peer_connections == {}

    @pytest.mark.asyncio
    async def test_failed_direct_peer_falls_back_to_directory(self):
        """A peer whose setup failed must not blackhole the outgoing message."""
        client = make_directory_client()
        maker_nick = "J5maker"
        server = "directory.test:5222"
        directory = Mock()
        directory._active_peers = {maker_nick: "maker.onion:5222"}
        directory.send_private_message = AsyncMock()
        client.clients = {server: directory}
        client._active_nicks = {maker_nick: {server: True}}

        failed_peer = Mock()
        failed_peer.is_connected.return_value = False
        failed_peer.is_connecting.return_value = False
        failed_peer.try_to_connect.return_value = None
        failed_peer.send_privmsg = AsyncMock()
        client._peer_connections[maker_nick] = failed_peer

        channel = await client.send_privmsg(maker_nick, "fill", "payload")

        assert channel == f"directory:{server}"
        failed_peer.send_privmsg.assert_not_awaited()
        directory.send_private_message.assert_awaited_once_with(maker_nick, "fill", "payload")

    @pytest.mark.asyncio
    async def test_wait_for_responses_deduplicates_sig_content_across_directories(self):
        """Cross-directory duplicate !sig messages must be counted only once.

        When two directory servers both relay the same !sig from a maker, the
        taker should accumulate only one copy.  Previously the deduplication
        guard was skipped for !sig, causing the second relay to be treated as a
        second (spurious) signature that then failed to verify any input.
        """

        client = make_directory_client()

        maker = NickIdentity(5)
        maker_nick = maker.nick
        sig_data = "deadbeefdeadbeef"
        # Two signed lines relayed by different directory servers but carrying
        # the identical, validly-signed !sig payload from the same maker.
        signed = maker.sign_message(sig_data, ONION_HOSTID)
        line = f"{maker_nick}!{client.nick_identity.nick}!sig {signed}"
        msg_dir1 = {"type": MessageType.PRIVMSG.value, "line": line, "source": "dir1"}
        msg_dir2 = {"type": MessageType.PRIVMSG.value, "line": line, "source": "dir2"}

        # Pre-load both messages into the direct queue so wait_for_responses
        # drains them without actually opening network connections.
        register_direct_peer(client, maker_nick)
        await client._on_peer_message(maker_nick, json.dumps(msg_dir1).encode())
        await client._on_peer_message(maker_nick, json.dumps(msg_dir2).encode())

        # Stub out directory clients so no real listening happens.
        client.clients = {}

        responses = await client.wait_for_responses(
            expected_nicks=[maker_nick],
            expected_command="!sig",
            timeout=2.0,
            expected_counts={maker_nick: 1},
        )

        assert maker_nick in responses
        assert len(responses[maker_nick]["data"]) == 1
        assert responses[maker_nick]["data"][0].split()[0] == sig_data


# --- Tests for Sweep Mode CJ Amount Preservation ---


class TestSweepCjAmountPreservation:
    """Tests for sweep mode cj_amount preservation.

    This tests a critical bug fix: in sweep mode, the cj_amount sent in the
    !fill message must be preserved in _phase_build_tx. If we recalculate
    cj_amount when actual maker inputs differ from our estimate, the maker
    will reject the transaction with "wrong change" because they calculate
    their expected change based on the original cj_amount from !fill.

    See: https://github.com/JoinMarket-Org/joinmarket-clientserver maker.py
    verify_unsigned_tx() - maker calculates expected_change based on the
    amount from !fill, not a recalculated amount.
    """

    @pytest.fixture
    def mock_wallet_for_sweep(self):
        """Mock wallet service configured for sweep mode."""
        wallet = AsyncMock()
        wallet.mixdepth_count = 5
        wallet.sync_all = AsyncMock()
        wallet.get_total_balance = AsyncMock(return_value=100_000_000)
        wallet.get_balance = AsyncMock(return_value=50_000_000)

        # Two UTXOs for sweep (147,483 sats total, matching the bug report)
        sweep_utxos = [
            UTXOInfo(
                txid="1111111111111111111111111111111111111111111111111111111111111111",
                vout=2,
                value=68_874,
                address="bcrt1qtest1",
                confirmations=1244,
                scriptpubkey="0014" + "00" * 20,
                path="m/84'/1'/0'/0/0",
                mixdepth=3,
            ),
            UTXOInfo(
                txid="2222222222222222222222222222222222222222222222222222222222222222",
                vout=15,
                value=78_609,
                address="bcrt1qtest2",
                confirmations=1000,
                scriptpubkey="0014" + "00" * 20,
                path="m/84'/1'/0'/0/1",
                mixdepth=3,
            ),
        ]
        wallet.get_utxos = AsyncMock(return_value=sweep_utxos)
        wallet.get_all_utxos = Mock(return_value=sweep_utxos)
        wallet.get_receive_address = Mock(return_value="bcrt1qdest")
        wallet.get_new_internal_address = Mock(return_value="bcrt1qchange")
        wallet.get_key_for_address = Mock()
        wallet.select_utxos = Mock(return_value=sweep_utxos)
        wallet.reserve_coinjoin_inputs = Mock(return_value=True)
        wallet.close = AsyncMock()
        return wallet

    @pytest.fixture
    def mock_backend_for_sweep(self):
        """Mock blockchain backend."""
        backend = AsyncMock()
        # Maker's UTXO
        backend.get_utxo = AsyncMock(
            return_value=UTXOInfo(
                txid="3333333333333333333333333333333333333333333333333333333333333333",
                vout=18,
                value=467_555,
                address="bcrt1qmaker",
                confirmations=100,
                scriptpubkey="0014" + "00" * 20,
                path="m/84'/1'/0'/0/0",
                mixdepth=0,
            )
        )
        backend.get_transaction = AsyncMock()
        backend.get_block_height = AsyncMock(return_value=840_000)
        backend.broadcast_transaction = AsyncMock(return_value="txid123")
        backend.can_provide_neutrino_metadata = Mock(return_value=False)
        backend.requires_neutrino_metadata = Mock(return_value=False)
        return backend

    @pytest.fixture
    def taker_config_for_sweep(self):
        """Taker config for sweep mode test."""
        return make_taker_config(
            counterparty_count=1,
            minimum_makers=1,
            taker_utxo_age=1,
            taker_utxo_amtpercent=20,
            tx_fee_factor=1.0,
            maker_timeout_sec=30.0,
            order_wait_time=10.0,
            fee_rate=1.0,  # 1 sat/vB
        )

    @staticmethod
    def _make_single_utxo_maker_session() -> tuple[str, MakerSession]:
        """Create a maker session with a single UTXO for sweep tests.

        Returns (nick, session) tuple ready to assign to taker._session.maker_sessions.
        """
        nick = "J55Jha4vGPR5fTFv"
        maker_offer = Offer(
            ordertype=OfferType.SW0_ABSOLUTE,  # Absolute fee = 0
            oid=0,
            minsize=10000,
            maxsize=1_000_000_000,
            txfee=500,  # Maker contributes 500 sats to tx fee
            cjfee=0,  # Zero fee
            counterparty=nick,
        )
        session = MakerSession(nick=nick, offer=maker_offer)
        session.pubkey = "e131e3bb667eb124" + "00" * 24
        session.responded_fill = True
        session.responded_auth = True
        session.utxos = [
            {
                "txid": "3" * 64,
                "vout": 18,
                "value": 467_555,
                "address": "bcrt1qmaker",
            }
        ]
        session.cj_address = "bcrt1qqyqszqgpqyqszqgpqyqszqgpqyqszqgpvxat9t"
        session.change_address = "bcrt1qqgpqyqszqgpqyqszqgpqyqszqgpqyqszazmwwa"
        session.crypto = CryptoSession()
        return nick, session

    @pytest.mark.asyncio
    async def test_sweep_preserves_cj_amount_from_fill(
        self, mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep
    ):
        """Test that sweep mode preserves cj_amount from !fill message.

        This is the exact scenario from the bug report:
        - Taker estimates 2 maker inputs per maker during initial calculation
        - Maker actually has 1 input
        - Without the fix, taker would recalculate cj_amount with lower tx_fee
        - This causes maker to reject tx with "wrong change"

        The fix ensures cj_amount is NOT recalculated in _phase_build_tx.
        """
        taker = Taker(mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep)

        # Simulate sweep mode setup
        taker._session.is_sweep = True
        taker._session.preselected_utxos = mock_wallet_for_sweep.get_all_utxos()

        # Set fee rate (must be done before _phase_build_tx)
        taker._session._fee_rate = 1.0

        # Total input: 147,483 sats (from mock wallet)
        total_input = sum(u.value for u in taker._session.preselected_utxos)

        # Simulate the budget that was calculated at order selection
        # Conservative estimate: 2 taker + 2 maker + 5 buffer = 9 inputs, 3 outputs
        # vsize = 9*68 + 3*31 + 11 = 716 vbytes at 1 sat/vB = 716 sats
        budget = 716
        taker._session._sweep_tx_fee_budget = budget

        # Initial cj_amount calculated during do_coinjoin (before !fill)
        # This is the amount that will be sent to makers in !fill
        # cj_amount = total_input - budget - maker_fees
        initial_cj_amount = total_input - budget  # 146,767 sats

        taker._session.cj_amount = initial_cj_amount

        # Set up a mock maker session with offer
        # Simulate !ioauth response - maker has only 1 input (not 2 as estimated)
        nick, maker_session = self._make_single_utxo_maker_session()
        taker._session.maker_sessions = {nick: maker_session}

        # Call _phase_build_tx - this is where the bug occurred
        result = await taker._session._phase_build_tx(
            destination="bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu",
            mixdepth=3,
        )

        # The transaction should build successfully
        assert result is True

        # CRITICAL: cj_amount must NOT have changed
        # Before the fix, it would be recalculated to a different value
        assert taker._session.cj_amount == initial_cj_amount, (
            f"cj_amount was modified from {initial_cj_amount} to {taker._session.cj_amount}. "
            "This would cause maker to reject tx with 'wrong change'!"
        )
        parsed = parse_transaction_bytes(taker._session.unsigned_tx)
        assert 839_901 <= parsed.locktime <= 840_000
        assert {tx_input.sequence for tx_input in parsed.inputs} == {0xFFFFFFFE}
        mock_backend_for_sweep.get_block_height.assert_awaited_once_with()

    @pytest.mark.asyncio
    async def test_sweep_handles_tx_fee_difference_as_residual(
        self, mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep
    ):
        """Test that tx_fee difference becomes residual (extra miner fee), not cj_amount change.

        When actual maker inputs differ from estimate:
        - Old behavior: recalculate cj_amount -> maker rejects with "wrong change"
        - New behavior: keep cj_amount, use budget as tx_fee -> residual is minimal

        With the new fix, the budget is used as the tx_fee, so the residual should
        only come from integer rounding in calculate_sweep_amount (typically < 100 sats).
        """
        taker = Taker(mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep)

        # Simulate sweep mode
        taker._session.is_sweep = True
        taker._session.preselected_utxos = mock_wallet_for_sweep.get_all_utxos()
        taker._session._fee_rate = 1.0

        # Total input: 147,483 sats (from mock wallet)
        total_input = sum(u.value for u in taker._session.preselected_utxos)

        # Set budget that was calculated at order selection time
        # Conservative estimate: 2 taker + 2 maker + 5 buffer = 9 inputs, 3 outputs
        # vsize = 9*68 + 3*31 + 11 = 716 vbytes at 1 sat/vB = 716 sats
        budget = 716
        taker._session._sweep_tx_fee_budget = budget

        # cj_amount calculated from budget: 147,483 - 716 = 146,767
        taker._session.cj_amount = total_input - budget

        # Maker with only 1 input (different from the estimated 2+buffer)
        nick, maker_session = self._make_single_utxo_maker_session()
        taker._session.maker_sessions = {nick: maker_session}

        result = await taker._session._phase_build_tx(
            destination="bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu",
            mixdepth=3,
        )

        assert result is True

        # Verify cj_amount unchanged
        assert taker._session.cj_amount == total_input - budget

        # With the new fix, residual should be 0 (or minimal from rounding)
        # because we use the budget as tx_fee, not a recalculated fee
        # residual = total_input - cj_amount - maker_fees - budget
        #          = 147,483 - 146,767 - 0 - 716 = 0

    @pytest.mark.asyncio
    async def test_sweep_uses_budget_not_actual_tx_fee(
        self, mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep
    ):
        """Test that sweep uses the tx_fee_budget regardless of actual inputs.

        When makers provide different inputs than estimated:
        - Old behavior: recalculate tx_fee -> mismatch with cj_amount -> residual issue
        - New behavior: use budget as tx_fee -> fee rate may vary but amount is stable

        This test simulates a maker with many UTXOs. The fee rate will be lower
        than requested, but the total fee amount stays at the budget.
        """
        taker = Taker(mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep)

        taker._session.is_sweep = True
        taker._session.preselected_utxos = mock_wallet_for_sweep.get_all_utxos()
        taker._session._fee_rate = 1.0

        # Total taker input: 147,483 sats (from mock wallet)
        total_input = sum(u.value for u in taker._session.preselected_utxos)
        assert total_input == 147_483

        # Simulate order selection: budget was calculated conservatively
        # With 1 maker and conservative estimate (2 inputs/maker + 5 buffer = 7 maker inputs)
        # Total: 2 taker + 7 maker = 9 inputs, 3 outputs (CJ + maker CJ + maker change)
        # vsize = 9*68 + 3*31 + 11 = 716 vbytes at 1 sat/vB = 716 sats
        conservative_budget = 716

        # cj_amount calculated at order selection = total - budget - maker_fees
        # For this test with 0 maker fees: 147,483 - 716 = 146,767 sats
        taker._session.cj_amount = total_input - conservative_budget
        taker._session._sweep_tx_fee_budget = conservative_budget

        # Maker with MANY UTXOs (6 inputs instead of estimated 7)
        # Actually fewer than estimated, so fee rate will be HIGHER than 1 sat/vB
        maker_offer = Offer(
            ordertype=OfferType.SW0_ABSOLUTE,
            oid=0,
            minsize=10000,
            maxsize=1_000_000_000,
            txfee=500,
            cjfee=0,
            counterparty="J597qgx3bTJBCAP7",
        )

        maker_session = MakerSession(nick="J597qgx3bTJBCAP7", offer=maker_offer)
        maker_session.pubkey = "c143f23bdecb05a9" + "00" * 24
        maker_session.responded_fill = True
        maker_session.responded_auth = True
        maker_session.utxos = [
            {
                "txid": "4444444444444444444444444444444444444444444444444444444444444444",
                "vout": 11,
                "value": 55_000,
                "address": "bcrt1qmaker",
            },
            {
                "txid": "5555555555555555555555555555555555555555555555555555555555555555",
                "vout": 12,
                "value": 30_161,
                "address": "bcrt1qmaker",
            },
            {
                "txid": "6666666666666666666666666666666666666666666666666666666666666666",
                "vout": 8,
                "value": 30_749,
                "address": "bcrt1qmaker",
            },
            {
                "txid": "7777777777777777777777777777777777777777777777777777777777777777",
                "vout": 2,
                "value": 30_983,
                "address": "bcrt1qmaker",
            },
            {
                "txid": "8888888888888888888888888888888888888888888888888888888888888888",
                "vout": 12,
                "value": 33_000,
                "address": "bcrt1qmaker",
            },
            {
                "txid": "9999999999999999999999999999999999999999999999999999999999999999",
                "vout": 3,
                "value": 45_921,
                "address": "bcrt1qmaker",
            },
        ]

        maker_session.cj_address = "bcrt1qqyqszqgpqyqszqgpqyqszqgpqyqszqgpvxat9t"
        maker_session.change_address = "bcrt1qqgpqyqszqgpqyqszqgpqyqszqgpqyqszazmwwa"
        maker_session.crypto = CryptoSession()

        taker._session.maker_sessions = {"J597qgx3bTJBCAP7": maker_session}

        result = await taker._session._phase_build_tx(
            destination="bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu",
            mixdepth=3,
        )

        # Should succeed - we use the budget, not actual tx_fee
        assert result is True

        # Verify cj_amount unchanged
        assert taker._session.cj_amount == total_input - conservative_budget

        # The tx_fee used should be the budget
        # actual vsize: 8 inputs * 68 + 3 outputs * 31 + 11 = 648 vbytes
        # effective rate: 716 / 648 = 1.10 sat/vB (higher than requested 1.0)
        # This is the expected behavior: fee amount is stable, rate may vary

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("actual_base_fee", "expected_result"),
        [
            (559, False),  # Below 80% of the budget would overpay too much.
            (560, True),  # At the lower boundary.
            (700, True),  # Exact budget match.
            (840, True),  # At the upper boundary.
            (841, False),  # Above 120% of the budget.
        ],
    )
    async def test_sweep_fee_budget_tolerance_checks_both_directions(
        self,
        mock_wallet_for_sweep,
        mock_backend_for_sweep,
        taker_config_for_sweep,
        actual_base_fee: int,
        expected_result: bool,
    ) -> None:
        """Sweep checks actual transaction shape symmetrically against its budget."""
        taker_config_for_sweep.max_sweep_fee_change = 0.2
        taker = Taker(mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep)
        session = taker._session
        session.is_sweep = True
        session.preselected_utxos = mock_wallet_for_sweep.get_all_utxos()
        session._fee_rate = 1.0
        session._sweep_tx_fee_budget = 700
        session.cj_amount = sum(utxo.value for utxo in session.preselected_utxos) - 700

        nick, maker_session = self._make_single_utxo_maker_session()
        session.maker_sessions = {nick: maker_session}

        with patch.object(session, "_estimate_tx_fee", return_value=actual_base_fee) as estimate:
            result = await session._phase_build_tx(
                destination="bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu",
                mixdepth=3,
            )

        assert result is expected_result
        estimate.assert_any_call(3, 3, use_base_rate=True)
        if expected_result:
            assert session.last_failure_reason is None
        else:
            assert session.last_failure_reason is not None
            assert "fee estimate differs" in session.last_failure_reason

    @pytest.mark.asyncio
    async def test_history_records_source_mixdepth(
        self, mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep
    ) -> None:
        """The history row names the mixdepth the CoinJoin was funded from."""
        from jmwallet.history import HistoryWriteError

        mock_wallet_for_sweep.wallet_fingerprint = "deadbeef"
        taker = Taker(mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep)
        session = taker._session
        session.is_sweep = True
        session.preselected_utxos = mock_wallet_for_sweep.get_all_utxos()
        session._fee_rate = 1.0
        session._sweep_tx_fee_budget = 700
        session.cj_amount = sum(utxo.value for utxo in session.preselected_utxos) - 700
        nick, maker_session = self._make_single_utxo_maker_session()
        session.maker_sessions = {nick: maker_session}

        with patch.object(session, "_estimate_tx_fee", return_value=700):
            assert await session._phase_build_tx(
                destination="bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu", mixdepth=3
            )
        with patch(
            "taker.coinjoin_session.append_history_entry",
            side_effect=HistoryWriteError("stop before contacting makers"),
        ) as append_history:
            await session._phase_collect_signatures()

        assert append_history.call_args.args[0].source_mixdepth == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize("maker_inputs", [1, 6])
    async def test_normal_sweep_budget_allows_target_rate_variation_above_floor(
        self, mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep, maker_inputs
    ) -> None:
        """Typical sweeps do not fund the cap; larger shapes may fall below the target."""
        taker_config_for_sweep.max_maker_utxos = 15
        taker = Taker(mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep)
        session = taker._session
        session.is_sweep = True
        session.preselected_utxos = mock_wallet_for_sweep.get_all_utxos()
        session._fee_rate = 10.0
        session._randomized_fee_rate = 12.0
        session._minimum_fee_rate_sat_vb = 1.0

        estimated_inputs, estimated_outputs = _estimate_initial_tx_shape(
            len(session.preselected_utxos),
            1,
            is_sweep=True,
            max_maker_utxos=taker_config_for_sweep.max_maker_utxos,
        )
        session._sweep_tx_fee_budget = session._estimate_tx_fee(
            estimated_inputs,
            estimated_outputs,
            use_base_rate=True,
        )
        total_input = sum(utxo.value for utxo in session.preselected_utxos)
        original_cj_amount = total_input - session._sweep_tx_fee_budget
        session.cj_amount = original_cj_amount

        nick, maker_session = self._make_single_utxo_maker_session()
        maker_session.utxos = [
            {
                "txid": f"{i:064x}",
                "vout": 0,
                "value": 300_000,
                "address": "bcrt1qmaker",
            }
            for i in range(10, 10 + maker_inputs)
        ]
        session.maker_sessions = {nick: maker_session}

        result = await session._phase_build_tx(
            destination="bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu",
            mixdepth=3,
        )

        assert result is True
        assert session.last_failure_reason is None
        assert session.cj_amount == original_cj_amount
        parsed = parse_transaction_bytes(session.unsigned_tx)
        mining_fee = total_input + 300_000 * maker_inputs - sum(o.value for o in parsed.outputs)
        actual_vsize = (2 + maker_inputs) * 68 + 3 * 31 + 11
        assert mining_fee == session._sweep_tx_fee_budget + maker_session.offer.txfee
        assert mining_fee / actual_vsize >= 1.0
        if maker_inputs == 6:
            assert mining_fee / actual_vsize < session._fee_rate

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("taker_inputs", "makers", "actual_inputs", "budget", "residual"),
        [(3, 10, 22, 145_300, 1), (2, 9, 15, 128_600, 3)],
    )
    async def test_sweep_normal_case_budget_avoids_maximum_input_overpayment(
        self,
        mock_wallet_for_sweep,
        mock_backend_for_sweep,
        taker_config_for_sweep,
        taker_inputs: int,
        makers: int,
        actual_inputs: int,
        budget: int,
        residual: int,
    ) -> None:
        """Synthetic shapes reproduce the two reported fee blowups without mainnet data."""
        session = Taker(
            mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep
        )._session
        session.is_sweep = True
        template = mock_wallet_for_sweep.get_all_utxos()[0]
        session.preselected_utxos = [
            replace(template, txid=f"{i + 1:064x}", vout=0, value=1_000_000)
            for i in range(taker_inputs)
        ]
        session._fee_rate = 50.0
        session._minimum_fee_rate_sat_vb = 1.0
        estimated_inputs, estimated_outputs = _estimate_initial_tx_shape(
            taker_inputs, makers, is_sweep=True, max_maker_utxos=15
        )
        session._sweep_tx_fee_budget = session._estimate_tx_fee(
            estimated_inputs, estimated_outputs, use_base_rate=True
        )
        assert session._sweep_tx_fee_budget == budget
        total_input = taker_inputs * 1_000_000
        session.cj_amount = total_input - budget - residual
        for i in range(makers):
            _, maker = self._make_single_utxo_maker_session()
            maker.nick = f"J5Synthetic{i}"
            maker.offer.counterparty = maker.nick
            maker.offer.txfee = 0
            count = 1 + (i < actual_inputs - taker_inputs - makers)
            maker.utxos = [
                {"txid": f"{100 + i * 10 + j:064x}", "vout": 0, "value": 3_000_000}
                for j in range(count)
            ]
            session.maker_sessions[maker.nick] = maker

        assert await session._phase_build_tx(
            destination="bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu", mixdepth=3
        )

        parsed = parse_transaction_bytes(session.unsigned_tx)
        assert len(parsed.inputs) == actual_inputs
        assert len(parsed.outputs) == 1 + 2 * makers
        total_maker_inputs = (actual_inputs - taker_inputs) * 3_000_000
        mining_fee = total_input + total_maker_inputs - sum(o.value for o in parsed.outputs)
        assert mining_fee == budget + residual
        assert session.cj_amount == total_input - budget - residual
        assert session._verify_unsigned_miner_fee() is None

    @pytest.mark.asyncio
    async def test_fixed_amount_uses_actual_shape_instead_of_sweep_budget(
        self, mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep
    ) -> None:
        session = Taker(
            mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep
        )._session
        session.preselected_utxos = mock_wallet_for_sweep.get_all_utxos()
        session.cj_amount = 100_000
        session._fee_rate = session._randomized_fee_rate = 2.0
        session._sweep_tx_fee_budget = 50_000
        nick, maker = self._make_single_utxo_maker_session()
        session.maker_sessions = {nick: maker}
        mock_wallet_for_sweep.get_new_internal_address.return_value = maker.change_address

        assert await session._phase_build_tx(
            destination="bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu", mixdepth=3
        )

        parsed = parse_transaction_bytes(session.unsigned_tx)
        total_input = sum(u.value for u in session.preselected_utxos) + maker.utxos[0]["value"]
        mining_fee = total_input - sum(o.value for o in parsed.outputs)
        assert len(parsed.outputs) == 4
        assert mining_fee == (3 * 68 + 4 * 31 + 11) * 2 + maker.offer.txfee

    @pytest.mark.asyncio
    async def test_sweep_accepts_dropped_maker_fee_as_residual(
        self, mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep
    ) -> None:
        """An approved maker fee may become miner fee without increasing outflow."""
        taker = Taker(mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep)
        session = taker._session
        session.is_sweep = True
        session.preselected_utxos = mock_wallet_for_sweep.get_all_utxos()
        session._fee_rate = 1.0
        session._sweep_tx_fee_budget = 700

        total_input = sum(utxo.value for utxo in session.preselected_utxos)
        dropped_maker_fee = 2_000
        session.cj_amount = total_input - session._sweep_tx_fee_budget - dropped_maker_fee
        nick, maker_session = self._make_single_utxo_maker_session()
        session.maker_sessions = {nick: maker_session}

        result = await session._phase_build_tx(
            destination="bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu",
            mixdepth=3,
        )

        assert result is True
        assert session.unsigned_tx != b""
        assert session.last_failure_reason is None

    @pytest.mark.asyncio
    async def test_sweep_explains_equalized_target_increase_after_replacement(
        self, mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep
    ) -> None:
        taker_config_for_sweep.equalize_cj_fees = True
        taker = Taker(mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep)
        session = taker._session
        session.is_sweep = True
        session.preselected_utxos = mock_wallet_for_sweep.get_all_utxos()
        session._fee_rate = 1.0
        session._sweep_tx_fee_budget = 700

        total_input = sum(utxo.value for utxo in session.preselected_utxos)
        originally_reserved_maker_fee = 100
        session.cj_amount = (
            total_input - session._sweep_tx_fee_budget - originally_reserved_maker_fee
        )
        nick, maker_session = self._make_single_utxo_maker_session()
        maker_session.offer = maker_session.offer.model_copy(update={"cjfee": 500})
        session.maker_sessions = {nick: maker_session}

        result = await session._phase_build_tx(
            destination="bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu",
            mixdepth=3,
        )

        assert result is False
        assert session.last_failure_reason is not None
        assert "replacement maker raised the uniform fee target" in session.last_failure_reason

    @pytest.mark.asyncio
    async def test_sweep_aborts_when_effective_fee_rate_below_relay_floor(
        self, mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep
    ):
        """A sweep whose fixed budget cannot cover the relay minimum must fail.

        The budget is estimated from an assumed maker input count. If makers
        contribute far more inputs, the fixed budget spread over the larger
        transaction drops below 1 sat/vB and the sweep would never relay;
        failing the round beats broadcasting a doomed transaction.
        """
        taker = Taker(mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep)

        taker._session.is_sweep = True
        taker._session.preselected_utxos = mock_wallet_for_sweep.get_all_utxos()
        taker._session._fee_rate = 1.0
        taker._session._minimum_fee_rate_sat_vb = 1.0

        total_input = sum(u.value for u in taker._session.preselected_utxos)
        budget = 716
        taker._session.cj_amount = total_input - budget
        taker._session._sweep_tx_fee_budget = budget

        # Maker with 15 inputs (the per-maker cap): vsize = 17*68 + 3*31 + 11
        # = 1260 vB. Including the maker's 500-sat contribution, the total
        # 1216-sat mining fee implies ~0.97 sat/vB, below the resolved 1.0 floor.
        maker_offer = Offer(
            ordertype=OfferType.SW0_ABSOLUTE,
            oid=0,
            minsize=10000,
            maxsize=1_000_000_000,
            txfee=500,
            cjfee=0,
            counterparty="J597qgx3bTJBCAP7",
        )
        maker_session = MakerSession(nick="J597qgx3bTJBCAP7", offer=maker_offer)
        maker_session.pubkey = "c143f23bdecb05a9" + "00" * 24
        maker_session.responded_fill = True
        maker_session.responded_auth = True
        maker_session.utxos = [
            {
                "txid": f"{i:064x}",
                "vout": 0,
                "value": 30_000,
                "address": "bcrt1qmaker",
            }
            for i in range(10, 25)
        ]
        maker_session.cj_address = "bcrt1qqyqszqgpqyqszqgpqyqszqgpqyqszqgpvxat9t"
        maker_session.change_address = "bcrt1qqgpqyqszqgpqyqszqgpqyqszqgpqyqszazmwwa"
        maker_session.crypto = CryptoSession()

        taker._session.maker_sessions = {"J597qgx3bTJBCAP7": maker_session}

        result = await taker._session._phase_build_tx(
            destination="bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu",
            mixdepth=3,
        )

        assert result is False

    @pytest.mark.asyncio
    async def test_sweep_uses_maker_contribution_and_reported_relay_floor(
        self, mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep
    ):
        """The sweep guard must use the complete fee and resolved policy floor."""
        taker = Taker(mock_wallet_for_sweep, mock_backend_for_sweep, taker_config_for_sweep)

        taker._session.is_sweep = True
        taker._session.preselected_utxos = mock_wallet_for_sweep.get_all_utxos()
        taker._session._fee_rate = 1.0
        taker._session._minimum_fee_rate_sat_vb = 0.9

        total_input = sum(u.value for u in taker._session.preselected_utxos)
        budget = 716
        taker._session.cj_amount = total_input - budget
        taker._session._sweep_tx_fee_budget = budget

        nick, maker_session = self._make_single_utxo_maker_session()
        maker_session.utxos = [
            {
                "txid": f"{i:064x}",
                "vout": 0,
                "value": 30_000,
                "address": "bcrt1qmaker",
            }
            for i in range(10, 25)
        ]
        taker._session.maker_sessions = {nick: maker_session}

        # Complete fee is 716 taker + 500 maker = 1216 sats over ~1260 vB,
        # or ~0.97 sat/vB. This clears the resolved 0.9 sat/vB floor even
        # though the taker's budget alone does not.
        result = await taker._session._phase_build_tx(
            destination="bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu",
            mixdepth=3,
        )

        assert result is True


@pytest.mark.asyncio
async def test_build_tx_uses_equalized_fee_plan_and_logs_target(
    mock_wallet, mock_backend, mock_config
) -> None:
    mock_config.equalize_cj_fees = True
    mock_config.round_up_cj_fees = False
    taker = Taker(mock_wallet, mock_backend, mock_config)
    session = taker._session
    session.cj_amount = 100_000
    session.preselected_utxos = [make_utxo(value=1_000_000)]
    session.reserved_inputs = {
        (session.preselected_utxos[0].txid, session.preselected_utxos[0].vout)
    }
    session._fee_rate = 1.0

    offers = [
        Offer(
            counterparty="J5relative",
            oid=0,
            ordertype=OfferType.SW0_RELATIVE,
            minsize=10_000,
            maxsize=1_000_000,
            txfee=0,
            cjfee="0.001",
        ),
        Offer(
            counterparty="J5absolute",
            oid=0,
            ordertype=OfferType.SW0_ABSOLUTE,
            minsize=10_000,
            maxsize=1_000_000,
            txfee=0,
            cjfee=500,
        ),
    ]
    session.maker_sessions = {}
    for index, offer in enumerate(offers, start=1):
        maker = MakerSession(nick=offer.counterparty, offer=offer)
        maker.utxos = [
            {
                "txid": f"{index:064x}",
                "vout": 0,
                "value": 300_000,
                "address": "bcrt1qmaker",
            }
        ]
        maker.cj_address = "bcrt1qqyqszqgpqyqszqgpqyqszqgpqyqszqgpvxat9t"
        maker.change_address = "bcrt1qqgpqyqszqgpqyqszqgpqyqszqgpqyqszazmwwa"
        session.maker_sessions[offer.counterparty] = maker

    records: list[str] = []
    handler_id = logger.add(lambda message: records.append(message.record["message"]), level="INFO")
    mock_wallet.get_new_internal_address.return_value = (
        "bcrt1qqgpqyqszqgpqyqszqgpqyqszqgpqyqszazmwwa"
    )
    try:
        with patch(
            "taker.coinjoin_session.build_coinjoin_tx",
            wraps=build_coinjoin_tx,
        ) as build_tx:
            result = await session._phase_build_tx(
                destination="bcrt1qqvpsxqcrqvpsxqcrqvpsxqcrqvpsxqcruj60yu",
                mixdepth=0,
            )
    finally:
        logger.remove(handler_id)

    assert result is True
    maker_data = build_tx.call_args.kwargs["maker_data"]
    assert maker_data["J5relative"]["cjfee"] == 500
    assert maker_data["J5absolute"]["cjfee"] == 500
    assert any(
        "Equalizing CoinJoin fees at 500 sats per maker; 1/2 maker payments increased" in record
        for record in records
    )


@pytest.mark.asyncio
async def test_blacklist_rejection_doesnt_ignore_maker(
    mock_wallet, mock_backend, mock_config, tmp_path
):
    """Test that makers aren't permanently ignored when they reject a blacklisted commitment.

    When a maker rejects a taker's commitment because it's blacklisted, the taker should
    retry with a different commitment (different NUMS index or UTXO), not permanently
    ignore the maker. The maker might accept a different commitment.
    """
    from taker.orderbook import OrderbookManager

    taker = Taker(mock_wallet, mock_backend, mock_config)
    taker.orderbook_manager = OrderbookManager(
        data_dir=tmp_path,  # Use tmp_path to avoid conflicts with other tests
        max_cj_fee=mock_config.max_cj_fee,
        bondless_makers_allowance=mock_config.bondless_makers_allowance,
        bondless_require_zero_fee=mock_config.bondless_makers_allowance_require_zero_fee,
    )

    # Simulate a blacklist error from a maker
    maker_nick = "J5TestMaker"
    blacklist_result = PhaseResult(
        success=False,
        failed_makers=[maker_nick],
        blacklist_error=True,
        needs_replacement=False,
    )

    # Before processing the result, maker should not be ignored
    assert maker_nick not in taker.orderbook_manager.ignored_makers

    # Process the blacklist rejection (simulating the logic in do_coinjoin)
    if blacklist_result.blacklist_error:
        # Don't add makers to ignored list when commitment is blacklisted
        pass
    elif blacklist_result.failed_makers:
        # Add failed makers to ignore list for non-blacklist failures
        for failed_nick in blacklist_result.failed_makers:
            taker.orderbook_manager.add_ignored_maker(failed_nick)

    # After processing blacklist error, maker should still NOT be ignored
    assert maker_nick not in taker.orderbook_manager.ignored_makers

    # Now test that non-blacklist failures DO ignore the maker
    non_blacklist_result = PhaseResult(
        success=False,
        failed_makers=[maker_nick],
        blacklist_error=False,
        needs_replacement=True,
    )

    if non_blacklist_result.blacklist_error:
        pass
    elif non_blacklist_result.failed_makers:
        for failed_nick in non_blacklist_result.failed_makers:
            taker.orderbook_manager.add_ignored_maker(failed_nick)

    # Now maker should be ignored for non-blacklist failures
    assert maker_nick in taker.orderbook_manager.ignored_makers


@pytest.mark.asyncio
async def test_podle_skips_blacklisted_commitments(mock_wallet, tmp_path):
    """PoDLEManager must skip commitments present in the local blacklist,
    even on a fresh install where used_commitments is empty.
    """
    from jmcore.commitment_blacklist import set_blacklist_path
    from jmcore.podle import generate_podle

    from taker.podle_manager import PoDLEManager

    # Isolate the global blacklist to this test's tmp dir
    blacklist_path = tmp_path / "commitmentlist"
    set_blacklist_path(blacklist_path=blacklist_path)

    utxos = [make_utxo(txid_char="a", address="bcrt1qtest1")]
    priv = b"\x01" * 32

    # Pre-compute the index-0 commitment and add it to the blacklist so the
    # manager is forced to use index 1.
    utxo_str = f"{utxos[0].txid}:{utxos[0].vout}"
    blacklisted_hex = generate_podle(priv, utxo_str, 0).commitment.hex()

    from jmcore.commitment_blacklist import add_commitment

    assert add_commitment(blacklisted_hex) is True

    manager = PoDLEManager(data_dir=tmp_path)
    commitment = manager.generate_fresh_commitment(
        wallet_utxos=utxos,
        cj_amount=10_000_000,
        private_key_getter=lambda _addr: priv,
        min_confirmations=1,
        min_percent=20,
        max_retries=3,
    )

    assert commitment is not None
    # The manager must have moved past the blacklisted index 0.
    assert commitment.commitment.index >= 1
    # Blacklisted commitment must also be marked as used so we don't retry it.
    assert blacklisted_hex in manager.used_commitments

    # Reset global blacklist for other tests.
    set_blacklist_path(blacklist_path=None, data_dir=None)


@pytest.mark.asyncio
async def test_expand_preselected_utxos_same_mixdepth(
    mock_wallet, mock_backend, mock_config, tmp_path
):
    """_expand_preselected_utxos_same_mixdepth must add an eligible UTXO from
    the same mixdepth that is not already in preselected_utxos.
    """
    mock_config.data_dir = tmp_path
    taker = Taker(mock_wallet, mock_backend, mock_config)
    taker._session.cj_amount = 10_000_000

    already = make_utxo(txid_char="a", address="bcrt1qtest1")
    candidate = make_utxo(
        txid_char="b",
        vout=1,
        value=30_000_000,
        address="bcrt1qtest2",
        path="m/84'/1'/0'/0/1",
    )

    taker._session.preselected_utxos = [already]
    # Return both; only the non-preselected one should be added.
    mock_wallet.get_all_utxos = Mock(return_value=[already, candidate])
    mock_wallet.reserve_coinjoin_inputs = Mock(return_value=True)

    added = taker._session._expand_preselected_utxos_same_mixdepth(mixdepth=0)

    assert added == 1
    assert len(taker._session.preselected_utxos) == 2
    assert (candidate.txid, candidate.vout) in {
        (u.txid, u.vout) for u in taker._session.preselected_utxos
    }
    mock_wallet.reserve_coinjoin_inputs.assert_called_once_with(
        {(candidate.txid, candidate.vout)},
        ttl=taker._session.input_lock_ttl_sec(),
        owner=taker._session.input_lock_owner,
    )
    assert (candidate.txid, candidate.vout) in taker._session.reserved_inputs

    # A second call with no new eligible UTXOs must add nothing and not fail.
    mock_wallet.get_all_utxos = Mock(return_value=[already, candidate])
    added_again = taker._session._expand_preselected_utxos_same_mixdepth(mixdepth=0)
    assert added_again == 0
    assert len(taker._session.preselected_utxos) == 2


@pytest.mark.asyncio
async def test_remote_blacklist_reports_are_persisted(tmp_path):
    """Commitments reported as blacklisted by remote makers must be persisted
    to the local blacklist so we don't retry them on future sessions (or
    across a fresh install of the taker).
    """
    from jmcore.commitment_blacklist import (
        add_commitment,
        check_commitment,
        set_blacklist_path,
    )

    blacklist_path = tmp_path / "commitmentlist"
    set_blacklist_path(blacklist_path=blacklist_path)

    commitment_hex = "de" * 32

    # Initially allowed (blacklist is empty).
    assert check_commitment(commitment_hex) is True

    # Persist a remote-reported blacklist hit and verify the global blacklist
    # now rejects it on disk as well.
    assert add_commitment(commitment_hex) is True
    assert blacklist_path.exists()
    contents = blacklist_path.read_text()
    assert commitment_hex in contents

    # A second call returns False (already present) but is still safe.
    assert add_commitment(commitment_hex) is False
    assert check_commitment(commitment_hex) is False

    # Reset global blacklist for other tests.
    set_blacklist_path(blacklist_path=None, data_dir=None)


def test_phase_result_supports_blacklist_makers():
    """PhaseResult must carry a blacklist_makers list so do_coinjoin can
    classify minority vs majority blacklist rejections.
    """
    default = PhaseResult(success=False)
    assert default.blacklist_makers == []

    explicit = PhaseResult(
        success=False,
        failed_makers=["J5A", "J5B"],
        blacklist_error=True,
        blacklist_makers=["J5B"],
    )
    assert explicit.blacklist_makers == ["J5B"]
    assert explicit.blacklist_error is True


def test_drop_neutrino_incompatible_sessions_keeps_unknowns(mock_wallet, mock_backend, mock_config):
    """_drop_neutrino_incompatible_sessions removes only peers whose handshake
    explicitly lacks neutrino_compat. Peers with no direct handshake yet and
    peers that sent an empty features dict (legacy / unknown support) must be
    left in place so the existing _phase_auth check can revalidate them.
    """
    taker = Taker(mock_wallet, mock_backend, mock_config)

    # Three makers:
    #   - J5A: direct-handshake peer advertising neutrino_compat -> keep
    #   - J5B: direct-handshake peer explicitly not advertising it -> drop
    #   - J5C: no direct connection yet -> keep (unknown support)
    def offer(nick: str) -> Offer:
        return Offer(
            counterparty=nick,
            oid=0,
            ordertype=OfferType.SW0_RELATIVE.value,
            minsize=100_000,
            maxsize=10_000_000,
            txfee=1000,
            cjfee="0.001",
        )

    taker._session.maker_sessions = {
        "J5A": MakerSession(nick="J5A", offer=offer("J5A"), supports_neutrino_compat=False),
        "J5B": MakerSession(nick="J5B", offer=offer("J5B"), supports_neutrino_compat=False),
        "J5C": MakerSession(nick="J5C", offer=offer("J5C"), supports_neutrino_compat=False),
    }

    peer_a = Mock()
    peer_a.supports_feature.return_value = True
    peer_b = Mock()
    peer_b.supports_feature.return_value = False
    # J5C has no entry in _peer_connections on purpose.
    taker.directory_client._peer_connections = {"J5A": peer_a, "J5B": peer_b}

    dropped = taker._session._drop_neutrino_incompatible_sessions()

    assert dropped == ["J5B"]
    assert set(taker._session.maker_sessions.keys()) == {"J5A", "J5C"}


def test_drop_neutrino_incompatible_sessions_noop_when_all_compatible(
    mock_wallet, mock_backend, mock_config
):
    """If no peer explicitly lacks neutrino_compat, the session is untouched.

    Unknown status (None) must not be treated as incompatible, since many
    legacy / reference makers handshake with an empty features field but
    still support the feature in practice.
    """
    taker = Taker(mock_wallet, mock_backend, mock_config)

    def offer(nick: str) -> Offer:
        return Offer(
            counterparty=nick,
            oid=0,
            ordertype=OfferType.SW0_RELATIVE.value,
            minsize=100_000,
            maxsize=10_000_000,
            txfee=1000,
            cjfee="0.001",
        )

    taker._session.maker_sessions = {
        "J5A": MakerSession(nick="J5A", offer=offer("J5A"), supports_neutrino_compat=False),
        "J5B": MakerSession(nick="J5B", offer=offer("J5B"), supports_neutrino_compat=False),
    }

    peer_a = Mock()
    peer_a.supports_feature.return_value = True  # known-compatible
    peer_b = Mock()
    peer_b.supports_feature.return_value = None  # unknown -> keep
    taker.directory_client._peer_connections = {"J5A": peer_a, "J5B": peer_b}

    assert taker._session._drop_neutrino_incompatible_sessions() == []
    assert set(taker._session.maker_sessions.keys()) == {"J5A", "J5B"}


class TestUpdatePendingTransactionNow:
    """Tests for immediate pending transaction update on coinjoin completion."""

    @pytest.fixture
    def taker_with_backend(self, mock_wallet, mock_backend, mock_config, tmp_path):
        """Create a taker with a mock backend and temp data dir."""
        mock_config.data_dir = tmp_path
        mock_backend.has_mempool_access = Mock(return_value=True)
        mock_backend.can_get_confirmations_by_txid = Mock(return_value=True)
        return Taker(mock_wallet, mock_backend, mock_config)

    @pytest.mark.asyncio
    @patch("asyncio.sleep")
    async def test_update_pending_tx_in_mempool_stays_pending(
        self, mock_sleep, taker_with_backend, tmp_path
    ):
        """A transaction visible in the mempool is not yet confirmed."""
        from jmwallet.backends.base import Transaction
        from jmwallet.history import (
            append_history_entry,
            create_taker_history_entry,
            get_pending_transactions,
            read_history,
        )

        taker = taker_with_backend
        txid = "a" * 64
        destination = "bcrt1qdest"

        # Create and append a pending history entry
        entry = create_taker_history_entry(
            maker_nicks=["J5TestMaker"],
            cj_amount=100000,
            total_maker_fees=250,
            mining_fee=500,
            destination=destination,
            change_address="bcrt1qchange1",
            source_mixdepth=0,
            selected_utxos=[("b" * 64, 0)],
            txid=txid,
            wallet_fingerprint="deadbeef",
        )
        append_history_entry(entry, data_dir=tmp_path)

        # Verify it's pending
        pending = get_pending_transactions(data_dir=tmp_path)
        assert len(pending) == 1
        assert pending[0].txid == txid

        # Mock backend to return transaction in mempool (0 confirmations)
        taker.backend.get_transaction = AsyncMock(
            return_value=Transaction(
                txid=txid,
                raw="",
                confirmations=0,
            )
        )

        # Call the update method
        await taker._update_pending_transaction_now(txid, destination)

        # The transaction remains pending until it is included in a block.
        pending = get_pending_transactions(data_dir=tmp_path)
        assert len(pending) == 1

        history = read_history(data_dir=tmp_path)
        assert len(history) == 1
        assert history[0].success is False
        assert history[0].confirmations == 0
        assert history[0].confirmed_at == ""
        assert history[0].completed_at == ""

    @pytest.mark.asyncio
    @patch("asyncio.sleep")
    async def test_update_pending_tx_with_confirmations(
        self, mock_sleep, taker_with_backend, tmp_path
    ):
        """Test that confirmation count is properly recorded."""
        from jmwallet.backends.base import Transaction
        from jmwallet.history import (
            append_history_entry,
            create_taker_history_entry,
            read_history,
        )

        taker = taker_with_backend
        txid = "c" * 64
        destination = "bcrt1qdest2"

        # Create and append a pending history entry
        entry = create_taker_history_entry(
            maker_nicks=["J5TestMaker"],
            cj_amount=200000,
            total_maker_fees=500,
            mining_fee=1000,
            destination=destination,
            change_address="bcrt1qchange2",
            source_mixdepth=1,
            selected_utxos=[("d" * 64, 1)],
            txid=txid,
            wallet_fingerprint="deadbeef",
        )
        append_history_entry(entry, data_dir=tmp_path)

        # Mock backend to return transaction with 3 confirmations
        taker.backend.get_transaction = AsyncMock(
            return_value=Transaction(
                txid=txid,
                raw="",
                confirmations=3,
            )
        )

        # Call the update method
        await taker._update_pending_transaction_now(txid, destination)

        # Verify history shows correct confirmation count
        history = read_history(data_dir=tmp_path)
        assert len(history) == 1
        assert history[0].confirmations == 3
        assert history[0].success is True

    @pytest.mark.asyncio
    async def test_update_pending_tx_without_mempool_access(
        self, mock_wallet, mock_backend, mock_config, tmp_path
    ):
        """Test behavior when backend has no mempool access (Neutrino)."""
        from jmwallet.history import (
            append_history_entry,
            create_taker_history_entry,
            get_pending_transactions,
        )

        mock_config.data_dir = tmp_path
        mock_backend.has_mempool_access = Mock(return_value=False)
        mock_backend.can_get_confirmations_by_txid = Mock(return_value=False)
        mock_backend.get_block_height = AsyncMock(return_value=100)
        # Simulate unconfirmed transaction (verify_tx_output returns False)
        mock_backend.verify_tx_output = AsyncMock(return_value=False)

        taker = Taker(mock_wallet, mock_backend, mock_config)
        txid = "e" * 64
        destination = "bcrt1qdest3"

        # Create and append a pending history entry
        entry = create_taker_history_entry(
            maker_nicks=["J5TestMaker"],
            cj_amount=50000,
            total_maker_fees=100,
            mining_fee=200,
            destination=destination,
            change_address="bcrt1qchange3",
            source_mixdepth=0,
            selected_utxos=[("f" * 64, 0)],
            txid=txid,
            wallet_fingerprint="deadbeef",
        )
        append_history_entry(entry, data_dir=tmp_path)

        # Call the update method - should not update since not confirmed
        await taker._update_pending_transaction_now(txid, destination)

        # Transaction should still be pending (Neutrino can't see mempool)
        pending = get_pending_transactions(data_dir=tmp_path)
        assert len(pending) == 1

    @pytest.mark.asyncio
    async def test_update_pending_tx_neutrino_confirmed(
        self, mock_wallet, mock_backend, mock_config, tmp_path
    ):
        """Test Neutrino backend with confirmed transaction."""
        from jmwallet.history import (
            append_history_entry,
            create_taker_history_entry,
            get_pending_transactions,
            read_history,
        )

        mock_config.data_dir = tmp_path
        mock_backend.has_mempool_access = Mock(return_value=False)
        mock_backend.can_get_confirmations_by_txid = Mock(return_value=False)
        mock_backend.get_block_height = AsyncMock(return_value=100)
        # Simulate confirmed transaction (verify_tx_output returns True)
        mock_backend.verify_tx_output = AsyncMock(return_value=True)

        taker = Taker(mock_wallet, mock_backend, mock_config)
        txid = "g" * 64
        destination = "bcrt1qdest4"

        # Create and append a pending history entry
        entry = create_taker_history_entry(
            maker_nicks=["J5TestMaker"],
            cj_amount=75000,
            total_maker_fees=150,
            mining_fee=300,
            destination=destination,
            change_address="bcrt1qchange4",
            source_mixdepth=2,
            selected_utxos=[("h" * 64, 0)],
            txid=txid,
            wallet_fingerprint="deadbeef",
            destination_vout=4,
        )
        append_history_entry(entry, data_dir=tmp_path)

        # Call the update method
        await taker._update_pending_transaction_now(txid, destination, destination_vout=4)

        # Verify transaction is no longer pending
        pending = get_pending_transactions(data_dir=tmp_path)
        assert len(pending) == 0

        # Verify history shows it as confirmed
        history = read_history(data_dir=tmp_path)
        assert len(history) == 1
        assert history[0].success is True
        assert history[0].confirmations == 1
        mock_backend.verify_tx_output.assert_awaited_once_with(
            txid=txid,
            vout=4,
            address=destination,
            start_height=100,
            include_mempool=False,
        )

    @pytest.mark.asyncio
    async def test_pending_neutrino_legacy_vout_fallback_stops_when_verified(
        self, mock_wallet, mock_backend, mock_config, tmp_path
    ):
        """Legacy entries scan plausible outputs only until the destination matches."""
        from jmwallet.history import create_taker_history_entry

        mock_config.data_dir = tmp_path
        mock_backend.can_get_confirmations_by_txid = Mock(return_value=False)
        mock_backend.get_block_height = AsyncMock(return_value=100)
        mock_backend.verify_tx_output = AsyncMock(side_effect=[False, False, True])
        taker = Taker(mock_wallet, mock_backend, mock_config)
        entry = create_taker_history_entry(
            maker_nicks=["J5maker1", "J5maker2"],
            cj_amount=75_000,
            total_maker_fees=150,
            mining_fee=300,
            destination="bcrt1qdest5",
            change_address="bcrt1qchange5",
            source_mixdepth=2,
            selected_utxos=[("i" * 64, 0)],
            txid="j" * 64,
        )

        await taker._check_pending_without_mempool(entry)

        assert [call.kwargs["vout"] for call in mock_backend.verify_tx_output.await_args_list] == [
            0,
            1,
            2,
        ]

    @pytest.mark.asyncio
    async def test_pending_neutrino_uses_stored_destination_vout(
        self, mock_wallet, mock_backend, mock_config, tmp_path
    ):
        """A pending row verifies its stored shuffled destination output index."""
        from jmwallet.history import create_taker_history_entry

        mock_config.data_dir = tmp_path
        mock_backend.get_block_height = AsyncMock(return_value=100)
        mock_backend.verify_tx_output = AsyncMock(return_value=True)
        taker = Taker(mock_wallet, mock_backend, mock_config)
        entry = create_taker_history_entry(
            maker_nicks=["J5maker1"],
            cj_amount=75_000,
            total_maker_fees=150,
            mining_fee=300,
            destination="bcrt1qdest6",
            change_address="bcrt1qchange6",
            source_mixdepth=2,
            selected_utxos=[("k" * 64, 0)],
            txid="l" * 64,
            destination_vout=3,
        )

        await taker._check_pending_without_mempool(entry)

        mock_backend.verify_tx_output.assert_awaited_once_with(
            txid="l" * 64,
            vout=3,
            address="bcrt1qdest6",
            start_height=100,
            include_mempool=False,
        )


class TestPendingTransactionMonitoring:
    """Regression tests for bounded CoinJoin confirmation monitoring."""

    @staticmethod
    def _append_aged_pending_entry(
        tmp_path, *, txid: str, age_hours: float, destination: str = "bcrt1qdestmonitor"
    ) -> None:
        from jmwallet.history import append_history_entry, create_taker_history_entry

        entry = create_taker_history_entry(
            maker_nicks=["J5TestMaker"],
            cj_amount=100_000,
            total_maker_fees=250,
            mining_fee=500,
            destination=destination,
            change_address="bcrt1qchangemonitor",
            source_mixdepth=0,
            selected_utxos=[("a" * 64, 0)],
            txid=txid,
            wallet_fingerprint="deadbeef",
            destination_vout=2,
        )
        entry.timestamp = (datetime.now() - timedelta(hours=age_hours)).isoformat()
        append_history_entry(entry, data_dir=tmp_path)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("age_hours", "monitoring_hours", "initial_confirmations"),
        [(23, 24, None), (23, 24, 0), (48, 72, 0)],
    )
    async def test_core_monitor_keeps_pre_deadline_transactions_pending(
        self,
        mock_wallet,
        mock_backend,
        mock_config,
        tmp_path,
        age_hours: int,
        monitoring_hours: int,
        initial_confirmations: int | None,
    ) -> None:
        """Missing and zero-confirmation transactions remain pending before the deadline."""
        from jmwallet.history import get_pending_transactions, read_history

        mock_config.data_dir = tmp_path
        mock_config.pending_tx_abandon_hours = monitoring_hours
        taker = Taker(mock_wallet, mock_backend, mock_config)
        txid = "b" * 64
        self._append_aged_pending_entry(tmp_path, txid=txid, age_hours=age_hours)
        initial_transaction = (
            None
            if initial_confirmations is None
            else Transaction(txid=txid, raw="", confirmations=initial_confirmations)
        )
        mock_backend.get_transaction = AsyncMock(return_value=initial_transaction)

        await taker._check_pending_with_mempool(read_history(data_dir=tmp_path)[0])

        pending = get_pending_transactions(data_dir=tmp_path, wallet_fingerprint="deadbeef")
        assert [entry.txid for entry in pending] == [txid]
        assert read_history(data_dir=tmp_path)[0].completed_at == ""

        mock_backend.get_transaction = AsyncMock(
            return_value=Transaction(txid=txid, raw="", confirmations=2)
        )
        await taker._check_pending_with_mempool(read_history(data_dir=tmp_path)[0])

        confirmed = read_history(data_dir=tmp_path)[0]
        assert confirmed.success is True
        assert confirmed.confirmations == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("age_hours", [24, 100 * 24])
    async def test_expired_core_monitor_skips_rpc_and_wallet_info_recovers(
        self, mock_wallet, mock_backend, mock_config, tmp_path, age_hours: int
    ) -> None:
        """Timed-out background monitoring does not prevent explicit recovery."""
        from jmwallet.history import (
            MONITORING_TIMEOUT_REASON_PREFIX,
            get_pending_transactions,
            read_history,
            update_all_pending_transactions,
        )

        mock_config.data_dir = tmp_path
        mock_backend.can_get_confirmations_by_txid = Mock(return_value=True)
        taker = Taker(mock_wallet, mock_backend, mock_config)
        txid = "c" * 64
        self._append_aged_pending_entry(tmp_path, txid=txid, age_hours=age_hours)

        mock_backend.get_transaction = AsyncMock()
        await taker._check_pending_with_mempool(read_history(data_dir=tmp_path)[0])

        pending = get_pending_transactions(data_dir=tmp_path, wallet_fingerprint="deadbeef")
        assert pending == []
        expired = read_history(data_dir=tmp_path)[0]
        assert expired.failure_reason.startswith(MONITORING_TIMEOUT_REASON_PREFIX)
        assert expired.completed_at
        mock_backend.get_transaction.assert_not_awaited()

        mock_backend.get_transaction = AsyncMock(
            return_value=Transaction(txid=txid, raw="", confirmations=1)
        )
        updated = await update_all_pending_transactions(
            mock_backend,
            data_dir=tmp_path,
            wallet_fingerprint="deadbeef",
        )

        confirmed = read_history(data_dir=tmp_path)[0]
        assert updated == 1
        assert confirmed.success is True
        assert confirmed.confirmations == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("age_hours", [24, 100 * 24])
    async def test_expired_neutrino_monitor_skips_verification(
        self, mock_wallet, mock_backend, mock_config, tmp_path, age_hours: int
    ) -> None:
        """Timed-out Neutrino rows do not start a block-height or output lookup."""
        from jmwallet.history import get_pending_transactions, read_history

        mock_config.data_dir = tmp_path
        mock_backend.get_block_height = AsyncMock(return_value=840_000)
        mock_backend.verify_tx_output = AsyncMock(return_value=True)
        taker = Taker(mock_wallet, mock_backend, mock_config)
        txid = "d" * 64
        self._append_aged_pending_entry(tmp_path, txid=txid, age_hours=age_hours)

        await taker._check_pending_without_mempool(read_history(data_dir=tmp_path)[0])

        assert get_pending_transactions(data_dir=tmp_path, wallet_fingerprint="deadbeef") == []
        mock_backend.get_block_height.assert_not_awaited()
        mock_backend.verify_tx_output.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_background_monitor_ignores_completed_failed_rows(
        self, mock_wallet, mock_backend, mock_config, tmp_path
    ) -> None:
        """The background loop never rechecks completed failed history rows."""
        from jmwallet.history import abandon_transaction, get_pending_transactions

        mock_config.data_dir = tmp_path
        mock_backend.can_get_confirmations_by_txid = Mock(return_value=True)
        taker = Taker(mock_wallet, mock_backend, mock_config)
        txid = "e" * 64
        self._append_aged_pending_entry(tmp_path, txid=txid, age_hours=1)
        assert abandon_transaction(
            txid=txid,
            reason="Transaction was not visible",
            data_dir=tmp_path,
            wallet_fingerprint="deadbeef",
        )
        assert get_pending_transactions(data_dir=tmp_path, wallet_fingerprint="deadbeef") == []

        sleep_count = 0

        async def sleep_until_second_iteration(_seconds: float) -> None:
            nonlocal sleep_count
            sleep_count += 1
            if sleep_count == 2:
                taker.running = False

        mock_backend.get_transaction = AsyncMock()
        taker.running = True
        with patch(
            "taker.monitoring.asyncio.sleep", side_effect=sleep_until_second_iteration
        ) as sleep:
            await taker._monitor_pending_transactions()

        assert sleep.await_count == 2
        mock_backend.get_transaction.assert_not_awaited()


class TestHistoryMiningFeeRecording:
    """Regression tests for correct mining fee recording in taker history.

    The taker must record actual_mining_fee (total_inputs - total_outputs) from the
    signed transaction, NOT tx_metadata["fee"] which is just the estimated fee used
    during transaction construction. These values differ in sweep mode (residual goes
    to miners) and can differ in normal mode (signature size variance).
    """

    def test_sweep_actual_mining_fee_exceeds_estimate(self, tmp_path) -> None:
        """Verify that actual mining fee (not estimated) is recorded for sweeps.

        In sweep mode, the taker has no change output. The equation is:
          taker_input = cj_amount + maker_fees + estimated_tx_fee + residual
        where residual goes to miners. The actual_mining_fee = estimated_tx_fee + residual.

        Previously, tx_metadata["fee"] (= estimated_tx_fee only) was used, causing
        the recorded mining fee to be too low and net_fee to only reflect maker fees.
        """
        from jmwallet.history import (
            append_history_entry,
            create_taker_history_entry,
            read_history,
            update_taker_awaiting_transaction_broadcast,
        )

        maker_fees = 6
        # Simulate: taker_input=94478, cj_amount=94157, actual_mining_fee=315
        # The estimated tx_fee might have been different (e.g., 300), but the actual
        # mining fee from the signed transaction is 315 (includes residual).
        actual_mining_fee = 315

        # Phase 1: Create the initial "Awaiting transaction" entry (mining_fee=0)
        entry = create_taker_history_entry(
            maker_nicks=["J5maker1", "J5maker2", "J5maker3"],
            cj_amount=94_157,
            total_maker_fees=maker_fees,
            mining_fee=0,  # Unknown before broadcast
            destination="bcrt1qsweepdest123456",
            change_address="",  # Sweep: no change output
            source_mixdepth=0,
            selected_utxos=[("a" * 64, 0)],
            txid="",
            failure_reason="Awaiting transaction",
            wallet_fingerprint="deadbeef",
        )
        append_history_entry(entry, data_dir=tmp_path)

        # Verify initial state: net_fee only reflects maker fees (bug behavior)
        history = read_history(data_dir=tmp_path)
        assert history[0].mining_fee_paid == 0
        assert history[0].net_fee == -(maker_fees + 0)  # -6, missing mining fee

        # Phase 2: Update with ACTUAL mining fee after broadcast
        # This is what taker.py now does: passes actual_mining_fee, not tx_metadata["fee"]
        updated = update_taker_awaiting_transaction_broadcast(
            destination_address="bcrt1qsweepdest123456",
            change_address="",
            txid="7d374988a00caf0c41d02fdd925c1a65023cf5676ecc3cedbcbfb6fa42999511",
            mining_fee=actual_mining_fee,
            data_dir=tmp_path,
        )
        assert updated is True

        # Verify: mining fee and net_fee correctly reflect the full cost
        history = read_history(data_dir=tmp_path)
        assert len(history) == 1
        assert history[0].mining_fee_paid == 315
        assert history[0].net_fee == -(maker_fees + actual_mining_fee)  # -(6 + 315) = -321
        assert history[0].total_maker_fees_paid == maker_fees

    def test_normal_mode_mining_fee_recorded(self, tmp_path) -> None:
        """Verify mining fee is correctly recorded in normal (non-sweep) mode.

        In normal mode, the taker has a change output that absorbs the difference
        between the estimated and actual fee. The actual_mining_fee from
        total_inputs - total_outputs should match what's recorded.
        """
        from jmwallet.history import (
            append_history_entry,
            create_taker_history_entry,
            read_history,
            update_taker_awaiting_transaction_broadcast,
        )

        maker_fees = 500
        actual_mining_fee = 750

        # Create pending entry
        entry = create_taker_history_entry(
            maker_nicks=["J5maker1", "J5maker2"],
            cj_amount=1_000_000,
            total_maker_fees=maker_fees,
            mining_fee=0,
            destination="bcrt1qnormaldest12345",
            change_address="bcrt1qnormalchange123",
            source_mixdepth=0,
            selected_utxos=[("b" * 64, 0), ("c" * 64, 1)],
            txid="",
            failure_reason="Awaiting transaction",
            wallet_fingerprint="deadbeef",
        )
        append_history_entry(entry, data_dir=tmp_path)

        # Update with actual mining fee
        updated = update_taker_awaiting_transaction_broadcast(
            destination_address="bcrt1qnormaldest12345",
            change_address="bcrt1qnormalchange123",
            txid="d" * 64,
            mining_fee=actual_mining_fee,
            data_dir=tmp_path,
        )
        assert updated is True

        history = read_history(data_dir=tmp_path)
        assert history[0].mining_fee_paid == actual_mining_fee
        assert history[0].net_fee == -(maker_fees + actual_mining_fee)  # -(500 + 750) = -1250


class TestTakerHistoryHardening:
    """Tests for taker against history recording failures."""

    @pytest.mark.asyncio
    async def test_collect_signatures_aborts_on_history_failure(
        self, mock_wallet, mock_backend, mock_config, sample_offer
    ):
        """Verify that _phase_collect_signatures aborts if history recording fails."""
        from jmcore.models import NetworkType
        from jmwallet.history import HistoryWriteError

        mock_config.network = NetworkType.TESTNET
        mock_config.bitcoin_network = NetworkType.REGTEST
        taker = Taker(mock_wallet, mock_backend, mock_config)

        nick = "J5maker1"
        session = MakerSession(nick=nick, offer=sample_offer)
        session.crypto = AsyncMock()
        session.utxos = [{"txid": "a" * 64, "vout": 0, "value": 1_000_000}]
        taker._session.maker_sessions = {nick: session}

        taker._session.unsigned_tx = serialize_transaction(
            2,
            [TxInput.from_hex("a" * 64, 0), TxInput.from_hex("b" * 64, 0)],
            [TxOutput(value=1_999_000, script=bytes.fromhex("0014" + "11" * 20))],
            0,
        )
        taker._session.cj_amount = 500_000
        taker._session.cj_destination = "bcrt1qdest"
        taker._session.selected_utxos = [
            MagicMock(txid="b" * 64, vout=0, address="bcrt1qsrc", value=1_000_000)
        ]
        taker._session.tx_metadata = {"source_mixdepth": 0}

        taker.directory_client = AsyncMock()

        with patch(
            "taker.coinjoin_session.append_history_entry",
            side_effect=HistoryWriteError("disk full"),
        ) as mock_append:
            result = await taker._session._phase_collect_signatures()

            assert result is False
            mock_append.assert_called_once()
            history_entry = mock_append.call_args.args[0]
            assert history_entry.network == "regtest"

            for call in taker.directory_client.send_privmsg.call_args_list:
                assert call.args[1] != "tx"


@pytest.mark.asyncio
async def test_phase_fill_promotes_silent_makers_to_blacklist(
    mock_wallet, mock_backend, mock_config, tmp_path
):
    """Reference makers stay silent on blacklisted commitments.

    When at least one maker explicitly returns a "blacklist" error from
    !fill, the timed-out makers in the same attempt must be promoted to
    presumed-blacklist so that ``do_coinjoin``'s majority/minority threshold
    sees the real rejection rate. Without this promotion, a 1-explicit /
    2-silent split is mis-classified as 1/3 (minority) and the taker burns
    retries with the same dead commitment instead of rotating it.
    """
    mock_config.data_dir = tmp_path
    taker = Taker(mock_wallet, mock_backend, mock_config)

    # Avoid touching real network or blockchain calls.
    mock_backend.requires_neutrino_metadata = Mock(return_value=False)

    # Three makers in this attempt: one explicit blacklist response, two
    # timeouts (no response at all).
    def _offer(nick: str) -> Offer:
        return Offer(
            counterparty=nick,
            oid=0,
            ordertype=OfferType.SW0_RELATIVE.value,
            minsize=10_000,
            maxsize=100_000_000,
            txfee=500,
            cjfee="0.001",
        )

    taker._session.maker_sessions = {
        "J5Explicit": MakerSession(nick="J5Explicit", offer=_offer("J5Explicit")),
        "J5Silent1": MakerSession(nick="J5Silent1", offer=_offer("J5Silent1")),
        "J5Silent2": MakerSession(nick="J5Silent2", offer=_offer("J5Silent2")),
    }
    taker._session.cj_amount = 100_000
    taker._session.podle_commitment = Mock()
    taker._session.podle_commitment.to_commitment_str = Mock(return_value="bb" * 32)

    # Stub the directory client: no direct-connect attempts, send_privmsg
    # returns the channel name we ask it to use, and wait_for_responses
    # returns one explicit blacklist error and nothing for the other two.
    taker.directory_client = AsyncMock()
    taker.directory_client.prefer_direct_connections = False
    taker.directory_client._pending_connect_tasks = {}
    taker.directory_client._active_nicks = {}
    _dir_client = Mock()
    _dir_client._active_peers = {}
    taker.directory_client.clients = {"dir1": _dir_client}
    taker.directory_client.get_peer_location = Mock(return_value=None)
    taker.directory_client.get_connected_peer = Mock(return_value=None)
    taker.directory_client.get_pending_connect_task = Mock(return_value=None)
    taker.directory_client.try_direct_connect = Mock(return_value=None)
    taker.directory_client.bind_session = Mock(
        side_effect=lambda nick: ChannelBinding(
            nick=nick, channel_id="directory:dir1", peer_location=None
        )
    )

    async def _send_privmsg(nick, command, data, log_routing=False, force_channel=None):
        return force_channel

    taker.directory_client.send_privmsg = AsyncMock(side_effect=_send_privmsg)
    taker.directory_client.wait_for_responses = AsyncMock(
        return_value={
            "J5Explicit": {
                "error": True,
                "data": "Your commitment is on our blacklist; rejected.",
            },
            # J5Silent1 and J5Silent2 deliberately absent -- they timed out.
        }
    )

    # Lower minimum_makers so the result still surfaces both lists rather
    # than failing immediately for "not enough makers".
    taker.config.minimum_makers = 1

    result = await taker._session._phase_fill()

    # All three failed in this attempt.
    assert set(result.failed_makers) == {"J5Explicit", "J5Silent1", "J5Silent2"}
    # The explicit one stays in blacklist_makers, AND the two silent ones
    # are promoted because at least one explicit blacklist hit was seen.
    assert result.blacklist_error is True
    assert set(result.blacklist_makers) == {"J5Explicit", "J5Silent1", "J5Silent2"}
    # Only the makers that never answered are silent; the explicit rejection is not.
    assert set(result.silent_makers) == {"J5Silent1", "J5Silent2"}


@pytest.mark.asyncio
async def test_phase_fill_does_not_promote_silent_makers_without_blacklist_hit(
    mock_wallet, mock_backend, mock_config, tmp_path
):
    """Silent timeouts alone must NOT be classified as blacklist rejections.

    Promotion only applies when there is at least one explicit blacklist
    error in the same attempt. A pure timeout (network flake, slow maker)
    should remain a regular failure so the existing maker-replacement path
    handles it -- otherwise we'd rotate the commitment for unrelated reasons
    and waste PoDLE indices.
    """
    mock_config.data_dir = tmp_path
    taker = Taker(mock_wallet, mock_backend, mock_config)
    mock_backend.requires_neutrino_metadata = Mock(return_value=False)

    def _offer(nick: str) -> Offer:
        return Offer(
            counterparty=nick,
            oid=0,
            ordertype=OfferType.SW0_RELATIVE.value,
            minsize=10_000,
            maxsize=100_000_000,
            txfee=500,
            cjfee="0.001",
        )

    taker._session.maker_sessions = {
        "J5Silent1": MakerSession(nick="J5Silent1", offer=_offer("J5Silent1")),
        "J5Silent2": MakerSession(nick="J5Silent2", offer=_offer("J5Silent2")),
    }
    taker._session.cj_amount = 100_000
    taker._session.podle_commitment = Mock()
    taker._session.podle_commitment.to_commitment_str = Mock(return_value="bb" * 32)

    taker.directory_client = AsyncMock()
    taker.directory_client.prefer_direct_connections = False
    taker.directory_client._pending_connect_tasks = {}
    taker.directory_client._active_nicks = {}
    _dir_client2 = Mock()
    _dir_client2._active_peers = {}
    taker.directory_client.clients = {"dir1": _dir_client2}
    taker.directory_client.get_peer_location = Mock(return_value=None)
    taker.directory_client.get_connected_peer = Mock(return_value=None)
    taker.directory_client.get_pending_connect_task = Mock(return_value=None)
    taker.directory_client.try_direct_connect = Mock(return_value=None)
    taker.directory_client.bind_session = Mock(
        side_effect=lambda nick: ChannelBinding(
            nick=nick, channel_id="directory:dir1", peer_location=None
        )
    )

    async def _send_privmsg(nick, command, data, log_routing=False, force_channel=None):
        return force_channel

    taker.directory_client.send_privmsg = AsyncMock(side_effect=_send_privmsg)
    # Both makers timed out, no explicit blacklist hit anywhere.
    taker.directory_client.wait_for_responses = AsyncMock(return_value={})

    taker.config.minimum_makers = 1

    result = await taker._session._phase_fill()

    assert set(result.failed_makers) == {"J5Silent1", "J5Silent2"}
    assert set(result.silent_makers) == {"J5Silent1", "J5Silent2"}
    # No explicit blacklist hit -> blacklist_error stays False, no promotion.
    assert result.blacklist_error is False
    assert result.blacklist_makers == []


@pytest.mark.asyncio
async def test_do_coinjoin_refreshes_maker_nick_exclusion(
    mock_wallet, mock_backend, mock_config, tmp_path
):
    """Self-CoinJoin protection must work even when the maker starts after the taker.

    The Taker reads the maker nick state file at __init__ time.  If the maker
    process starts later (common in tumbler runs), the nick file did not exist
    yet and the initial exclusion set is empty.  ``do_coinjoin`` must re-read
    the file on every call so that a late-starting maker's nick is always
    excluded before peer selection begins.
    """
    from unittest.mock import patch

    from jmcore.paths import write_nick_state

    # Use a data_dir that the nick state helpers can write to.
    mock_config.data_dir = tmp_path

    taker = Taker(mock_wallet, mock_backend, mock_config)

    # At init time no maker state file exists -> exclusion set is empty.
    assert "J5LateStartMaker" not in taker.orderbook_manager.own_wallet_nicks

    # Simulate the maker starting after the taker: write the nick file now.
    write_nick_state(tmp_path, "maker", "J5LateStartMaker")

    # Attempt a coinjoin -- it will fail (empty orderbook) but we only care
    # that own_wallet_nicks was updated before any selection happens.
    with patch.object(
        taker.orderbook_manager,
        "select_makers",
        wraps=taker.orderbook_manager.select_makers,
    ) as mock_select:
        await taker.do_coinjoin(
            amount=100_000,
            destination="bcrt1qdest",
            mixdepth=0,
        )
        # The nick must be in the exclusion set by the time select_makers is
        # called (the coinjoin itself may have failed for unrelated reasons).
        assert "J5LateStartMaker" in taker.orderbook_manager.own_wallet_nicks
        if mock_select.called:
            # If selection was attempted, the nick must already be excluded.
            assert "J5LateStartMaker" in taker.orderbook_manager.own_wallet_nicks


class TestPhaseAuthMakerAuthentication:
    """_phase_auth must authenticate the maker's !ioauth: a valid btc_sig over its
    NaCl pubkey by an auth key that owns one of its declared UTXOs. Otherwise a
    malicious directory could substitute the maker's encryption key and MITM the
    channel, or a maker could authenticate with a UTXO it does not control.
    """

    @staticmethod
    async def _drive_phase_auth(
        *,
        auth_owns_utxo: bool,
        valid_btc_sig: bool,
        spk_upper: bool = False,
        declared_utxos: int = 1,
        max_maker_utxos: int = 15,
        backend_utxo: str = "ok",
        peer_error: str | None = None,
        cj_amount: int = 0,
        utxo_value: int = 1_500_000,
        utxo_list_override: str | None = None,
        cj_addr: str = "bcrt1qqyqszqgpqyqszqgpqyqszqgpqyqszqgpvxat9t",
        change_addr: str = "bcrt1qqgpqyqszqgpqyqszqgpqyqszqgpqyqszazmwwa",
        wallet_addresses: dict[str, tuple[int, int, int]] | None = None,
        wallet_utxos: dict[int, list[Any]] | None = None,
    ):
        from bitcointx.core.key import CKey
        from jmcore.bitcoin import pubkey_to_p2wpkh_script
        from jmcore.crypto import ecdsa_sign
        from jmwallet.backends.base import UTXO, UTXOVerificationResult

        from taker.coinjoin_session import CoinJoinSession

        offer = Offer(
            counterparty="J5maker",
            oid=0,
            ordertype=OfferType.SW0_RELATIVE,
            minsize=100_000,
            maxsize=10_000_000,
            txfee=0,
            cjfee="0.001",
            fidelity_bond_value=0,
        )

        taker_crypto, maker_crypto = make_crypto_pair()
        maker_nacl_pk_hex = maker_crypto.get_pubkey_hex()

        auth_key = CKey(b"\x01" * 32)
        auth_pub = bytes(auth_key.pub)
        txid, vout, value = "b" * 64, 0, 1_500_000

        # The UTXO's real scriptPubKey is owned by auth_key, or by an unrelated key.
        owner_pub = auth_pub if auth_owns_utxo else bytes(CKey(b"\x02" * 32).pub)
        stored_spk = pubkey_to_p2wpkh_script(owner_pub).hex()
        if spk_upper:
            # Neutrino peers supply the scriptPubKey hex verbatim; its case is
            # not normalized, so the auth binding must be case-insensitive.
            stored_spk = stored_spk.upper()

        # btc_sig over the maker's NaCl pubkey, by auth_key (valid) or a wrong key.
        signer = auth_key if valid_btc_sig else CKey(b"\x03" * 32)
        btc_sig = ecdsa_sign(maker_nacl_pk_hex, signer.secret_bytes)

        is_neutrino_unavailable = backend_utxo == "unavailable"
        if utxo_list_override is not None:
            utxo_list = utxo_list_override
        elif is_neutrino_unavailable:
            utxo_list = f"{txid}:{vout}:{stored_spk}:1"
        else:
            extra = ",".join(f"{i:064x}:{vout}" for i in range(declared_utxos - 1))
            utxo_list = f"{txid}:{vout}" + (f",{extra}" if extra else "")
        ioauth = f"{utxo_list} {auth_pub.hex()} {cj_addr} {change_addr} {btc_sig}"
        encrypted = maker_crypto.encrypt(ioauth)

        nick = "J5maker"
        session = MakerSession(
            nick=nick,
            offer=offer,
            pubkey=maker_nacl_pk_hex,
            supports_neutrino_compat=is_neutrino_unavailable,
            pubkey_extended=True,
        )
        object.__setattr__(session, "crypto", taker_crypto)

        with patch.object(Taker, "__init__", lambda self, *a, **k: None):
            taker = Taker.__new__(Taker)
            taker._session = CoinJoinSession()
            taker._session.attach(taker)
            taker.wallet = MagicMock()
            taker.wallet.address_cache = wallet_addresses or {}
            taker.wallet.utxo_cache = wallet_utxos or {}
            taker.backend = AsyncMock()
            taker.backend.requires_neutrino_metadata = MagicMock(
                return_value=is_neutrino_unavailable
            )
            if backend_utxo == "spent":
                taker.backend.get_utxo = AsyncMock(return_value=None)
            elif backend_utxo == "unconfirmed":
                taker.backend.get_utxo = AsyncMock(
                    return_value=UTXO(
                        txid=txid,
                        vout=vout,
                        value=value,
                        address="bcrt1qtest",
                        confirmations=0,
                        scriptpubkey=stored_spk,
                    )
                )
            elif backend_utxo == "one_confirmation":
                taker.backend.get_utxo = AsyncMock(
                    return_value=UTXO(
                        txid=txid,
                        vout=vout,
                        value=value,
                        address="bcrt1qtest",
                        confirmations=1,
                        scriptpubkey=stored_spk,
                    )
                )
            elif backend_utxo == "error":
                taker.backend.get_utxo = AsyncMock(side_effect=RuntimeError("backend down"))
            elif backend_utxo == "cancelled":
                taker.backend.get_utxo = AsyncMock(side_effect=asyncio.CancelledError)
            elif is_neutrino_unavailable:
                taker.backend.verify_utxo_with_metadata = AsyncMock(
                    return_value=UTXOVerificationResult(
                        valid=False, error="backend unavailable", conclusive=False
                    )
                )
            else:
                taker.backend.get_utxo = AsyncMock(
                    return_value=UTXO(
                        txid=txid,
                        vout=vout,
                        value=utxo_value,
                        address="bcrt1qtest",
                        confirmations=3,
                        scriptpubkey=stored_spk,
                    )
                )
            taker.config = MagicMock()
            taker.config.minimum_makers = 1
            taker.config.maker_timeout_sec = 5
            taker.config.max_maker_utxos = max_maker_utxos
            taker.config.dust_threshold = 27300
            taker.config.bitcoin_network = NetworkType.REGTEST
            taker._session.cj_amount = cj_amount

            dc = MagicMock()
            dc.send_privmsg = AsyncMock()
            dc.upgrade_channel_prefer_direct = MagicMock(side_effect=lambda n, ch: ch)
            dc.wait_for_responses = AsyncMock(
                return_value=(
                    {nick: {"error": True, "data": peer_error}}
                    if peer_error is not None
                    else {nick: {"data": encrypted}}
                )
            )
            taker.directory_client = dc

            commitment = MagicMock()
            commitment.has_neutrino_metadata.return_value = False
            commitment.to_revelation.return_value = {
                "utxo": f"{txid}:{vout}",
                "P": "00",
                "P2": "00",
                "sig": "00",
                "e": "00",
            }
            taker._session.podle_commitment = commitment
            taker._session.maker_sessions = {nick: session}

            result = await taker._session._phase_auth()
            return result, taker._session, nick

    @pytest.mark.asyncio
    async def test_accepts_authenticated_maker(self):
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True, valid_btc_sig=True
        )
        assert result.success is True
        assert nick in session_state.maker_sessions
        assert session_state.maker_sessions[nick].responded_auth is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "peer_error",
        [
            MakerError.VERIFICATION_UNAVAILABLE.value,
            MakerError.AUTHENTICATION_FAILED.value,
        ],
    )
    async def test_peer_reported_errors_remain_failed_makers(self, peer_error):
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True,
            valid_btc_sig=True,
            peer_error=peer_error,
        )

        assert result.success is False
        assert nick not in session_state.maker_sessions
        assert result.unavailable_makers == []
        assert result.failed_makers == [nick]

    @pytest.mark.asyncio
    async def test_rejects_maker_with_invalid_btc_sig(self):
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True, valid_btc_sig=False
        )
        assert result.success is False
        assert nick not in session_state.maker_sessions

    @pytest.mark.asyncio
    async def test_rejects_maker_whose_auth_pub_owns_no_declared_utxo(self):
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=False, valid_btc_sig=True
        )
        assert result.success is False
        assert nick not in session_state.maker_sessions

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("wallet_addresses", "wallet_utxos"),
        [
            ({"bcrt1qtest": (1, 0, 0)}, None),
            (None, {1: [SimpleNamespace(txid="B" * 64, vout=0)]}),
        ],
    )
    async def test_rejects_maker_declaring_our_wallet_input(self, wallet_addresses, wallet_utxos):
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True,
            valid_btc_sig=True,
            wallet_addresses=wallet_addresses,
            wallet_utxos=wallet_utxos,
        )
        assert result.success is False
        assert nick not in session_state.maker_sessions
        assert result.failed_makers == [nick]

    @pytest.mark.asyncio
    async def test_accepts_authenticated_maker_with_uppercase_scriptpubkey(self):
        """The auth binding must be case-insensitive.

        Neutrino peers supply the UTXO scriptPubKey as unnormalized hex, so an
        uppercase (but otherwise correct) scriptPubKey must still authenticate.
        """
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True, valid_btc_sig=True, spk_upper=True
        )
        assert result.success is True
        assert nick in session_state.maker_sessions
        assert session_state.maker_sessions[nick].responded_auth is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("cj_addr", "change_addr"),
        [
            ("bcrt1qcj", "bcrt1qqgpqyqszqgpqyqszqgpqyqszqgpqyqszazmwwa"),
            ("bcrt1qqyqszqgpqyqszqgpqyqszqgpqyqszqgpvxat9t", "notanaddress"),
            # Valid mainnet address, wrong network for a regtest taker.
            (
                "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4",
                "bcrt1qqgpqyqszqgpqyqszqgpqyqszqgpqyqszazmwwa",
            ),
            # Mixed-case bech32 is invalid under BIP173.
            (
                "BCRT1QQYQSZQGPqyqszqgpqyqszqgpqyqszqgpvxat9t",
                "bcrt1qqgpqyqszqgpqyqszqgpqyqszqgpqyqszazmwwa",
            ),
        ],
    )
    async def test_rejects_maker_with_unusable_output_address(self, cj_addr, change_addr):
        """An !ioauth address the tx builder cannot use must fail the maker at auth.

        Otherwise the round dies later in _phase_build_tx without the maker being
        reported, and the same maker can keep burning revealed commitments.
        """
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True,
            valid_btc_sig=True,
            cj_addr=cj_addr,
            change_addr=change_addr,
        )
        assert result.success is False
        assert nick not in session_state.maker_sessions
        assert result.failed_makers == [nick]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "change_addr",
        [
            "bcrt1qqyqszqgpqyqszqgpqyqszqgpqyqszqgpvxat9t",
            "BCRT1QQYQSZQGPQYQSZQGPQYQSZQGPQYQSZQGPVXAT9T",
        ],
    )
    async def test_rejects_maker_with_change_address_equal_to_cj_address(self, change_addr):
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True,
            valid_btc_sig=True,
            cj_addr="bcrt1qqyqszqgpqyqszqgpqyqszqgpqyqszqgpvxat9t",
            change_addr=change_addr,
        )
        assert result.success is False
        assert nick not in session_state.maker_sessions
        assert result.failed_makers == [nick]

    @pytest.mark.asyncio
    async def test_accepts_maker_with_uppercase_bech32_addresses(self):
        """BIP173 allows all-uppercase addresses, and the tx builder decodes them."""
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True,
            valid_btc_sig=True,
            cj_addr="BCRT1QQYQSZQGPQYQSZQGPQYQSZQGPQYQSZQGPVXAT9T",
            change_addr="BCRT1QQGPQYQSZQGPQYQSZQGPQYQSZQGPQYQSZAZMWWA",
        )
        assert result.success is True
        assert nick in session_state.maker_sessions

    @pytest.mark.asyncio
    async def test_rejects_maker_declaring_more_inputs_than_cap(self):
        """A maker must not be able to inflate our mining fee without bound.

        The taker pays the mining fee for every input in the CoinJoin, so a
        counterparty that declares hundreds of inputs consolidates its own UTXOs
        at our expense. Such makers are dropped (and can be replaced).
        """
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True,
            valid_btc_sig=True,
            declared_utxos=16,
            max_maker_utxos=15,
        )
        assert result.success is False
        assert nick not in session_state.maker_sessions
        assert nick in result.failed_makers
        session_state.backend.get_utxo.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_accepts_maker_at_input_cap(self):
        """A maker contributing exactly the allowed number of inputs is fine.

        Honest makers running a consolidating merge algorithm legitimately add
        extra inputs, so the cap must not reject them one input early.
        """
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True,
            valid_btc_sig=True,
            declared_utxos=15,
            max_maker_utxos=15,
        )
        assert result.success is True
        assert len(session_state.maker_sessions[nick].utxos) == 15

    @pytest.mark.asyncio
    async def test_cap_can_be_disabled(self):
        """max_maker_utxos = 0 restores the unbounded (pre-cap) behaviour."""
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True,
            valid_btc_sig=True,
            declared_utxos=40,
            max_maker_utxos=0,
        )
        assert result.success is True
        assert len(session_state.maker_sessions[nick].utxos) == 40

    @pytest.mark.asyncio
    async def test_rejects_maker_with_spent_utxo(self):
        """A spent (or nonexistent) maker input makes the final tx invalid.

        Crediting the historical value (as the old fallback did) would build a
        consensus-invalid transaction and burn the round after PoDLE
        commitments were revealed; the maker must be dropped instead.
        """
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True, valid_btc_sig=True, backend_utxo="spent"
        )
        assert result.success is False
        assert nick not in session_state.maker_sessions
        assert nick in result.failed_makers

    @pytest.mark.asyncio
    async def test_rejects_maker_with_unconfirmed_utxo(self):
        """The reference taker requires confirmed maker inputs; so do we."""
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True, valid_btc_sig=True, backend_utxo="unconfirmed"
        )
        assert result.success is False
        assert nick not in session_state.maker_sessions
        assert nick in result.failed_makers

    @pytest.mark.asyncio
    async def test_accepts_maker_with_one_confirmation(self):
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True,
            valid_btc_sig=True,
            backend_utxo="one_confirmation",
        )
        assert result.success is True
        assert nick in session_state.maker_sessions

    @pytest.mark.asyncio
    async def test_marks_maker_unavailable_when_full_node_lookup_fails(self):
        """A backend error must fail closed without blaming the maker.

        Zero-crediting used to push the failure to tx-build time, where one
        bad maker aborted the whole round instead of being dropped.
        """
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True, valid_btc_sig=True, backend_utxo="error"
        )
        assert result.success is False
        assert nick not in session_state.maker_sessions
        assert nick in result.unavailable_makers
        assert nick not in result.failed_makers

    @pytest.mark.asyncio
    async def test_marks_maker_unavailable_when_neutrino_cannot_verify(self):
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True, valid_btc_sig=True, backend_utxo="unavailable"
        )

        assert result.success is False
        assert nick not in session_state.maker_sessions
        assert result.unavailable_makers == [nick]
        assert result.failed_makers == []

    @pytest.mark.asyncio
    async def test_preserves_backend_verification_cancellation(self):
        with pytest.raises(asyncio.CancelledError):
            await self._drive_phase_auth(
                auth_owns_utxo=True, valid_btc_sig=True, backend_utxo="cancelled"
            )

    @pytest.mark.asyncio
    async def test_rejects_maker_declaring_same_outpoint_twice(self):
        """Duplicate inputs make the transaction consensus-invalid."""
        txid, vout = "b" * 64, 0
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True,
            valid_btc_sig=True,
            utxo_list_override=f"{txid}:{vout},{txid}:{vout}",
        )
        assert result.success is False
        assert nick not in session_state.maker_sessions
        assert nick in result.failed_makers

    @pytest.mark.asyncio
    async def test_rejects_maker_with_insufficient_funds(self):
        """A maker whose change would be dust cannot complete the round.

        The tx builder would omit its change output and the maker would refuse
        to sign (or its change would go negative and abort the build), so the
        maker is dropped up front and can be replaced.
        """
        # inputs total 1_500_000; change = 1_500_000 - 1_500_000 + cjfee(1500) <= dust
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True,
            valid_btc_sig=True,
            cj_amount=1_500_000,
        )
        assert result.success is False
        assert nick not in session_state.maker_sessions
        assert nick in result.failed_makers

    @pytest.mark.asyncio
    async def test_accepts_maker_with_non_dust_change(self):
        """A maker covering the CJ amount with non-dust change is accepted."""
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True,
            valid_btc_sig=True,
            cj_amount=1_000_000,
        )
        assert result.success is True
        assert nick in session_state.maker_sessions

    @pytest.mark.parametrize(
        ("maker_change", "expected_success"),
        [(DUST_THRESHOLD - 1, False), (DUST_THRESHOLD, True), (DUST_THRESHOLD + 1, True)],
    )
    @pytest.mark.asyncio
    async def test_maker_change_threshold_boundary(
        self, maker_change: int, expected_success: bool
    ) -> None:
        """Authentication uses the fixed reference maker-change boundary."""
        cj_amount = 1_000_000
        cj_fee = 1000
        result, session_state, nick = await self._drive_phase_auth(
            auth_owns_utxo=True,
            valid_btc_sig=True,
            cj_amount=cj_amount,
            utxo_value=cj_amount - cj_fee + maker_change,
        )

        assert result.success is expected_success
        assert (nick in session_state.maker_sessions) is expected_success


# --- Tests for neutrino-incompatible maker replacement (auth phase) ---


def _simple_offer(nick: str) -> Offer:
    return Offer(
        counterparty=nick,
        oid=0,
        ordertype=OfferType.SW0_RELATIVE,
        minsize=100_000,
        maxsize=10_000_000,
        txfee=0,
        cjfee="0.001",
    )


class TestNeutrinoIncompatibleMakerReplacement:
    """Regression tests for a neutrino taker meeting makers that turn out not
    to advertise neutrino_compat mid-session.

    Previously _phase_auth dropped such makers without reporting them in
    ``failed_makers``, so ``needs_replacement`` stayed False and the whole
    CoinJoin failed hard instead of replacing the incompatible maker.
    """

    @staticmethod
    def _make_neutrino_taker(minimum_makers: int = 2) -> Taker:
        from taker.coinjoin_session import CoinJoinSession

        with patch.object(Taker, "__init__", lambda self, *a, **k: None):
            taker = Taker.__new__(Taker)
        taker._session = CoinJoinSession()
        taker._session.attach(taker)
        taker._session.preselected_utxos = [make_utxo(txid_char="e", value=25_000_000)]
        taker._session._fee_rate = taker._session._randomized_fee_rate = 1.0
        taker.wallet = MagicMock()
        taker.backend = AsyncMock()
        taker.backend.requires_neutrino_metadata = MagicMock(return_value=True)
        taker.config = MagicMock()
        taker.config.minimum_makers = minimum_makers
        taker.config.maker_timeout_sec = 1
        taker.config.max_fee_rate_sat_vb = 100.0

        dc = MagicMock()
        dc.send_privmsg = AsyncMock(return_value="direct")
        dc.upgrade_channel_prefer_direct = MagicMock(side_effect=lambda n, ch: ch)
        dc.wait_for_responses = AsyncMock(return_value={})
        taker.directory_client = dc

        commitment = MagicMock()
        commitment.has_neutrino_metadata.return_value = True
        commitment.to_revelation.return_value = {
            "utxo": "a" * 64 + ":0",
            "P": "00",
            "P2": "00",
            "sig": "00",
            "e": "00",
        }
        taker._session.podle_commitment = commitment
        return taker

    @pytest.mark.asyncio
    async def test_phase_auth_reports_incompatible_makers_as_failed(self):
        """Makers dropped for missing neutrino_compat must be reported in
        failed_makers so the replacement loop can ignore and replace them."""
        taker = self._make_neutrino_taker(minimum_makers=2)

        compatible = MakerSession(
            nick="J5good", offer=_simple_offer("J5good"), supports_neutrino_compat=True
        )
        incompatible = MakerSession(
            nick="J5legacy", offer=_simple_offer("J5legacy"), supports_neutrino_compat=False
        )
        taker_crypto, _ = make_crypto_pair()
        compatible.crypto = taker_crypto
        incompatible.crypto = taker_crypto
        taker._session.maker_sessions = {"J5good": compatible, "J5legacy": incompatible}

        result = await taker._session._phase_auth()

        assert result.success is False
        assert result.failed_makers == ["J5legacy"]
        assert result.needs_replacement is True
        assert result.podle_revealed is False
        # The compatible maker stays in the session for the replacement pass.
        assert set(taker._session.maker_sessions.keys()) == {"J5good"}
        # The incompatibility preflight fires before revealing the PoDLE
        # commitment or waiting for !ioauth responses.
        taker.directory_client.send_privmsg.assert_not_awaited()
        taker.directory_client.wait_for_responses.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_phase_auth_short_pool_does_not_blame_neutrino_compat(self):
        """A pool that is short for other reasons must not report a compat problem."""
        taker = self._make_neutrino_taker(minimum_makers=2)
        compatible = MakerSession(
            nick="J5good", offer=_simple_offer("J5good"), supports_neutrino_compat=True
        )
        compatible.crypto, _ = make_crypto_pair()
        taker._session.maker_sessions = {"J5good": compatible}
        records: list[str] = []
        sink = logger.add(lambda message: records.append(str(message)), level="ERROR")
        try:
            result = await taker._session._phase_auth()
        finally:
            logger.remove(sink)

        assert result.success is False
        assert result.failed_makers == []
        assert any("Not enough makers left to authenticate: 1 < 2" in r for r in records)
        assert not any("neutrino_compat" in r for r in records)

    def test_process_pubkey_response_parses_features(self):
        """The shared !pubkey processing must record neutrino_compat support."""
        from taker.coinjoin_session import CoinJoinSession

        session = CoinJoinSession()
        session.crypto_session = CryptoSession()
        maker_crypto = CryptoSession()
        mk = MakerSession(nick="J5x", offer=_simple_offer("J5x"))
        session.maker_sessions = {"J5x": mk}

        payload = f"{maker_crypto.get_pubkey_hex()} features=neutrino_compat,other signpk sig"
        assert session.process_pubkey_response("J5x", payload) is True
        assert mk.supports_neutrino_compat is True
        assert mk.responded_fill is True
        assert mk.pubkey == maker_crypto.get_pubkey_hex()
        assert mk.crypto is not None

    def test_process_pubkey_response_without_features(self):
        """Legacy makers send no features field; support flag stays False."""
        from taker.coinjoin_session import CoinJoinSession

        session = CoinJoinSession()
        session.crypto_session = CryptoSession()
        maker_crypto = CryptoSession()
        mk = MakerSession(nick="J5x", offer=_simple_offer("J5x"))
        session.maker_sessions = {"J5x": mk}

        payload = f"{maker_crypto.get_pubkey_hex()} signpk sig"
        assert session.process_pubkey_response("J5x", payload) is True
        assert mk.supports_neutrino_compat is False
        assert mk.crypto is not None

    def test_process_pubkey_response_rejects_empty_payload(self):
        from taker.coinjoin_session import CoinJoinSession

        session = CoinJoinSession()
        session.crypto_session = CryptoSession()
        mk = MakerSession(nick="J5x", offer=_simple_offer("J5x"))
        session.maker_sessions = {"J5x": mk}

        assert session.process_pubkey_response("J5x", "") is False
        assert mk.responded_fill is False

    @staticmethod
    def _prepare_fill(taker: Taker, responses: dict[str, dict[str, str]]) -> None:
        """Wire the directory client and commitment mocks for a _phase_fill run."""
        dc = taker.directory_client
        dc.prefer_direct_connections = False
        dc.get_connected_peer = MagicMock(return_value=None)
        binding = MagicMock()
        binding.channel_id = "directory:host:5222"
        binding.is_direct = False
        binding.peer_location = None
        dc.bind_session = MagicMock(return_value=binding)
        dc.send_privmsg = AsyncMock(return_value="directory:host:5222")
        dc.wait_for_responses = AsyncMock(return_value=responses)
        taker._session.podle_commitment.to_commitment_str = MagicMock(return_value="ab" * 32)

    @pytest.mark.asyncio
    async def test_phase_fill_early_drops_makers_without_neutrino_compat(self):
        """A neutrino taker drops makers whose !pubkey lacks neutrino_compat
        right after the fill phase, before wasting an !auth round trip, and
        reports them as failed so the fill replacement machinery kicks in."""
        taker = self._make_neutrino_taker(minimum_makers=2)

        good_crypto = CryptoSession()
        legacy_crypto = CryptoSession()
        self._prepare_fill(
            taker,
            {
                "J5good": {
                    "data": f"{good_crypto.get_pubkey_hex()} features=neutrino_compat signpk sig"
                },
                "J5legacy": {"data": f"{legacy_crypto.get_pubkey_hex()} signpk sig"},
            },
        )
        taker._session.maker_sessions = {
            "J5good": MakerSession(nick="J5good", offer=_simple_offer("J5good")),
            "J5legacy": MakerSession(nick="J5legacy", offer=_simple_offer("J5legacy")),
        }

        result = await taker._session._phase_fill()

        assert result.success is False
        assert result.failed_makers == ["J5legacy"]
        assert result.needs_replacement is True
        assert set(taker._session.maker_sessions.keys()) == {"J5good"}
        assert taker._session.maker_sessions["J5good"].supports_neutrino_compat is True

    @pytest.mark.asyncio
    async def test_phase_fill_keeps_legacy_makers_for_full_node_taker(self):
        """Full-node takers can verify legacy makers' UTXOs, so a missing
        features field in !pubkey must not drop the maker."""
        taker = self._make_neutrino_taker(minimum_makers=2)
        taker.backend.requires_neutrino_metadata = MagicMock(return_value=False)

        good_crypto = CryptoSession()
        legacy_crypto = CryptoSession()
        self._prepare_fill(
            taker,
            {
                "J5good": {
                    "data": f"{good_crypto.get_pubkey_hex()} features=neutrino_compat signpk sig"
                },
                "J5legacy": {"data": f"{legacy_crypto.get_pubkey_hex()} signpk sig"},
            },
        )
        taker._session.maker_sessions = {
            "J5good": MakerSession(nick="J5good", offer=_simple_offer("J5good")),
            "J5legacy": MakerSession(nick="J5legacy", offer=_simple_offer("J5legacy")),
        }

        result = await taker._session._phase_fill()

        assert result.success is True
        assert result.failed_makers == []
        assert set(taker._session.maker_sessions.keys()) == {"J5good", "J5legacy"}

    @pytest.mark.asyncio
    async def test_auth_replacement_detects_replacement_maker_features(self):
        """Replacement makers advertising neutrino_compat in their !pubkey must
        be recognized (previously the replacement mini-fill skipped the features
        field, so replacements were always re-dropped as incompatible)."""
        taker = self._make_neutrino_taker(minimum_makers=2)
        taker._session.cj_amount = 1_000_000
        taker._session.crypto_session = CryptoSession()
        taker._session.podle_commitment.to_commitment_str = MagicMock(return_value="ab" * 32)
        original_commitment = taker._session.podle_commitment
        taker.podle_manager = MagicMock()

        compatible = MakerSession(
            nick="J5good", offer=_simple_offer("J5good"), supports_neutrino_compat=True
        )
        taker_crypto, _ = make_crypto_pair()
        compatible.crypto = taker_crypto
        taker._session.maker_sessions = {"J5good": compatible}

        # First auth pass fails after dropping the incompatible maker; the
        # second (after replacement) succeeds.
        taker._session._phase_auth = AsyncMock(
            side_effect=[
                PhaseResult(success=False, failed_makers=["J5legacy"]),
                PhaseResult(success=True),
            ]
        )

        replacement_offer = _simple_offer("J5new")
        taker.orderbook_manager = MagicMock()
        taker.orderbook_manager.select_makers = MagicMock(
            return_value=({"J5new": replacement_offer}, 100)
        )

        binding = MagicMock()
        binding.channel_id = "direct"
        binding.is_direct = True
        taker.directory_client.bind_session = MagicMock(return_value=binding)

        maker_crypto = CryptoSession()
        taker.directory_client.wait_for_responses = AsyncMock(
            return_value={
                "J5new": {
                    "data": f"{maker_crypto.get_pubkey_hex()} features=neutrino_compat signpk sig"
                }
            }
        )

        ok = await taker._run_auth_with_replacements(
            required_features={"neutrino_compat"},
            get_private_key=MagicMock(),
            max_replacement_attempts=3,
        )

        assert ok is True
        # The incompatible maker was ignored and hard-excluded from re-selection.
        taker.orderbook_manager.add_ignored_maker.assert_any_call("J5legacy", persist=True)
        _, kwargs = taker.orderbook_manager.select_makers.call_args
        assert "J5legacy" in kwargs["hard_exclude_nicks"]
        assert kwargs["required_features"] == {"neutrino_compat"}
        # The replacement maker's features were parsed from its !pubkey.
        new_session = taker._session.maker_sessions["J5new"]
        assert new_session.supports_neutrino_compat is True
        assert new_session.responded_fill is True
        assert new_session.crypto is not None
        assert taker._session.podle_commitment is original_commitment
        taker.podle_manager.generate_fresh_commitment.assert_not_called()
        fill_data = taker.directory_client.send_privmsg.await_args.args[2]
        assert fill_data.endswith("ab" * 32)

    @pytest.mark.asyncio
    async def test_auth_replacement_retries_when_replacement_does_not_respond(self):
        """A replacement candidate that never answers the mini-fill must not
        hard-fail the round while replacement attempts remain; the taker picks
        another candidate and hard-excludes the silent one."""
        taker = self._make_neutrino_taker(minimum_makers=2)
        taker._session.cj_amount = 1_000_000
        taker._session.crypto_session = CryptoSession()
        taker._session.podle_commitment.to_commitment_str = MagicMock(return_value="ab" * 32)

        compatible = MakerSession(
            nick="J5good", offer=_simple_offer("J5good"), supports_neutrino_compat=True
        )
        taker_crypto, _ = make_crypto_pair()
        compatible.crypto = taker_crypto
        taker._session.maker_sessions = {"J5good": compatible}

        taker._session._phase_auth = AsyncMock(
            side_effect=[
                PhaseResult(success=False, failed_makers=["J5legacy"]),
                PhaseResult(success=True),
            ]
        )

        taker.orderbook_manager = MagicMock()
        taker.orderbook_manager.select_makers = MagicMock(
            side_effect=[
                ({"J5silent": _simple_offer("J5silent")}, 50),
                ({"J5new": _simple_offer("J5new")}, 100),
            ]
        )

        binding = MagicMock()
        binding.channel_id = "direct"
        binding.is_direct = True
        taker.directory_client.bind_session = MagicMock(return_value=binding)

        maker_crypto = CryptoSession()
        taker.directory_client.wait_for_responses = AsyncMock(
            side_effect=[
                {},  # J5silent never answers the mini-fill
                {
                    "J5new": {
                        "data": (
                            f"{maker_crypto.get_pubkey_hex()} features=neutrino_compat signpk sig"
                        )
                    }
                },
            ]
        )

        ok = await taker._run_auth_with_replacements(
            required_features={"neutrino_compat"},
            get_private_key=MagicMock(),
            max_replacement_attempts=3,
        )

        assert ok is True
        # The silent replacement was ignored and hard-excluded from the retry.
        taker.orderbook_manager.add_ignored_maker.assert_any_call("J5silent", persist=False)
        _, kwargs = taker.orderbook_manager.select_makers.call_args
        assert "J5silent" in kwargs["hard_exclude_nicks"]
        assert "J5silent" not in taker._session.maker_sessions
        assert set(taker._session.maker_sessions.keys()) == {"J5good", "J5new"}

    @pytest.mark.asyncio
    async def test_auth_replacement_fails_after_exhausting_attempts(self):
        """When every replacement candidate stays silent, the round fails only
        after the replacement budget is exhausted."""
        taker = self._make_neutrino_taker(minimum_makers=2)
        taker._session.cj_amount = 1_000_000
        taker._session.crypto_session = CryptoSession()
        taker._session.podle_commitment.to_commitment_str = MagicMock(return_value="ab" * 32)

        compatible = MakerSession(
            nick="J5good", offer=_simple_offer("J5good"), supports_neutrino_compat=True
        )
        taker_crypto, _ = make_crypto_pair()
        compatible.crypto = taker_crypto
        taker._session.maker_sessions = {"J5good": compatible}

        taker._session._phase_auth = AsyncMock(
            return_value=PhaseResult(success=False, failed_makers=["J5legacy"])
        )

        taker.orderbook_manager = MagicMock()
        taker.orderbook_manager.select_makers = MagicMock(
            side_effect=[
                ({"J5silent1OOOOOOO": _simple_offer("J5silent1OOOOOOO")}, 50),
                ({"J5silent2OOOOOOO": _simple_offer("J5silent2OOOOOOO")}, 50),
            ]
        )

        binding = MagicMock()
        binding.channel_id = "direct"
        binding.is_direct = True
        taker.directory_client.bind_session = MagicMock(return_value=binding)
        taker.directory_client.wait_for_responses = AsyncMock(return_value={})

        ok = await taker._run_auth_with_replacements(
            required_features={"neutrino_compat"},
            get_private_key=MagicMock(),
            max_replacement_attempts=2,
        )

        assert ok is False
        assert taker.state == TakerState.FAILED
        assert taker.orderbook_manager.select_makers.call_count == 2

    @pytest.mark.asyncio
    async def test_phase_auth_handles_error_response_without_decrypting(self):
        """A plaintext !error reply to !auth (e.g. 'Failed to select UTXOs')
        must be handled as a failed maker, not fed into decryption."""
        taker = self._make_neutrino_taker(minimum_makers=1)
        taker.backend.requires_neutrino_metadata = MagicMock(return_value=False)
        taker._session.podle_commitment.has_neutrino_metadata.return_value = False

        taker_crypto, _ = make_crypto_pair()
        maker = MakerSession(nick="J5err", offer=_simple_offer("J5err"), pubkey_extended=True)
        maker.crypto = taker_crypto
        taker._session.maker_sessions = {"J5err": maker}

        taker.directory_client.wait_for_responses = AsyncMock(
            return_value={"J5err": {"error": True, "data": "Failed to select UTXOs"}}
        )

        result = await taker._session._phase_auth()

        assert result.success is False
        assert result.failed_makers == ["J5err"]
        assert result.needs_replacement is True
        assert result.podle_revealed is True
        assert "J5err" not in taker._session.maker_sessions


class TestReplacementTargetRestoration:
    """Replacement runners restore the requested target before using the floor."""

    def test_session_target_resets(self):
        from taker.coinjoin_session import CoinJoinSession

        session = CoinJoinSession()
        assert session.maker_target_count == 0

        session.maker_target_count = 9
        session.reset()

        assert session.maker_target_count == 0

    @staticmethod
    def _make_taker(minimum_makers: int, target_makers: int, current_makers: int) -> Taker:
        from taker.coinjoin_session import CoinJoinSession

        with patch.object(Taker, "__init__", lambda self, *args, **kwargs: None):
            taker = Taker.__new__(Taker)
        taker._session = CoinJoinSession()
        taker._session.attach(taker)
        taker._session.cj_amount = 1_000_000
        taker._session.maker_target_count = target_makers
        taker._session.preselected_utxos = [make_utxo(value=25_000_000)]
        taker._session._fee_rate = taker._session._randomized_fee_rate = 1.0
        taker._session.maker_sessions = {
            f"J5maker{index}": MakerSession(
                nick=f"J5maker{index}", offer=_simple_offer(f"J5maker{index}")
            )
            for index in range(current_makers)
        }
        taker.config = MagicMock()
        taker.config.minimum_makers = minimum_makers
        taker.config.taker_utxo_retries = 3
        taker.config.taker_utxo_age = 1
        taker.config.taker_utxo_amtpercent = 20
        taker.config.max_fee_rate_sat_vb = 100.0
        taker.backend = MagicMock()
        taker.backend.requires_neutrino_metadata.return_value = False
        taker.directory_client = MagicMock()
        taker.directory_client.clients = {}
        taker.directory_client.prefer_direct_connections = False
        taker.orderbook_manager = MagicMock()
        taker.orderbook_manager.ignored_makers = set()
        return taker

    @staticmethod
    def _replacement_offers(*nicks: str) -> dict[str, Offer]:
        return {nick: _simple_offer(nick) for nick in nicks}

    @pytest.mark.asyncio
    async def test_fill_replaces_to_requested_target_after_floor_success(self):
        taker = self._make_taker(minimum_makers=8, target_makers=9, current_makers=8)
        selected_offers = {
            nick: session.offer for nick, session in taker._session.maker_sessions.items()
        }
        taker._session._phase_fill = AsyncMock(
            side_effect=[
                PhaseResult(success=True, failed_makers=["J5failed"]),
                PhaseResult(success=True),
            ]
        )
        taker.orderbook_manager.select_makers.return_value = (
            self._replacement_offers("J5replacement"),
            0,
        )

        notifier = MagicMock()
        notifier.notify_coinjoin_start = AsyncMock()
        with patch("taker.taker.get_notifier", return_value=notifier):
            ok = await taker._run_fill_with_replacements(
                destination="bcrt1qdest",
                selected_offers=selected_offers,
                required_features=None,
                mixdepth=0,
                get_private_key=MagicMock(),
                max_replacement_attempts=2,
            )

        assert ok is True
        assert len(taker._session.maker_sessions) == 9
        assert taker.orderbook_manager.select_makers.call_args.kwargs["n"] == 1

    @pytest.mark.asyncio
    async def test_fill_uses_partial_batches_for_remaining_target_deficit(self):
        taker = self._make_taker(minimum_makers=8, target_makers=10, current_makers=8)
        selected_offers = {
            nick: session.offer for nick, session in taker._session.maker_sessions.items()
        }
        taker._session._phase_fill = AsyncMock(
            side_effect=[
                PhaseResult(success=True),
                PhaseResult(success=True),
                PhaseResult(success=True),
            ]
        )
        taker.orderbook_manager.select_makers.side_effect = [
            (self._replacement_offers("J5replacement1"), 0),
            (self._replacement_offers("J5replacement2"), 0),
        ]

        notifier = MagicMock()
        notifier.notify_coinjoin_start = AsyncMock()
        with patch("taker.taker.get_notifier", return_value=notifier):
            ok = await taker._run_fill_with_replacements(
                destination="bcrt1qdest",
                selected_offers=selected_offers,
                required_features=None,
                mixdepth=0,
                get_private_key=MagicMock(),
                max_replacement_attempts=2,
            )

        assert ok is True
        selected_counts = [
            call.kwargs["n"] for call in taker.orderbook_manager.select_makers.call_args_list
        ]
        assert selected_counts == [2, 1]

    @pytest.mark.asyncio
    async def test_fill_falls_back_at_floor_and_fails_below_floor(self):
        floor_taker = self._make_taker(minimum_makers=8, target_makers=9, current_makers=8)
        floor_taker._session._phase_fill = AsyncMock(return_value=PhaseResult(success=True))
        floor_taker.orderbook_manager.select_makers.return_value = ({}, 0)

        notifier = MagicMock()
        notifier.notify_coinjoin_start = AsyncMock()
        with patch("taker.taker.get_notifier", return_value=notifier):
            floor_ok = await floor_taker._run_fill_with_replacements(
                destination="bcrt1qdest",
                selected_offers={},
                required_features=None,
                mixdepth=0,
                get_private_key=MagicMock(),
                max_replacement_attempts=0,
            )

        below_floor_taker = self._make_taker(minimum_makers=8, target_makers=9, current_makers=7)
        below_floor_taker._session._phase_fill = AsyncMock(
            return_value=PhaseResult(success=False, failed_makers=["J5failed"])
        )
        below_floor_taker.orderbook_manager.select_makers.return_value = ({}, 0)
        with patch("taker.taker.get_notifier", return_value=notifier):
            below_floor_ok = await below_floor_taker._run_fill_with_replacements(
                destination="bcrt1qdest",
                selected_offers={},
                required_features=None,
                mixdepth=0,
                get_private_key=MagicMock(),
                max_replacement_attempts=2,
            )

        assert floor_ok is True
        floor_taker.orderbook_manager.select_makers.assert_not_called()
        assert below_floor_ok is False
        assert below_floor_taker.state is TakerState.FAILED
        assert below_floor_taker._session.last_failure_reason is not None

    @pytest.mark.asyncio
    async def test_auth_replaces_to_requested_target_before_success(self):
        taker = self._make_taker(minimum_makers=8, target_makers=9, current_makers=8)
        taker._session._phase_auth = AsyncMock(
            side_effect=[PhaseResult(success=True), PhaseResult(success=True)]
        )
        taker.orderbook_manager.select_makers.return_value = (
            self._replacement_offers("J5replacement"),
            0,
        )

        async def mini_fill(replacement_offers, failed_nicks):
            for nick, offer in replacement_offers.items():
                taker._session.maker_sessions[nick] = MakerSession(nick=nick, offer=offer)
            return True

        taker._fill_replacement_makers = AsyncMock(side_effect=mini_fill)

        ok = await taker._run_auth_with_replacements(
            required_features=None,
            get_private_key=MagicMock(),
            max_replacement_attempts=2,
        )

        assert ok is True
        assert taker._session._phase_auth.await_count == 2
        assert taker._fill_replacement_makers.await_count == 1
        assert taker.orderbook_manager.select_makers.call_args.kwargs["n"] == 1

    @pytest.mark.asyncio
    async def test_auth_uses_partial_batches_for_remaining_target_deficit(self):
        taker = self._make_taker(minimum_makers=8, target_makers=10, current_makers=8)
        for maker_session in taker._session.maker_sessions.values():
            maker_session.responded_auth = True
        fresh_commitment = MagicMock()
        taker._session.preselected_utxos = [MagicMock()]
        taker.podle_manager = MagicMock()
        taker.podle_manager.generate_fresh_commitment.return_value = fresh_commitment
        taker._session._phase_auth = AsyncMock(
            side_effect=[
                PhaseResult(success=True, podle_revealed=True),
                PhaseResult(success=True),
            ]
        )
        taker.orderbook_manager.select_makers.side_effect = [
            (self._replacement_offers("J5replacement1"), 0),
            (self._replacement_offers("J5replacement2"), 0),
        ]

        commitments_seen_by_fill = []

        async def mini_fill(replacement_offers, failed_nicks):
            commitments_seen_by_fill.append(taker._session.podle_commitment)
            for nick, offer in replacement_offers.items():
                taker._session.maker_sessions[nick] = MakerSession(nick=nick, offer=offer)
            return True

        taker._fill_replacement_makers = AsyncMock(side_effect=mini_fill)

        ok = await taker._run_auth_with_replacements(
            required_features=None,
            get_private_key=MagicMock(),
            max_replacement_attempts=2,
        )

        assert ok is True
        selected_counts = [
            call.kwargs["n"] for call in taker.orderbook_manager.select_makers.call_args_list
        ]
        assert selected_counts == [2, 1]
        assert taker._fill_replacement_makers.await_count == 2
        assert taker._session._phase_auth.await_count == 2
        assert commitments_seen_by_fill == [fresh_commitment, fresh_commitment]
        taker.podle_manager.generate_fresh_commitment.assert_called_once()

    @pytest.mark.asyncio
    async def test_auth_falls_back_at_floor_and_fails_below_floor(self):
        floor_taker = self._make_taker(minimum_makers=8, target_makers=9, current_makers=8)
        floor_taker._session._phase_auth = AsyncMock(return_value=PhaseResult(success=True))
        floor_taker.orderbook_manager.select_makers.return_value = ({}, 0)

        floor_ok = await floor_taker._run_auth_with_replacements(
            required_features=None,
            get_private_key=MagicMock(),
            max_replacement_attempts=0,
        )

        below_floor_taker = self._make_taker(minimum_makers=8, target_makers=9, current_makers=7)
        below_floor_taker._session._phase_auth = AsyncMock(
            return_value=PhaseResult(success=False, failed_makers=["J5failed"])
        )
        below_floor_taker.orderbook_manager.select_makers.return_value = ({}, 0)

        below_floor_ok = await below_floor_taker._run_auth_with_replacements(
            required_features=None,
            get_private_key=MagicMock(),
            max_replacement_attempts=2,
        )

        assert floor_ok is True
        floor_taker.orderbook_manager.select_makers.assert_not_called()
        assert below_floor_ok is False
        assert below_floor_taker.state is TakerState.FAILED
        assert below_floor_taker._session.last_failure_reason is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "excluded_field", ["unavailable_makers", "over_budget_makers", "unroutable_makers"]
    )
    async def test_auth_hard_excludes_unavailable_maker_without_ignoring(self, excluded_field):
        taker = self._make_taker(minimum_makers=1, target_makers=2, current_makers=1)
        survivor = next(iter(taker._session.maker_sessions.values()))
        survivor.responded_auth = True
        taker._session.podle_commitment = MagicMock()
        taker._session.preselected_utxos = [MagicMock()]
        taker.podle_manager = MagicMock()
        taker.podle_manager.generate_fresh_commitment.return_value = MagicMock()
        taker._session._phase_auth = AsyncMock(
            side_effect=[
                PhaseResult(
                    success=True,
                    podle_revealed=True,
                    **{excluded_field: ["J5unavailable"]},
                ),
                PhaseResult(success=True),
            ]
        )
        taker.orderbook_manager.select_makers.return_value = (
            self._replacement_offers("J5replacement"),
            0,
        )

        async def mini_fill(replacement_offers, failed_nicks):
            for nick, offer in replacement_offers.items():
                taker._session.maker_sessions[nick] = MakerSession(nick=nick, offer=offer)
            return True

        taker._fill_replacement_makers = AsyncMock(side_effect=mini_fill)

        ok = await taker._run_auth_with_replacements(
            required_features=None,
            get_private_key=MagicMock(),
            max_replacement_attempts=1,
        )

        assert ok is True
        taker.orderbook_manager.add_ignored_maker.assert_not_called()
        assert (
            "J5unavailable"
            in taker.orderbook_manager.select_makers.call_args.kwargs["hard_exclude_nicks"]
        )
        assert "J5replacement" in taker._session.maker_sessions

    @pytest.mark.asyncio
    async def test_auth_replacement_rejects_fee_over_cap_before_rotating_commitment(self):
        taker = self._make_taker(minimum_makers=1, target_makers=2, current_makers=1)
        next(iter(taker._session.maker_sessions.values())).responded_auth = True
        taker._session.podle_commitment = MagicMock()
        taker._session._phase_auth = AsyncMock(
            return_value=PhaseResult(success=True, podle_revealed=True)
        )
        expensive = _simple_offer("J5expensive").model_copy(update={"txfee": 200_000})
        taker.orderbook_manager.select_makers.return_value = ({"J5expensive": expensive}, 0)
        taker.podle_manager = MagicMock()
        taker._fill_replacement_makers = AsyncMock()

        assert not await taker._run_auth_with_replacements(
            required_features=None,
            get_private_key=MagicMock(),
            max_replacement_attempts=2,
        )
        taker.podle_manager.generate_fresh_commitment.assert_not_called()
        taker._fill_replacement_makers.assert_not_awaited()
        taker.orderbook_manager.add_ignored_maker.assert_not_called()
        assert "wallet.max_fee_rate_sat_vb" in (taker.last_failure_reason or "")

    @pytest.mark.asyncio
    async def test_fill_replacement_rejects_fee_over_cap_before_installation(self):
        taker = self._make_taker(minimum_makers=1, target_makers=2, current_makers=1)
        taker._session._phase_fill = AsyncMock(
            return_value=PhaseResult(success=True, failed_makers=["J5gone"])
        )
        selected = {nick: session.offer for nick, session in taker._session.maker_sessions.items()}
        expensive = _simple_offer("J5expensive").model_copy(update={"txfee": 200_000})
        taker.orderbook_manager.select_makers.return_value = ({"J5expensive": expensive}, 0)
        assert not await taker._run_fill_with_replacements(
            destination="bcrt1qdest",
            selected_offers=selected,
            required_features=None,
            mixdepth=0,
            get_private_key=MagicMock(),
            max_replacement_attempts=2,
        )
        assert "J5expensive" not in taker._session.maker_sessions
        assert "J5expensive" not in selected
        taker._session._phase_fill.assert_awaited_once()

    @staticmethod
    def _fund_tight_sweep(taker: Taker) -> tuple[Offer, Offer]:
        """Fund a sweep that covers a zero-fee replacement but not a paid one.

        Returns (unaffordable, affordable) replacement offers.
        """
        session = taker._session
        taker.config.round_up_cj_fees = False
        taker.config.equalize_cj_fees = False
        session.is_sweep = True
        session._sweep_tx_fee_budget = 5_000
        current_fees = 1_000 * len(session.maker_sessions)  # _simple_offer: 0.1% of 1M
        session.preselected_utxos = [
            make_utxo(value=session.cj_amount + current_fees + session._sweep_tx_fee_budget + 500)
        ]
        return (
            _simple_offer("J5paid"),
            _simple_offer("J5free").model_copy(update={"cjfee": "0"}),
        )

    @pytest.mark.asyncio
    async def test_auth_skips_unaffordable_sweep_replacement_and_selects_again(self):
        taker = self._make_taker(minimum_makers=1, target_makers=2, current_makers=1)
        next(iter(taker._session.maker_sessions.values())).responded_auth = True
        paid, free = self._fund_tight_sweep(taker)
        taker._session.podle_commitment = MagicMock()
        taker._session.verify_own_inputs = AsyncMock(return_value=True)
        taker._session._phase_auth = AsyncMock(
            side_effect=[
                PhaseResult(success=True, podle_revealed=True, failed_makers=["J5gone"]),
                PhaseResult(success=True),
            ]
        )
        taker.orderbook_manager.select_makers.side_effect = [
            ({"J5paid": paid}, 0),
            ({"J5free": free}, 0),
        ]
        taker.podle_manager = MagicMock()

        async def mini_fill(replacement_offers, failed_nicks):
            for nick, offer in replacement_offers.items():
                taker._session.maker_sessions[nick] = MakerSession(nick=nick, offer=offer)
            return True

        taker._fill_replacement_makers = AsyncMock(side_effect=mini_fill)

        assert await taker._run_auth_with_replacements(
            required_features=None,
            get_private_key=MagicMock(),
            max_replacement_attempts=3,
        )

        assert "J5free" in taker._session.maker_sessions
        assert "J5paid" not in taker._session.maker_sessions
        second_selection = taker.orderbook_manager.select_makers.call_args_list[1]
        assert "J5paid" in second_selection.kwargs["hard_exclude_nicks"]
        # The skipped candidate was never contacted and spent no PoDLE index.
        taker._fill_replacement_makers.assert_awaited_once()
        taker.podle_manager.generate_fresh_commitment.assert_called_once()
        assert all(
            call.args != ("J5paid",)
            for call in taker.orderbook_manager.add_ignored_maker.call_args_list
        )

    @pytest.mark.asyncio
    async def test_auth_proceeds_at_floor_when_no_sweep_replacement_fits(self):
        taker = self._make_taker(minimum_makers=1, target_makers=2, current_makers=1)
        next(iter(taker._session.maker_sessions.values())).responded_auth = True
        paid, _ = self._fund_tight_sweep(taker)
        taker._session.podle_commitment = MagicMock()
        taker._session._phase_auth = AsyncMock(
            return_value=PhaseResult(success=True, podle_revealed=True)
        )
        taker.orderbook_manager.select_makers.side_effect = [
            ({f"J5paid{i}": paid.model_copy(update={"counterparty": f"J5paid{i}"})}, 0)
            for i in range(2)
        ]
        taker.podle_manager = MagicMock()
        taker._fill_replacement_makers = AsyncMock()

        assert await taker._run_auth_with_replacements(
            required_features=None,
            get_private_key=MagicMock(),
            max_replacement_attempts=2,
        )

        assert taker.state != TakerState.FAILED
        assert list(taker._session.maker_sessions) == ["J5maker0"]
        assert taker.orderbook_manager.select_makers.call_count == 2
        taker.podle_manager.generate_fresh_commitment.assert_not_called()
        taker._fill_replacement_makers.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_fill_skips_unaffordable_sweep_replacement_and_selects_again(self):
        taker = self._make_taker(minimum_makers=1, target_makers=2, current_makers=1)
        paid, free = self._fund_tight_sweep(taker)
        selected = {nick: session.offer for nick, session in taker._session.maker_sessions.items()}
        taker._session._phase_fill = AsyncMock(
            side_effect=[
                PhaseResult(success=True, failed_makers=["J5gone"]),
                PhaseResult(success=True),
            ]
        )
        taker.orderbook_manager.select_makers.side_effect = [
            ({"J5paid": paid}, 0),
            ({"J5free": free}, 0),
        ]

        notifier = MagicMock()
        notifier.notify_coinjoin_start = AsyncMock()
        with patch("taker.taker.get_notifier", return_value=notifier):
            assert await taker._run_fill_with_replacements(
                destination="bcrt1qdest",
                selected_offers=selected,
                required_features=None,
                mixdepth=0,
                get_private_key=MagicMock(),
                max_replacement_attempts=3,
            )

        assert "J5free" in taker._session.maker_sessions
        assert "J5paid" not in taker._session.maker_sessions
        assert "J5paid" not in selected
        second_selection = taker.orderbook_manager.select_makers.call_args_list[1]
        assert "J5paid" in second_selection.kwargs["hard_exclude_nicks"]
        # One fill pass for the original set and one for the affordable replacement.
        assert taker._session._phase_fill.await_count == 2

    @pytest.mark.asyncio
    async def test_auth_replacement_history_failure_never_sends_mini_fill(self):
        taker = self._make_taker(minimum_makers=1, target_makers=2, current_makers=1)
        next(iter(taker._session.maker_sessions.values())).responded_auth = True
        taker._session.preselected_utxos = [MagicMock()]
        taker._session.podle_commitment = MagicMock(name="old_commitment")
        taker._session._phase_auth = AsyncMock(
            return_value=PhaseResult(success=True, podle_revealed=True)
        )
        taker.orderbook_manager.select_makers.return_value = (
            self._replacement_offers("J5replacement"),
            0,
        )
        taker.podle_manager = MagicMock()
        taker.podle_manager.generate_fresh_commitment.side_effect = CommitmentHistoryError(
            "history save failed"
        )
        taker._fill_replacement_makers = AsyncMock()

        with pytest.raises(CommitmentHistoryError):
            await taker._run_auth_with_replacements(
                required_features=None,
                get_private_key=MagicMock(),
                max_replacement_attempts=2,
            )
        taker._fill_replacement_makers.assert_not_awaited()
        taker.podle_manager.generate_fresh_commitment.assert_called_once()

    @pytest.mark.asyncio
    async def test_auth_replacement_rotates_revealed_commitment_before_mini_fill(self):
        taker = self._make_taker(minimum_makers=1, target_makers=2, current_makers=1)
        survivor = next(iter(taker._session.maker_sessions.values()))
        survivor.responded_auth = True
        old_commitment = MagicMock(name="old_commitment")
        fresh_commitment = MagicMock(name="fresh_commitment")
        taker._session.podle_commitment = old_commitment
        taker._session.preselected_utxos = [MagicMock()]
        taker.podle_manager = MagicMock()
        taker.podle_manager.generate_fresh_commitment.return_value = fresh_commitment
        taker._session._phase_auth = AsyncMock(
            side_effect=[
                PhaseResult(
                    success=True,
                    failed_makers=["J5failed"],
                    podle_revealed=True,
                ),
                PhaseResult(success=True),
            ]
        )
        taker.orderbook_manager.select_makers.return_value = (
            self._replacement_offers("J5replacement"),
            0,
        )
        commitments_seen_by_fill = []

        async def mini_fill(replacement_offers, failed_nicks):
            commitments_seen_by_fill.append(taker._session.podle_commitment)
            for nick, offer in replacement_offers.items():
                taker._session.maker_sessions[nick] = MakerSession(nick=nick, offer=offer)
            return True

        taker._fill_replacement_makers = AsyncMock(side_effect=mini_fill)
        get_private_key = MagicMock()

        ok = await taker._run_auth_with_replacements(
            required_features=None,
            get_private_key=get_private_key,
            max_replacement_attempts=2,
        )

        assert ok is True
        assert commitments_seen_by_fill == [fresh_commitment]
        assert taker._session.podle_commitment is fresh_commitment
        taker.podle_manager.generate_fresh_commitment.assert_called_once_with(
            wallet_utxos=taker._session.preselected_utxos,
            cj_amount=taker._session.cj_amount,
            private_key_getter=get_private_key,
            min_confirmations=taker.config.taker_utxo_age,
            min_percent=taker.config.taker_utxo_amtpercent,
            max_retries=taker.config.taker_utxo_retries,
        )

    @pytest.mark.asyncio
    async def test_auth_replacement_rotates_again_for_later_disclosed_wave(self):
        taker = self._make_taker(minimum_makers=1, target_makers=2, current_makers=1)
        survivor = next(iter(taker._session.maker_sessions.values()))
        survivor.responded_auth = True
        old_commitment = MagicMock(name="old_commitment")
        first_fresh_commitment = MagicMock(name="first_fresh_commitment")
        second_fresh_commitment = MagicMock(name="second_fresh_commitment")
        taker._session.podle_commitment = old_commitment
        taker._session.preselected_utxos = [MagicMock()]
        taker.podle_manager = MagicMock()
        taker.podle_manager.generate_fresh_commitment.side_effect = [
            first_fresh_commitment,
            second_fresh_commitment,
        ]

        auth_call = 0

        async def auth_with_two_failed_waves():
            nonlocal auth_call
            auth_call += 1
            if auth_call == 1:
                return PhaseResult(
                    success=True,
                    failed_makers=["J5initial-failure"],
                    podle_revealed=True,
                )
            if auth_call == 2:
                del taker._session.maker_sessions["J5replacement1"]
                return PhaseResult(
                    success=True,
                    failed_makers=["J5replacement1"],
                    podle_revealed=True,
                )
            taker._session.maker_sessions["J5replacement2"].responded_auth = True
            return PhaseResult(success=True)

        taker._session._phase_auth = AsyncMock(side_effect=auth_with_two_failed_waves)
        taker.orderbook_manager.select_makers.side_effect = [
            (self._replacement_offers("J5replacement1"), 0),
            (self._replacement_offers("J5replacement2"), 0),
        ]
        commitments_seen_by_fill = []

        async def mini_fill(replacement_offers, failed_nicks):
            commitments_seen_by_fill.append(taker._session.podle_commitment)
            for nick, offer in replacement_offers.items():
                taker._session.maker_sessions[nick] = MakerSession(nick=nick, offer=offer)
            return True

        taker._fill_replacement_makers = AsyncMock(side_effect=mini_fill)

        ok = await taker._run_auth_with_replacements(
            required_features=None,
            get_private_key=MagicMock(),
            max_replacement_attempts=2,
        )

        assert ok is True
        assert commitments_seen_by_fill == [
            first_fresh_commitment,
            second_fresh_commitment,
        ]
        assert taker._session.podle_commitment is second_fresh_commitment
        assert taker.podle_manager.generate_fresh_commitment.call_count == 2

    @pytest.mark.asyncio
    async def test_auth_replacement_at_floor_when_fresh_commitments_exhausted(self):
        taker = self._make_taker(minimum_makers=1, target_makers=2, current_makers=1)
        survivor = next(iter(taker._session.maker_sessions.values()))
        survivor.responded_auth = True
        taker._session.podle_commitment = MagicMock()
        taker.podle_manager = MagicMock()
        taker.podle_manager.generate_fresh_commitment.return_value = None
        taker._session._phase_auth = AsyncMock(
            return_value=PhaseResult(
                success=True,
                failed_makers=["J5failed"],
                podle_revealed=True,
            )
        )
        taker.orderbook_manager.select_makers.return_value = (
            self._replacement_offers("J5replacement"),
            0,
        )
        taker._fill_replacement_makers = AsyncMock()

        ok = await taker._run_auth_with_replacements(
            required_features=None,
            get_private_key=MagicMock(),
            max_replacement_attempts=1,
        )

        assert ok is True
        taker._fill_replacement_makers.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_auth_replacement_fails_below_floor_when_fresh_commitments_exhausted(self):
        taker = self._make_taker(minimum_makers=2, target_makers=3, current_makers=1)
        survivor = next(iter(taker._session.maker_sessions.values()))
        survivor.responded_auth = True
        taker._session.podle_commitment = MagicMock()
        taker.podle_manager = MagicMock()
        taker.podle_manager.generate_fresh_commitment.return_value = None
        taker._session._phase_auth = AsyncMock(
            return_value=PhaseResult(
                success=False,
                failed_makers=["J5failed"],
                podle_revealed=True,
            )
        )
        taker.orderbook_manager.select_makers.return_value = (
            self._replacement_offers("J5replacement"),
            0,
        )
        taker._fill_replacement_makers = AsyncMock()

        ok = await taker._run_auth_with_replacements(
            required_features=None,
            get_private_key=MagicMock(),
            max_replacement_attempts=1,
        )

        assert ok is False
        assert taker.state is TakerState.FAILED
        taker._fill_replacement_makers.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_auth_replacement_before_revelation_reuses_commitment(self):
        taker = self._make_taker(minimum_makers=1, target_makers=2, current_makers=1)
        original_commitment = MagicMock(name="original_commitment")
        taker._session.podle_commitment = original_commitment
        taker.podle_manager = MagicMock()
        taker._session._phase_auth = AsyncMock(
            side_effect=[
                PhaseResult(success=False, failed_makers=["J5incompatible"]),
                PhaseResult(success=True),
            ]
        )
        taker.orderbook_manager.select_makers.return_value = (
            self._replacement_offers("J5replacement"),
            0,
        )
        commitments_seen_by_fill = []

        async def mini_fill(replacement_offers, failed_nicks):
            commitments_seen_by_fill.append(taker._session.podle_commitment)
            for nick, offer in replacement_offers.items():
                taker._session.maker_sessions[nick] = MakerSession(nick=nick, offer=offer)
            return True

        taker._fill_replacement_makers = AsyncMock(side_effect=mini_fill)

        ok = await taker._run_auth_with_replacements(
            required_features={"neutrino_compat"},
            get_private_key=MagicMock(),
            max_replacement_attempts=1,
        )

        assert ok is True
        assert commitments_seen_by_fill == [original_commitment]
        taker.podle_manager.generate_fresh_commitment.assert_not_called()

    @pytest.mark.asyncio
    async def test_majority_blacklist_rotates_before_floor_fallback(self):
        taker = self._make_taker(minimum_makers=8, target_makers=8, current_makers=8)
        selected_offers = {
            nick: session.offer for nick, session in taker._session.maker_sessions.items()
        }
        taker._session.podle_commitment = MagicMock()
        taker._session.podle_commitment.commitment.commitment.hex.return_value = "ab" * 32
        taker.podle_manager = MagicMock()
        taker.podle_manager.generate_fresh_commitment.return_value = MagicMock()
        blacklisted = list(taker._session.maker_sessions)[:4]
        taker._session._phase_fill = AsyncMock(
            side_effect=[
                PhaseResult(
                    success=True,
                    failed_makers=blacklisted,
                    blacklist_error=True,
                    blacklist_makers=blacklisted,
                ),
                PhaseResult(success=True),
            ]
        )

        notifier = MagicMock()
        notifier.notify_coinjoin_start = AsyncMock()
        with (
            patch("taker.taker.get_notifier", return_value=notifier),
            patch("jmcore.commitment_blacklist.add_commitment") as add_commitment,
        ):
            ok = await taker._run_fill_with_replacements(
                destination="bcrt1qdest",
                selected_offers=selected_offers,
                required_features=None,
                mixdepth=0,
                get_private_key=MagicMock(),
                max_replacement_attempts=0,
            )

        assert ok is True
        assert taker._session._phase_fill.await_count == 2
        taker.podle_manager.generate_fresh_commitment.assert_called_once()
        add_commitment.assert_called_once_with("ab" * 32)

    @pytest.mark.asyncio
    async def test_minority_blacklist_does_not_persist_commitment(self):
        taker = self._make_taker(minimum_makers=7, target_makers=8, current_makers=8)
        selected_offers = {
            nick: session.offer for nick, session in taker._session.maker_sessions.items()
        }
        taker._session.podle_commitment = MagicMock()
        taker._session.podle_commitment.commitment.commitment.hex.return_value = "ab" * 32
        blacklisted = [next(iter(taker._session.maker_sessions))]
        taker._session._phase_fill = AsyncMock(
            return_value=PhaseResult(
                success=True,
                failed_makers=blacklisted,
                blacklist_error=True,
                blacklist_makers=blacklisted,
            )
        )

        notifier = MagicMock()
        notifier.notify_coinjoin_start = AsyncMock()
        with (
            patch("taker.taker.get_notifier", return_value=notifier),
            patch("jmcore.commitment_blacklist.add_commitment") as add_commitment,
        ):
            ok = await taker._run_fill_with_replacements(
                destination="bcrt1qdest",
                selected_offers=selected_offers,
                required_features=None,
                mixdepth=0,
                get_private_key=MagicMock(),
                max_replacement_attempts=0,
            )

        assert ok is True
        add_commitment.assert_not_called()


class TestIncrementalPhaseTopUp:
    """Topping a session back up to the requested maker count must not re-drive
    a phase against makers that already completed it.

    A repeated !fill carries the same PoDLE commitment, which the maker refuses
    as "commitment already in use" without replying at all, and a repeated
    !auth hits a session that is no longer in PUBKEY_SENT. Either way the taker
    would drop a healthy maker and permanently add it to the ignored list.
    """

    @staticmethod
    def _make_taker(minimum_makers: int = 2) -> Taker:
        from taker.coinjoin_session import CoinJoinSession

        with patch.object(Taker, "__init__", lambda self, *a, **k: None):
            taker = Taker.__new__(Taker)
        taker._session = CoinJoinSession()
        taker._session.attach(taker)
        taker.wallet = MagicMock()
        taker.backend = AsyncMock()
        taker.backend.requires_neutrino_metadata = MagicMock(return_value=False)
        taker.config = MagicMock()
        taker.config.minimum_makers = minimum_makers
        taker.config.maker_timeout_sec = 1

        binding = MagicMock()
        binding.channel_id = "directory:host:5222"
        binding.is_direct = False
        binding.peer_location = None

        dc = MagicMock()
        dc.prefer_direct_connections = False
        dc.bind_session = MagicMock(return_value=binding)
        dc.send_privmsg = AsyncMock(return_value="directory:host:5222")
        dc.upgrade_channel_prefer_direct = MagicMock(side_effect=lambda n, ch: ch)
        dc.wait_for_responses = AsyncMock(return_value={})
        taker.directory_client = dc

        commitment = MagicMock()
        commitment.has_neutrino_metadata.return_value = True
        commitment.to_commitment_str.return_value = "ab" * 32
        commitment.to_revelation.return_value = {
            "utxo": "a" * 64 + ":0",
            "P": "00",
            "P2": "00",
            "sig": "00",
            "e": "00",
        }
        taker._session.podle_commitment = commitment
        return taker

    @staticmethod
    def _filled_maker(nick: str) -> MakerSession:
        maker = MakerSession(nick=nick, offer=_simple_offer(nick), pubkey_extended=True)
        peer = CryptoSession()
        maker.pubkey = peer.get_pubkey_hex()
        maker.crypto = CryptoSession()
        maker.crypto.setup_encryption(peer.get_pubkey_hex())
        maker.comm_channel = "directory:host:5222"
        maker.responded_fill = True
        return maker

    @pytest.mark.asyncio
    async def test_phase_fill_only_messages_makers_that_have_not_filled(self):
        taker = self._make_taker()
        established = self._filled_maker("J5filled")
        taker._session.maker_sessions = {
            "J5filled": established,
            "J5new": MakerSession(nick="J5new", offer=_simple_offer("J5new")),
        }
        taker._session.crypto_session = CryptoSession()
        replacement_crypto = CryptoSession()
        taker.directory_client.wait_for_responses = AsyncMock(
            return_value={"J5new": {"data": f"{replacement_crypto.get_pubkey_hex()} signpk sig"}}
        )

        result = await taker._session._phase_fill()

        assert result.success is True
        assert result.failed_makers == []
        assert set(taker._session.maker_sessions.keys()) == {"J5filled", "J5new"}
        assert taker._session.maker_sessions["J5filled"] is established

        filled_nicks = [
            call.args[0] for call in taker.directory_client.send_privmsg.await_args_list
        ]
        assert filled_nicks == ["J5new"]
        expected = taker.directory_client.wait_for_responses.await_args.kwargs["expected_nicks"]
        assert expected == ["J5new"]

    @pytest.mark.asyncio
    async def test_phase_fill_keeps_crypto_session_when_topping_up(self):
        """The established makers hold the taker pubkey from the first !fill, so
        rotating the crypto session would break their E2E encryption."""
        taker = self._make_taker()
        taker._session.maker_sessions = {
            "J5filled": self._filled_maker("J5filled"),
            "J5new": MakerSession(nick="J5new", offer=_simple_offer("J5new")),
        }
        taker._session.crypto_session = CryptoSession()
        original_pubkey = taker._session.crypto_session.get_pubkey_hex()
        replacement_crypto = CryptoSession()
        taker.directory_client.wait_for_responses = AsyncMock(
            return_value={"J5new": {"data": f"{replacement_crypto.get_pubkey_hex()} signpk sig"}}
        )

        await taker._session._phase_fill()

        assert taker._session.crypto_session.get_pubkey_hex() == original_pubkey

    @pytest.mark.asyncio
    async def test_phase_fill_rotates_crypto_session_for_a_fresh_round(self):
        """A commitment rotation rebuilds every maker session, and that round
        must still get a fresh taker keypair."""
        taker = self._make_taker()
        taker._session.maker_sessions = {
            "J5a": MakerSession(nick="J5a", offer=_simple_offer("J5a")),
            "J5b": MakerSession(nick="J5b", offer=_simple_offer("J5b")),
        }
        taker._session.crypto_session = CryptoSession()
        stale_pubkey = taker._session.crypto_session.get_pubkey_hex()
        taker.directory_client.wait_for_responses = AsyncMock(
            return_value={
                "J5a": {"data": f"{CryptoSession().get_pubkey_hex()} signpk sig"},
                "J5b": {"data": f"{CryptoSession().get_pubkey_hex()} signpk sig"},
            }
        )

        await taker._session._phase_fill()

        assert taker._session.crypto_session.get_pubkey_hex() != stale_pubkey

    @pytest.mark.asyncio
    async def test_phase_auth_only_messages_makers_that_have_not_authenticated(self):
        taker = self._make_taker()
        established = self._filled_maker("J5authed")
        established.responded_auth = True
        established.cj_address = "bcrt1qcj"
        established.change_address = "bcrt1qchange"
        established.utxos = [{"txid": "c" * 64, "vout": 0, "scriptpubkey": "0014" + "ab" * 20}]
        replacement = self._filled_maker("J5new")
        taker._session.maker_sessions = {"J5authed": established, "J5new": replacement}
        taker._session.crypto_session = CryptoSession()

        result = await taker._session._phase_auth()

        # J5new is the only maker sent !auth, and it does not answer, so it is
        # the only one dropped.
        assert set(taker._session.maker_sessions.keys()) == {"J5authed"}
        assert taker._session.maker_sessions["J5authed"] is established
        assert established.responded_auth is True
        assert established.utxos

        authed_nicks = [
            call.args[0] for call in taker.directory_client.send_privmsg.await_args_list
        ]
        assert authed_nicks == ["J5new"]
        expected = taker.directory_client.wait_for_responses.await_args.kwargs["expected_nicks"]
        assert expected == ["J5new"]
        assert result.failed_makers == ["J5new"]

    @pytest.mark.asyncio
    async def test_auth_replacement_fill_serializes_current_commitment(self):
        taker = self._make_taker(minimum_makers=1)
        taker._session.cj_amount = 1_000_000
        taker._session.crypto_session = CryptoSession()
        fresh_commitment = MagicMock()
        fresh_commitment.to_commitment_str.return_value = "P" + "cd" * 32
        taker._session.podle_commitment = fresh_commitment
        replacement_crypto = CryptoSession()
        taker.directory_client.wait_for_responses = AsyncMock(
            return_value={"J5new": {"data": f"{replacement_crypto.get_pubkey_hex()} signpk sig"}}
        )

        ok = await taker._fill_replacement_makers({"J5new": _simple_offer("J5new")}, set())

        assert ok is True
        fill_call = taker.directory_client.send_privmsg.await_args
        assert fill_call.args[0:2] == ("J5new", "fill")
        assert fill_call.args[2].endswith("P" + "cd" * 32)
