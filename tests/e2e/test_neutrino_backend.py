"""
End-to-end integration tests for Neutrino backend.

Tests neutrino light client backend functionality:
- Basic blockchain operations (height, transactions, fees)
- UTXO discovery and watching addresses
- Maker and taker operation with neutrino backend
- Cross-backend compatibility (descriptor_wallet + neutrino)
- Fidelity bonds with neutrino backend

Requires: docker compose --profile neutrino up -d

The neutrino backend uses BIP157/BIP158 compact block filters for
privacy-preserving SPV operation. These tests verify that the neutrino
backend works correctly with the JoinMarket wallet implementation.
"""

from __future__ import annotations

import os
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from jmcore.models import NetworkType
from jmwallet.backends.neutrino import NeutrinoBackend
from jmwallet.wallet.service import WalletService
from loguru import logger
from maker.bot import MakerBot
from maker.config import MakerConfig
from taker.config import BroadcastPolicy, TakerConfig
from taker.taker import Taker

# Mark all tests in this module as requiring Docker neutrino profile
pytestmark = pytest.mark.neutrino

# Test wallet mnemonics (same as in test_complete_system.py for consistency)
MAKER1_MNEMONIC = (
    "avoid whisper mesh corn already blur sudden fine planet chicken hover sniff"
)
MAKER2_MNEMONIC = (
    "minute faint grape plate stock mercy tent world space opera apple rocket"
)
TAKER_MNEMONIC = (
    "burden notable love elephant orbit couch message galaxy elevator exile drop toilet"
)
GENERIC_TEST_MNEMONIC = (
    "abandon abandon abandon abandon abandon abandon "
    "abandon abandon abandon abandon abandon about"
)

COINBASE_MATURITY_CONFIRMATIONS = 100


def _bitcoin_rpc_url() -> str:
    """Return Bitcoin Core RPC URL, honoring parallel-suite overrides."""
    return os.environ.get("BITCOIN_RPC_URL", "http://127.0.0.1:18443")


def _directory_port() -> int:
    """Return directory server port, honoring parallel-suite overrides."""
    return int(os.environ.get("DIRECTORY_PORT", "5222"))


def _directory_server_addr() -> str:
    """Return directory server host:port for local test clients."""
    return f"127.0.0.1:{_directory_port()}"


async def _wait_for_neutrino_ready(
    backend: NeutrinoBackend,
    timeout_seconds: float = 180.0,
    poll_interval: float = 2.0,
) -> int:
    """Wait until neutrino reports a positive block height.

    Newer neutrino-api builds can take longer to connect and start syncing,
    especially right after container start. Polling here avoids flaky skips
    in CI when tests start before the backend is actually usable.
    """
    import asyncio

    deadline = asyncio.get_running_loop().time() + timeout_seconds
    last_error: Exception | None = None

    while asyncio.get_running_loop().time() < deadline:
        try:
            height = await backend.get_block_height()
            if height > 0:
                return height
        except Exception as exc:
            last_error = exc

        await asyncio.sleep(poll_interval)

    if last_error is not None:
        pytest.fail(
            f"Neutrino did not become ready before timeout. Last error: {last_error}"
        )
        raise AssertionError("unreachable")

    pytest.fail("Neutrino did not become ready before timeout (height stayed at 0)")
    raise AssertionError("unreachable")


# ==============================================================================
# Fixtures
# ==============================================================================


@pytest_asyncio.fixture
async def neutrino_backend(
    neutrino_url: str,
    neutrino_tls_cert: str | None,
    neutrino_auth_token: str | None,
):
    """Create and verify neutrino backend connection."""
    backend = NeutrinoBackend(
        neutrino_url=neutrino_url,
        network="regtest",
        tls_cert_path=neutrino_tls_cert,
        auth_token=neutrino_auth_token,
    )

    # Verify neutrino is available and actually synced to a usable height.
    height = await _wait_for_neutrino_ready(backend)
    logger.info(f"Neutrino backend ready at height {height}")

    yield backend
    await backend.close()


@pytest_asyncio.fixture
async def neutrino_wallet(neutrino_backend):
    """Create wallet service with neutrino backend."""
    wallet = WalletService(
        mnemonic=GENERIC_TEST_MNEMONIC,
        backend=neutrino_backend,
        network=NetworkType.REGTEST,
    )
    yield wallet


# ==============================================================================
# Basic Neutrino Backend Tests
# ==============================================================================


class TestNeutrinoBasicOperations:
    """Test basic neutrino backend operations."""

    async def test_get_block_height(self, neutrino_backend):
        """Test getting block height from neutrino."""
        height = await neutrino_backend.get_block_height()
        assert height > 0, "Block height should be positive"

    async def test_get_fee_estimate(self, neutrino_backend):
        """Test getting fee estimate from neutrino."""
        fee = await neutrino_backend.estimate_fee(target_blocks=6)
        # On regtest, fee estimation may return 0 or -1
        assert fee is not None, "Fee estimate should not be None"

    async def test_get_network(self, neutrino_backend):
        """Test network identification."""
        assert neutrino_backend.network == "regtest"


class TestNeutrinoUTXOOperations:
    """Test UTXO operations with neutrino backend."""

    async def test_get_utxos_for_address(self, neutrino_backend):
        """Test getting UTXOs for a specific address."""
        # Use a known funded address from the test setup
        # This address should have received funds from the miner
        address = "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080"

        utxos = await neutrino_backend.get_utxos([address])
        # May or may not have UTXOs depending on test state
        assert isinstance(utxos, list)


class TestNeutrinoWalletIntegration:
    """Test wallet operations with neutrino backend."""

    async def test_wallet_sync(self, neutrino_wallet):
        """Test wallet synchronization with neutrino."""
        # Sync should complete without error
        await neutrino_wallet.sync()
        # Balance may be 0 if wallet hasn't received funds
        balance = await neutrino_wallet.get_total_balance()
        assert balance >= 0

    async def test_derive_addresses(self, neutrino_wallet):
        """Test address derivation works with neutrino wallet."""
        address = neutrino_wallet.get_new_address(mixdepth=0)
        assert address.startswith("bcrt1")


# ==============================================================================
# Neutrino Maker/Taker Tests
# ==============================================================================


class TestNeutrinoMaker:
    """Test maker functionality with neutrino backend."""

    async def test_maker_config_with_neutrino(self):
        """Test creating maker config for neutrino backend."""
        config = MakerConfig(
            mnemonic=MAKER1_MNEMONIC,
            network="regtest",
            directory_nodes=[f"localhost:{_directory_port()}"],
            offer_fee_percentage=0.001,
            min_coinjoin_amount=100000,
        )
        assert config.network == "regtest"

    async def test_maker_initialization(self, neutrino_backend):
        """Test maker bot initialization with neutrino."""
        config = MakerConfig(
            mnemonic=MAKER1_MNEMONIC,
            network="regtest",
            directory_nodes=[f"localhost:{_directory_port()}"],
            offer_fee_percentage=0.001,
            min_coinjoin_amount=100000,
        )

        wallet = WalletService(
            mnemonic=config.mnemonic.get_secret_value(),
            backend=neutrino_backend,
            network=NetworkType.REGTEST,
        )

        # Just verify initialization works
        bot = MakerBot(wallet=wallet, backend=neutrino_backend, config=config)
        assert bot is not None


class TestNeutrinoTaker:
    """Test taker functionality with neutrino backend."""

    async def test_taker_config_with_neutrino(self):
        """Test creating taker config for neutrino backend."""
        config = TakerConfig(
            mnemonic=TAKER_MNEMONIC,
            network="regtest",
            directory_nodes=[f"localhost:{_directory_port()}"],
            coinjoin_amount=1_000_000,
            num_makers=2,
        )
        assert config.network == "regtest"

    async def test_taker_initialization(self, neutrino_backend):
        """Test taker initialization with neutrino."""
        config = TakerConfig(
            mnemonic=TAKER_MNEMONIC,
            network="regtest",
            directory_nodes=[f"localhost:{_directory_port()}"],
            coinjoin_amount=1_000_000,
            num_makers=2,
        )

        wallet = WalletService(
            mnemonic=config.mnemonic.get_secret_value(),
            backend=neutrino_backend,
            network=NetworkType.REGTEST,
        )

        taker = Taker(wallet=wallet, backend=neutrino_backend, config=config)
        assert taker is not None


# ==============================================================================
# Cross-Backend Compatibility Tests
# ==============================================================================


class TestCrossBackendCompatibility:
    """Test that operations work identically across backends."""

    @pytest.fixture
    def bitcoin_rpc_config(self):
        """Bitcoin Core RPC configuration."""
        import os

        return {
            "rpc_url": os.environ.get("BITCOIN_RPC_URL", "http://127.0.0.1:18443"),
            "rpc_user": os.environ.get("BITCOIN_RPC_USER", "test"),
            "rpc_password": os.environ.get("BITCOIN_RPC_PASSWORD", "test"),
        }

    @pytest_asyncio.fixture
    async def bitcoin_core_backend(self, bitcoin_rpc_config):
        """Bitcoin Core backend for comparison."""
        from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend

        backend = DescriptorWalletBackend(
            rpc_url=bitcoin_rpc_config["rpc_url"],
            rpc_user=bitcoin_rpc_config["rpc_user"],
            rpc_password=bitcoin_rpc_config["rpc_password"],
        )

        try:
            await backend.get_block_height()
        except Exception as e:
            pytest.skip(f"Bitcoin Core not available: {e}")

        yield backend
        await backend.close()

    async def test_block_height_matches(self, neutrino_backend, bitcoin_core_backend):
        """Test that block height is consistent across backends."""
        neutrino_height = await neutrino_backend.get_block_height()
        core_height = await bitcoin_core_backend.get_block_height()

        # Allow for slight sync delay (neutrino may be 1-2 blocks behind)
        assert abs(neutrino_height - core_height) <= 2


# ==============================================================================
# End-to-End CoinJoin with Neutrino (requires full setup)
# ==============================================================================


class TestNeutrinoCoinJoin:
    """Full CoinJoin test with neutrino backend.

    This requires the full e2e Docker setup with neutrino profile:
    docker compose --profile neutrino up -d
    """

    @pytest.mark.slow
    async def test_coinjoin_with_neutrino_maker(
        self,
        neutrino_backend,
        fresh_docker_makers,
        tmp_path,
    ):
        """Test that a maker using neutrino can participate in CoinJoin.

        This test verifies:
        - Neutrino backend is operational
        - Docker neutrino maker (jm-maker-neutrino) is running and has offers
        - Taker can initiate CoinJoin with the neutrino-based maker
        - Complete CoinJoin transaction succeeds

        The fresh_docker_makers fixture clears both maker commitment blacklists
        and the taker's used commitments to ensure fresh PoDLE indices are available.

        Requires: docker compose --profile neutrino up -d
        """
        import asyncio

        from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend

        from tests.e2e.rpc_utils import ensure_wallet_funded, mine_blocks

        # Verify neutrino is synced
        height = await neutrino_backend.get_block_height()
        if height < 100:
            pytest.skip("Need sufficient blockchain height for coinbase maturity")

        # Check if Docker neutrino maker is running
        from tests.e2e.docker_utils import docker_inspect_running, get_container_name

        neutrino_maker_container = get_container_name("maker-neutrino")
        if not docker_inspect_running(neutrino_maker_container):
            pytest.skip(
                "Docker neutrino maker not running. Start with: "
                "docker compose --profile neutrino up -d"
            )

        # Create Bitcoin Core backend for taker
        bitcoin_backend = DescriptorWalletBackend(
            rpc_url=_bitcoin_rpc_url(),
            rpc_user="test",
            rpc_password="test",
        )

        try:
            # Verify Bitcoin Core is available
            core_height = await bitcoin_backend.get_block_height()
            logger.info(
                f"Bitcoin Core height: {core_height}, Neutrino height: {height}"
            )
        except Exception as e:
            pytest.skip(f"Bitcoin Core not available: {e}")

        # Create taker wallet with Bitcoin Core backend
        taker_wallet = WalletService(
            mnemonic=TAKER_MNEMONIC,
            backend=bitcoin_backend,
            network=NetworkType.REGTEST,
            data_dir=tmp_path,
        )
        assert taker_wallet.metadata_store is not None

        # Sync taker wallet
        logger.info("Syncing taker wallet (bitcoin core)...")
        await taker_wallet.sync()
        taker_balance = await taker_wallet.get_total_balance()
        logger.info(f"Taker balance: {taker_balance:,} sats")

        # Fund taker wallet if needed
        min_balance = 100_000_000  # 1 BTC minimum
        if taker_balance < min_balance:
            logger.info("Funding taker wallet...")
            taker_addr = taker_wallet.get_new_address(mixdepth=0)
            logger.info(f"Taker address for funding: {taker_addr}")
            funded = await ensure_wallet_funded(taker_addr, confirmations=2)
            if funded:
                await taker_wallet.sync()
                taker_balance = await taker_wallet.get_total_balance()
                logger.info(f"Taker balance after funding: {taker_balance:,} sats")

        # Verify we have enough funds
        if taker_balance < min_balance:
            await taker_wallet.close()
            await bitcoin_backend.close()
            pytest.skip(
                f"Taker needs at least {min_balance:,} sats, has {taker_balance:,} sats"
            )

        # Mine some blocks to ensure coinbase maturity
        logger.info("Mining blocks for coinbase maturity...")
        await mine_blocks(10, "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080")

        # Create taker with Bitcoin Core backend
        # Note: Uses TESTNET for protocol network (directory handshakes) but
        # wallet was created with REGTEST for bitcoin address generation
        taker_config = TakerConfig(
            mnemonic=TAKER_MNEMONIC,
            network=NetworkType.TESTNET,  # Protocol network for directory server
            bitcoin_network=NetworkType.REGTEST,  # Chain of the wallets and maker addresses
            directory_servers=[_directory_server_addr()],
            allow_clearnet_connections=True,
            coinjoin_amount=50_000_000,  # 0.5 BTC
            counterparty_count=1,  # Only need 1 maker for this test
            minimum_makers=1,  # Allow single maker CoinJoin
            taker_utxo_age=COINBASE_MATURITY_CONFIRMATIONS,
            # Docker makers advertise nonzero fees without fidelity bonds.
            bondless_makers_allowance_require_zero_fee=False,
            data_dir=tmp_path,
        )
        assert taker_config.data_dir == taker_wallet.data_dir

        from taker.podle_manager import initialize_commitment_history

        initialize_commitment_history(tmp_path)
        taker = Taker(
            wallet=taker_wallet,
            backend=bitcoin_backend,
            config=taker_config,
        )

        try:
            # Start taker
            logger.info("Starting taker with Bitcoin Core backend...")
            await taker.start()

            # Get destination address. do_coinjoin fetches the orderbook
            # internally; a pre-check fetch is intentionally omitted because two
            # !orderbook requests in quick succession trigger the maker's per-nick
            # rate limiter, causing the second (internal) fetch to return zero
            # offers. With counterparty_count=1 that single dropped response is
            # fatal. The fresh_docker_makers fixture already gates on makers
            # having published offers.
            dest_address = taker_wallet.get_new_address(mixdepth=1)
            logger.info(f"Destination address: {dest_address}")

            # Execute CoinJoin
            cj_amount = 20_000_000  # 0.2 BTC
            logger.info(f"Initiating CoinJoin for {cj_amount:,} sats...")

            txid = await taker.do_coinjoin(
                amount=cj_amount,
                destination=dest_address,
                mixdepth=0,
                counterparty_count=1,
            )

            # Verify success
            if txid:
                logger.info(f"CoinJoin successful! txid: {txid}")

                # Wait for transaction to be broadcast and confirmed
                logger.info("Waiting for transaction to be broadcast and confirmed...")
                # The taker returns txid immediately after receiving signatures.
                # We check mempool and mine manually if found, or wait for confirmation.
                # As a safety net, broadcast directly via Bitcoin Core after a grace period.
                import httpx

                max_retries = 40  # Up to ~2 minutes total wait time
                retry_delay = 3  # Check every 3 seconds
                self_broadcast_after = 20  # Broadcast via Core after this many attempts
                self_broadcast_done = False
                found = False

                for attempt in range(max_retries):
                    await asyncio.sleep(retry_delay)

                    # 1. Check if already confirmed
                    try:
                        tx_info = await bitcoin_backend.get_transaction(txid)
                        if tx_info is not None and tx_info.confirmations > 0:
                            logger.info(
                                f"Transaction confirmed with {tx_info.confirmations} "
                                f"confirmation(s) after {(attempt + 1) * retry_delay}s"
                            )
                            found = True
                            break
                    except Exception:
                        pass  # Tx might not be known yet

                    # 2. Check mempool and mine if found
                    try:
                        async with httpx.AsyncClient(timeout=5.0) as client:
                            response = await client.post(
                                _bitcoin_rpc_url(),
                                auth=("test", "test"),
                                json={
                                    "jsonrpc": "1.0",
                                    "id": "test",
                                    "method": "getrawmempool",
                                    "params": [],
                                },
                            )
                            result = response.json()
                            mempool = result.get("result", []) if result else []

                            if txid in mempool:
                                logger.info(
                                    "Transaction found in mempool, mining block..."
                                )
                                await mine_blocks(1, dest_address)
                                # Next loop iteration will find it confirmed
                                continue
                    except Exception as e:
                        logger.warning(f"Failed to check mempool: {e}")

                    # 3. Safety net: broadcast directly via Bitcoin Core RPC
                    # when makers are slow to relay (e.g. Tor not reachable
                    # from host, or maker broadcast delay).
                    if (
                        not self_broadcast_done
                        and attempt >= self_broadcast_after
                        and taker._session.final_tx
                    ):
                        logger.info(
                            "Transaction not seen after "
                            f"{(attempt + 1) * retry_delay}s, "
                            "broadcasting directly via Bitcoin Core..."
                        )
                        try:
                            broadcast_txid = (
                                await bitcoin_backend.broadcast_transaction(
                                    taker._session.final_tx.hex()
                                )
                            )
                            logger.info(f"Direct broadcast succeeded: {broadcast_txid}")
                        except Exception as be:
                            logger.info(
                                f"Direct broadcast returned: {be} "
                                "(may already be in mempool)"
                            )
                        self_broadcast_done = True

                    if (attempt + 1) % 5 == 0:
                        logger.info(
                            f"Still waiting... ({(attempt + 1) * retry_delay}s elapsed)"
                        )

                if not found:
                    raise AssertionError(
                        f"Transaction {txid} not confirmed after {max_retries * retry_delay}s. "
                        f"This indicates the makers failed to broadcast the transaction."
                    )

                logger.info(
                    "CoinJoin with neutrino-based maker completed successfully!"
                )
            else:
                pytest.fail("CoinJoin failed to return a txid")

        finally:
            # Cleanup
            logger.info("Stopping taker...")
            await taker.stop()
            await taker_wallet.close()
            await bitcoin_backend.close()

    @pytest.mark.slow
    async def test_coinjoin_with_neutrino_taker(
        self,
        neutrino_backend,
        fresh_docker_makers,
        tmp_path,
    ):
        """Test that a taker using neutrino can initiate CoinJoin.

        This test verifies:
        - Neutrino backend works for taker operations
        - Taker can sync wallet, select UTXOs, and build transactions with neutrino
        - Complete CoinJoin transaction succeeds with neutrino-based taker
        - Docker Bitcoin Core maker is running and can participate

        This complements test_coinjoin_with_neutrino_maker by testing the
        opposite configuration: neutrino taker + Bitcoin Core maker.

        The fresh_docker_makers fixture clears both maker commitment blacklists
        and the taker's used commitments to ensure fresh PoDLE indices are available.

        Requires: docker compose --profile neutrino up -d (for both neutrino backend
        and jm-maker1/jm-maker2 makers)
        """
        import asyncio

        from tests.e2e.rpc_utils import (
            BitcoinRPCError,
            ensure_wallet_funded,
            mine_blocks,
            rpc_call,
        )

        # Verify neutrino is synced
        height = await neutrino_backend.get_block_height()
        if height < 100:
            pytest.skip("Need sufficient blockchain height for coinbase maturity")

        # Check if Docker makers are running (we'll use Bitcoin Core-based makers)
        from tests.e2e.docker_utils import docker_inspect_running, get_container_name

        maker1_container = get_container_name("maker1")
        if not docker_inspect_running(maker1_container):
            pytest.skip(
                "Docker maker1 not running. Start with: "
                "docker compose --profile e2e up -d"
            )

        logger.info("Docker makers are running, proceeding with neutrino taker test")

        # Create taker wallet with neutrino backend
        taker_wallet = WalletService(
            mnemonic=TAKER_MNEMONIC,
            backend=neutrino_backend,
            network=NetworkType.REGTEST,
            data_dir=tmp_path,
        )
        assert taker_wallet.metadata_store is not None

        # Sync taker wallet
        logger.info("Syncing taker wallet (neutrino)...")
        await taker_wallet.sync()
        assert neutrino_backend.has_mempool_access(), (
            "This regression test requires neutrino-api's watched-mempool tracker"
        )
        taker_balance = await taker_wallet.get_total_balance()
        logger.info(f"Taker balance: {taker_balance:,} sats")

        # Fund taker wallet if needed
        min_balance = 100_000_000  # 1 BTC minimum
        if taker_balance < min_balance:
            logger.info("Funding taker wallet with neutrino backend...")
            taker_addr = taker_wallet.get_new_address(mixdepth=0)
            logger.info(f"Taker address for funding: {taker_addr}")
            funded = await ensure_wallet_funded(taker_addr, confirmations=2)
            if funded:
                # Give neutrino time to sync the new blocks
                logger.info("Waiting for neutrino to sync new blocks...")
                await asyncio.sleep(15)

                # Re-sync wallet a few times; if neutrino still does not expose
                # spendable balance, treat as environment flakiness for this
                # compatibility scenario.
                for i in range(3):
                    await taker_wallet.sync()
                    taker_balance = await taker_wallet.get_total_balance()
                    logger.info(
                        f"Taker balance after funding (attempt {i + 1}): {taker_balance:,} sats"
                    )
                    if taker_balance >= min_balance:
                        break
                    logger.info("Balance still low, waiting and retrying...")
                    await asyncio.sleep(5)

        # Verify we have enough funds
        if taker_balance < min_balance:
            await taker_wallet.close()
            pytest.xfail(
                f"Taker needs at least {min_balance:,} sats, has {taker_balance:,} sats. "
                "Neutrino backend may need more time to sync, or funding failed."
            )

        logger.info(
            f"Taker wallet funded with {taker_balance:,} sats via neutrino backend"
        )
        # For mixdepth 0, wallet policy does not merge multiple UTXOs for CoinJoin
        # input selection. Ensure at least one eligible md0 UTXO is large enough.
        required_utxo_confirmations = COINBASE_MATURITY_CONFIRMATIONS
        cj_amount = 20_000_000  # 0.2 BTC
        required_single_utxo = cj_amount + 2_000_000  # Fee/headroom buffer
        md0_utxos = await taker_wallet.get_utxos(0)
        eligible_md0_values = [
            u.value
            for u in md0_utxos
            if u.confirmations >= required_utxo_confirmations
            and not u.frozen
            and not u.is_fidelity_bond
        ]
        largest_md0_utxo = max(eligible_md0_values) if eligible_md0_values else 0

        if largest_md0_utxo < required_single_utxo:
            logger.info(
                f"Largest eligible md0 UTXO is too small for CoinJoin "
                f"({largest_md0_utxo:,} < {required_single_utxo:,} sats). "
                "Creating a dedicated 1 BTC output for md0..."
            )

            # Prefer an already-known md0 address to avoid discovery-gap issues
            # with long-lived test wallets that have high address indexes.
            topup_addr = (
                md0_utxos[0].address
                if md0_utxos
                else taker_wallet.get_new_address(mixdepth=0)
            )

            # Mining directly to target address creates one UTXO per block with the
            # current subsidy; at high regtest heights, subsidy can be < CoinJoin amount.
            # Instead, fund from a temporary wallet with a single 1 BTC output.
            funded = False
            funder_wallet = "neutrino_taker_funder"
            try:
                try:
                    await rpc_call("createwallet", [funder_wallet])
                except BitcoinRPCError:
                    # Wallet may already exist from a previous local run.
                    pass

                funder_addr = await rpc_call(
                    "getnewaddress", ["", "bech32"], wallet=funder_wallet
                )
                # Mine enough blocks so at least some coinbase outputs in funder_wallet
                # are mature and spendable at current subsidy.
                await rpc_call("generatetoaddress", [120, funder_addr])
                await rpc_call("sendtoaddress", [topup_addr, 1.0], wallet=funder_wallet)
                await rpc_call(
                    "generatetoaddress", [required_utxo_confirmations, funder_addr]
                )
                funded = True
            except Exception as exc:
                logger.warning(
                    f"Failed to create dedicated md0 top-up output via funder wallet: {exc}"
                )

            if not funded:
                # Fallback to the previous mining-only approach.
                funded = await ensure_wallet_funded(
                    topup_addr, confirmations=required_utxo_confirmations
                )

            if funded:
                # Neutrino indexing can lag; retry sync/balance refresh.
                for _ in range(6):
                    await taker_wallet.sync()
                    md0_utxos = await taker_wallet.get_utxos(0)
                    eligible_md0_values = [
                        u.value
                        for u in md0_utxos
                        if u.confirmations >= required_utxo_confirmations
                        and not u.frozen
                        and not u.is_fidelity_bond
                    ]
                    largest_md0_utxo = (
                        max(eligible_md0_values) if eligible_md0_values else 0
                    )
                    if largest_md0_utxo >= required_single_utxo:
                        break
                    await asyncio.sleep(2)

        if largest_md0_utxo < required_single_utxo:
            await taker_wallet.close()
            pytest.xfail(
                "Neutrino taker CoinJoin requires one large eligible md0 UTXO. "
                f"Largest available: {largest_md0_utxo:,} sats; "
                f"required: >= {required_single_utxo:,} sats with "
                f">= {required_utxo_confirmations} confirmations."
            )

        logger.info(
            f"Largest eligible md0 UTXO for CoinJoin: {largest_md0_utxo:,} sats"
        )

        # Mine some blocks to ensure coinbase maturity for makers
        logger.info("Mining blocks for coinbase maturity...")
        await mine_blocks(10, "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080")

        # Create taker with neutrino backend
        # Note: Uses TESTNET for protocol network (directory handshakes)
        taker_config = TakerConfig(
            mnemonic=TAKER_MNEMONIC,
            network=NetworkType.TESTNET,  # Protocol network for directory server
            bitcoin_network=NetworkType.REGTEST,  # Chain of the wallets and maker addresses
            directory_servers=[_directory_server_addr()],
            allow_clearnet_connections=True,
            coinjoin_amount=50_000_000,  # 0.5 BTC
            counterparty_count=1,  # Only need 1 maker for this test
            minimum_makers=1,  # Allow single maker CoinJoin
            taker_utxo_age=required_utxo_confirmations,
            # Neutrino has no local fee estimator. Use a rate above the Docker
            # Core makers' 20 sat/vB fallback floor so they will sign the tx.
            fee_rate=25.0,
            # Docker makers advertise nonzero fees without fidelity bonds.
            bondless_makers_allowance_require_zero_fee=False,
            # NOT_SELF is the policy this test actually asserts: a neutrino taker
            # must never reveal itself by broadcasting locally. RANDOM_PEER is
            # documented to fall back to self, so it contradicts the assertion
            # below and turned maker-side broadcast problems into a confusing
            # "mock was awaited" failure.
            tx_broadcast=BroadcastPolicy.NOT_SELF,
            data_dir=tmp_path,
        )
        assert taker_config.data_dir == taker_wallet.data_dir

        from taker.podle_manager import initialize_commitment_history

        initialize_commitment_history(tmp_path)
        taker = Taker(
            wallet=taker_wallet,
            backend=neutrino_backend,
            config=taker_config,
        )

        try:
            # Start taker
            logger.info("Starting taker with neutrino backend...")
            await taker.start()

            # Get destination address (using neutrino backend). do_coinjoin
            # fetches the orderbook internally; a pre-check fetch is intentionally
            # omitted because two !orderbook requests in quick succession trigger
            # the maker's per-nick rate limiter, causing the second (internal)
            # fetch to return zero offers. With counterparty_count=1 that single
            # dropped response is fatal. The fresh_docker_makers fixture already
            # gates on makers having published offers.
            dest_address = taker_wallet.get_new_address(mixdepth=1)
            logger.info(f"Destination address (neutrino): {dest_address}")

            # Execute CoinJoin with neutrino taker
            logger.info(
                f"Initiating CoinJoin for {cj_amount:,} sats with neutrino taker..."
            )

            self_broadcast = AsyncMock(
                side_effect=AssertionError(
                    "neutrino taker must not fall back to self-broadcast"
                )
            )
            tracked_lookup = AsyncMock(wraps=neutrino_backend.get_transaction)
            tracked_output_check = AsyncMock(wraps=neutrino_backend.verify_tx_output)
            # Both verification paths stay live. Neutrino only reports mempool
            # transactions for scripts it already watches, so a freshly derived
            # destination can legitimately miss the mempool lookup; on-chain
            # output verification is the documented fallback for exactly that
            # case. Forcing it to fail made maker broadcasts look like taker
            # failures whenever the watch registration lagged.
            with (
                patch.object(neutrino_backend, "broadcast_transaction", self_broadcast),
                patch.object(neutrino_backend, "get_transaction", tracked_lookup),
                patch.object(
                    neutrino_backend, "verify_tx_output", tracked_output_check
                ),
            ):
                txid = await taker.do_coinjoin(
                    amount=cj_amount,
                    destination=dest_address,
                    mixdepth=0,
                    counterparty_count=1,
                )
            self_broadcast.assert_not_awaited()
            assert txid, "CoinJoin failed to return a txid"
            # The taker must confirm a maker's broadcast through the neutrino
            # backend rather than assuming delivery.
            assert (
                tracked_lookup.await_count > 0 or tracked_output_check.await_count > 0
            ), "neutrino taker verified the broadcast through neither path"
            tracked_lookup.assert_any_await(txid)

            # Verify success
            if txid:
                logger.info(f"CoinJoin successful with neutrino taker! txid: {txid}")

                # Verify transaction using Bitcoin Core to ensure it was actually broadcast
                # Even though we're testing neutrino taker, Bitcoin Core should see the tx
                # because the makers broadcast to Bitcoin Core
                from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend

                bitcoin_backend = DescriptorWalletBackend(
                    rpc_url=_bitcoin_rpc_url(),
                    rpc_user="test",
                    rpc_password="test",
                )
                try:
                    logger.info(
                        "Waiting for transaction to be broadcast and confirmed..."
                    )
                    # RANDOM_PEER returns only after Neutrino observes the maker's
                    # broadcast. Check Core's mempool, then mine and verify it.
                    import httpx

                    max_retries = 40  # Up to ~2 minutes total wait time
                    retry_delay = 3  # Check every 3 seconds
                    found = False

                    for attempt in range(max_retries):
                        await asyncio.sleep(retry_delay)

                        # 1. Check if already confirmed
                        try:
                            tx_info = await bitcoin_backend.get_transaction(txid)
                            if tx_info is not None and tx_info.confirmations > 0:
                                logger.info(
                                    f"Transaction confirmed with {tx_info.confirmations} "
                                    f"confirmation(s) after {(attempt + 1) * retry_delay}s"
                                )
                                found = True
                                break
                        except Exception:
                            pass  # Tx might not be known yet

                        # 2. Check mempool and mine if found
                        try:
                            async with httpx.AsyncClient(timeout=5.0) as client:
                                response = await client.post(
                                    _bitcoin_rpc_url(),
                                    auth=("test", "test"),
                                    json={
                                        "jsonrpc": "1.0",
                                        "id": "test",
                                        "method": "getrawmempool",
                                        "params": [],
                                    },
                                )
                                result = response.json()
                                mempool = result.get("result", []) if result else []

                                if txid in mempool:
                                    logger.info(
                                        "Transaction found in mempool, mining block..."
                                    )
                                    await mine_blocks(1, dest_address)
                                    # Next loop iteration will find it confirmed
                                    continue
                        except Exception as e:
                            logger.warning(f"Failed to check mempool: {e}")

                        if (attempt + 1) % 5 == 0:
                            logger.info(
                                f"Still waiting... ({(attempt + 1) * retry_delay}s elapsed)"
                            )

                    if not found:
                        raise AssertionError(
                            f"Transaction {txid} not confirmed after {max_retries * retry_delay}s. "
                            f"This indicates the makers failed to broadcast the transaction."
                        )

                    # Now verify the transaction is confirmed
                    logger.info("Verifying transaction on Bitcoin Core...")
                    tx_info = await bitcoin_backend.get_transaction(txid)
                    assert tx_info is not None, (
                        f"Transaction {txid} should exist on Bitcoin Core after mining"
                    )
                    assert tx_info.confirmations >= 1, (
                        f"Transaction should have at least 1 confirmation, "
                        f"got {tx_info.confirmations}"
                    )
                    logger.info(
                        f"Transaction confirmed on Bitcoin Core: {tx_info.confirmations} confirmations"
                    )

                    # Diagnostic: Verify the destination address received funds via Bitcoin Core
                    # This confirms the CoinJoin output is at the expected address
                    async with httpx.AsyncClient(timeout=5.0) as client:
                        response = await client.post(
                            _bitcoin_rpc_url(),
                            auth=("test", "test"),
                            json={
                                "jsonrpc": "1.0",
                                "id": "test",
                                "method": "scantxoutset",
                                "params": ["start", [f"addr({dest_address})"]],
                            },
                        )
                        result = response.json()
                        unspents = (result.get("result") or {}).get("unspents", [])
                        total_amount = (result.get("result") or {}).get(
                            "total_amount", 0
                        )
                        logger.info(
                            f"Bitcoin Core scan for {dest_address}: "
                            f"{len(unspents)} UTXO(s), total {total_amount} BTC"
                        )
                        if unspents:
                            for u in unspents:
                                logger.info(
                                    f"  UTXO: {u.get('txid')}:{u.get('vout')} = {u.get('amount')} BTC"
                                )
                finally:
                    await bitcoin_backend.close()

                # Verify on neutrino backend
                logger.info("Waiting for neutrino to sync new block...")
                await asyncio.sleep(5)
                neutrino_height = await neutrino_backend.get_block_height()
                logger.info(f"Neutrino height after CoinJoin: {neutrino_height}")

                # Re-sync taker wallet to see the new balance
                logger.info("Re-syncing taker wallet after CoinJoin...")

                # Retry loop for balance check (neutrino might be slow to update)
                max_retries = 10
                retry_delay = 2
                mixdepth1_balance = 0

                for attempt in range(max_retries):
                    await taker_wallet.sync()
                    mixdepth1_balance = await taker_wallet.get_balance(mixdepth=1)

                    if mixdepth1_balance > 0:
                        break

                    logger.info(
                        f"Balance is 0, retrying sync in {retry_delay}s... ({attempt + 1}/{max_retries})"
                    )
                    await asyncio.sleep(retry_delay)

                new_balance = await taker_wallet.get_total_balance()
                logger.info(f"Taker new balance: {new_balance:,} sats")

                # Verify mixdepth 1 (destination) received funds
                logger.info(
                    f"Mixdepth 1 balance after CoinJoin: {mixdepth1_balance:,} sats"
                )
                assert mixdepth1_balance > 0, (
                    f"Destination mixdepth should have received CoinJoin output. "
                    f"Balance: {mixdepth1_balance:,} sats"
                )

                logger.info(
                    f"CoinJoin with neutrino-based taker completed successfully! "
                    f"Received {mixdepth1_balance:,} sats in destination mixdepth"
                )
            else:
                pytest.fail("CoinJoin failed to return a txid")

        finally:
            # Cleanup
            logger.info("Stopping taker...")
            await taker.stop()
            await taker_wallet.close()


class TestNeutrinoFidelityBonds:
    """Fidelity bonds must be found by neutrino sync even when registered late.

    Regression (JAM "funds disappear"): a bond address registered *after* the
    initial wallet sync was never historically rescanned by neutrino, so its
    already-confirmed funding output stayed invisible. ``sync_all`` also used
    to ignore bond addresses entirely on the light-client path.
    """

    async def test_bond_funded_after_initial_sync_is_found(
        self,
        neutrino_backend,
        ensure_blockchain_ready,
        tmp_path,
    ):
        import asyncio
        import uuid

        from jmcore.timenumber import timenumber_to_timestamp
        from mnemonic import Mnemonic

        from tests.e2e.rpc_utils import mine_blocks

        # Fresh wallet per run so the bond address starts unknown/unwatched.
        mnemonic = Mnemonic("english").generate(strength=128)
        data_dir = tmp_path / f"nwallet-{uuid.uuid4().hex[:8]}"
        data_dir.mkdir(parents=True, exist_ok=True)

        wallet = WalletService(
            mnemonic=mnemonic,
            backend=neutrino_backend,
            network=NetworkType.REGTEST,
            data_dir=data_dir,
        )

        # 1) Initial sync with no bonds. This flips the backend's
        #    _initial_rescan_done flag, reproducing the real-world ordering.
        await wallet.sync_all()

        # 2) Derive a (past-locktime, immediately valid) bond address and fund it.
        timenumber = 0  # Jan 2020 -> already unlocked
        locktime = timenumber_to_timestamp(timenumber)
        bond_address = wallet.get_fidelity_bond_address(timenumber, locktime)
        logger.info(f"Funding neutrino fidelity bond address: {bond_address}")

        await mine_blocks(1, bond_address)
        await mine_blocks(110, "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080")

        # 3) Sync again, now passing the bond address (as the daemon's bond-aware
        #    sync does). The historical rescan must surface the funded bond.
        bond_utxo = None
        for attempt in range(12):
            await wallet.sync_all([(bond_address, locktime, timenumber)])
            bond_utxo = next(
                (
                    u
                    for u in wallet.utxo_cache.get(0, [])
                    if u.address == bond_address and u.is_fidelity_bond
                ),
                None,
            )
            if bond_utxo is not None:
                break
            logger.info(f"Bond not yet visible (attempt {attempt + 1}); retrying...")
            await asyncio.sleep(3)

        await wallet.close()

        assert bond_utxo is not None, (
            "Funded fidelity bond not found via neutrino sync (funds disappeared). "
            "The historical rescan of the late-registered bond address did not run."
        )
        assert bond_utxo.locktime == locktime
        assert bond_utxo.path.endswith(f":{locktime}")
        assert bond_utxo.value > 0
        logger.info(
            f"Neutrino surfaced fidelity bond {bond_utxo.txid}:{bond_utxo.vout} "
            f"value={bond_utxo.value} locktime={bond_utxo.locktime}"
        )

    async def test_peer_bond_older_than_wallet_creation_is_verified(
        self,
        neutrino_backend,
        neutrino_url,
        neutrino_tls_cert,
        neutrino_auth_token,
        ensure_blockchain_ready,
    ):
        """A taker created after a counterparty's bond confirmed still sees it.

        neutrino-api scans forward from ``start_height``; peer bond lookups used
        to start at the taker's own wallet creation height and miss older bonds.
        """
        import asyncio
        import secrets

        from jmcore.btc_script import derive_bond_address
        from jmwallet.backends.base import BondVerificationRequest

        from tests.e2e.rpc_utils import TEST_FUNDER_WALLET, rpc_call

        utxo_pub = bytes.fromhex(
            "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
        )
        locktime = 1_893_456_000 + secrets.randbelow(10_000) * 86_400
        bond = derive_bond_address(utxo_pub, locktime, "regtest")
        try:
            txid = await rpc_call(
                "sendtoaddress", [bond.address, 0.01], wallet=TEST_FUNDER_WALLET
            )
        except Exception as exc:
            pytest.skip(f"test-funder wallet unavailable: {exc}")
        tx = await rpc_call("gettransaction", [txid], wallet=TEST_FUNDER_WALLET)
        vout = next(d["vout"] for d in tx["details"] if d["address"] == bond.address)
        miner = await rpc_call(
            "getnewaddress", ["", "bech32"], wallet=TEST_FUNDER_WALLET
        )
        await rpc_call("generatetoaddress", [6, miner])
        tip = await rpc_call("getblockcount")

        for _ in range(60):
            if await neutrino_backend.get_block_height() >= tip:
                break
            await asyncio.sleep(1)

        taker_backend = NeutrinoBackend(
            neutrino_url=neutrino_url,
            network="regtest",
            tls_cert_path=neutrino_tls_cert,
            auth_token=neutrino_auth_token,
        )
        taker_backend.set_wallet_creation_height(tip)
        try:
            [result] = await taker_backend.verify_bonds(
                [
                    BondVerificationRequest(
                        txid=txid,
                        vout=vout,
                        utxo_pub=utxo_pub,
                        locktime=locktime,
                        address=bond.address,
                        scriptpubkey=bond.scriptpubkey.hex(),
                    )
                ]
            )
        finally:
            await taker_backend.close()

        assert result.valid, result.error
        assert result.value == 1_000_000
        assert result.confirmations >= 6

    async def test_mnemonic_recovery_discovers_and_persists_bond(
        self,
        neutrino_backend,
        ensure_blockchain_ready,
        tmp_path,
    ):
        """Recovery-style discovery scans all 960 candidates and persists hits.

        Mirrors jmwalletd's ``sw-fb`` wallet import on the light-client
        backend: the bond was funded before any local wallet state existed,
        so there is no registry entry and no cached bond address. Discovery
        must backfill the already-scanned history for the canonical timelock
        addresses, find the bond, and record it in the per-wallet registry so
        the next registry-aware sync still sees it.
        """
        import asyncio
        import uuid

        from jmcore.timenumber import timenumber_to_timestamp
        from jmwallet.wallet.address import script_to_p2wsh_address
        from jmwallet.wallet.bond_registry import load_registry
        from mnemonic import Mnemonic

        from tests.e2e.rpc_utils import mine_blocks

        mnemonic = Mnemonic("english").generate(strength=128)
        data_dir = tmp_path / f"nrecover-{uuid.uuid4().hex[:8]}"
        data_dir.mkdir(parents=True, exist_ok=True)

        wallet = WalletService(
            mnemonic=mnemonic,
            backend=neutrino_backend,
            network=NetworkType.REGTEST,
            data_dir=data_dir,
        )

        # Fund the canonical bond address without touching the wallet caches,
        # reproducing "bond funded before this wallet was imported here".
        timenumber = 0  # Jan 2020 -> already unlocked
        locktime = timenumber_to_timestamp(timenumber)
        script = wallet.get_fidelity_bond_script(timenumber, locktime)
        bond_address = script_to_p2wsh_address(script, wallet.network)
        logger.info(f"Funding pre-existing neutrino bond address: {bond_address}")
        await mine_blocks(1, bond_address)
        await mine_blocks(110, "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080")

        # Recovery ordering: regular sync first (warm session, initial rescan
        # done), then the canonical discovery scan.
        await wallet.sync_all()

        discovered = []
        for attempt in range(6):
            discovered = await wallet.discover_fidelity_bonds()
            if any(u.address == bond_address for u in discovered):
                break
            logger.info(f"Bond not discovered yet (attempt {attempt + 1}); retrying...")
            await asyncio.sleep(3)

        assert any(u.address == bond_address for u in discovered), (
            "Pre-existing fidelity bond was not discovered by the light-client "
            "canonical scan during mnemonic recovery"
        )

        # Discovery must persist the bond; light clients have no descriptor
        # wallet remembering the address, so without a registry entry the
        # bond would vanish again on the next sync.
        registry = load_registry(
            data_dir, wallet.wallet_fingerprint, allow_legacy_fallback=False
        )
        assert registry.get_bond_by_address(bond_address) is not None

        await wallet.sync_with_registered_bonds()
        bond_utxo = next(
            (
                u
                for u in wallet.utxo_cache.get(0, [])
                if u.address == bond_address and u.is_fidelity_bond
            ),
            None,
        )
        await wallet.close()

        assert bond_utxo is not None, (
            "Discovered bond disappeared from the bond-aware sync after recovery"
        )
        assert bond_utxo.locktime == locktime
