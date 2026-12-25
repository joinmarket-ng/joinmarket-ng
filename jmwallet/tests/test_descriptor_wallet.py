"""
Tests for DescriptorWalletBackend.

Unit tests mock Bitcoin Core RPC responses.
Integration tests (marked with @pytest.mark.docker) require a running Bitcoin Core instance.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from _jmwallet_test_helpers import (
    TEST_BOND_ADDRESS,
    TEST_BOND_LOCKTIME,
    TEST_FAKE_TXID,
    TEST_MNEMONIC,
    TEST_RPC_PASSWORD,
    TEST_RPC_URL,
    TEST_RPC_USER,
    make_mock_rpc,
)
from jmcore.bitcoin import get_txid

from jmwallet.backends.base import MempoolAcceptResult, MempoolSpenderLookupResult
from jmwallet.backends.descriptor_wallet import (
    DEFAULT_RPC_TIMEOUT,
    RECOVERY_RESCAN_TIMEOUT,
    DescriptorWalletBackend,
    RescanInProgressError,
    generate_wallet_name,
    get_mnemonic_fingerprint,
)


class TestDescriptorWalletBackendUnit:
    """Unit tests for DescriptorWalletBackend (no Docker required)."""

    def test_init(self):
        """Test backend initialization."""
        backend = DescriptorWalletBackend(
            rpc_url=TEST_RPC_URL,
            rpc_user=TEST_RPC_USER,
            rpc_password=TEST_RPC_PASSWORD,
            wallet_name="test_wallet",
        )
        assert backend.rpc_url == TEST_RPC_URL
        assert backend.wallet_name == "test_wallet"
        assert backend._wallet_loaded is False
        assert backend._descriptors_imported is False

    def test_constructor_clients_ignore_environment_proxies(self) -> None:
        """Regular and import RPC clients must not inherit process proxy settings."""
        regular_client = MagicMock()
        import_client = MagicMock()
        with patch(
            "jmwallet.backends.descriptor_wallet.httpx.AsyncClient",
            side_effect=[regular_client, import_client],
        ) as mock_async_client:
            DescriptorWalletBackend(
                rpc_user=TEST_RPC_USER,
                rpc_password=TEST_RPC_PASSWORD,
                import_timeout=123.0,
            )

        assert mock_async_client.call_args_list[0].kwargs == {
            "timeout": DEFAULT_RPC_TIMEOUT,
            "auth": (TEST_RPC_USER, TEST_RPC_PASSWORD),
            "trust_env": False,
        }
        assert mock_async_client.call_args_list[1].kwargs == {
            "timeout": 123.0,
            "auth": (TEST_RPC_USER, TEST_RPC_PASSWORD),
            "trust_env": False,
        }

    @pytest.mark.asyncio
    async def test_close_recreates_clients_without_environment_proxies(self) -> None:
        """Client recreation preserves proxy isolation after a backend restart."""
        original_regular_client = MagicMock()
        original_regular_client.aclose = AsyncMock()
        original_import_client = MagicMock()
        original_import_client.aclose = AsyncMock()
        reopened_regular_client = MagicMock()
        reopened_import_client = MagicMock()

        with patch(
            "jmwallet.backends.descriptor_wallet.httpx.AsyncClient",
            side_effect=[
                original_regular_client,
                original_import_client,
                reopened_regular_client,
                reopened_import_client,
            ],
        ) as mock_async_client:
            backend = DescriptorWalletBackend(import_timeout=123.0)
            await backend.close()

        assert len(mock_async_client.call_args_list) == 4
        assert all(call.kwargs["trust_env"] is False for call in mock_async_client.call_args_list)
        assert mock_async_client.call_args_list[2].kwargs["timeout"] is DEFAULT_RPC_TIMEOUT
        assert mock_async_client.call_args_list[3].kwargs["timeout"] == 123.0
        original_regular_client.aclose.assert_awaited_once()
        original_import_client.aclose.assert_awaited_once()

    def test_get_wallet_url(self):
        """Test wallet-specific URL generation."""
        backend = DescriptorWalletBackend(
            rpc_url=TEST_RPC_URL,
            wallet_name="my_wallet",
        )
        assert backend._get_wallet_url() == f"{TEST_RPC_URL}/wallet/my_wallet"

    @pytest.mark.asyncio
    async def test_broadcast_txid_log_is_sensitive(self) -> None:
        from loguru import logger as loguru_logger

        backend = DescriptorWalletBackend()
        backend._rpc_call = AsyncMock(return_value="a" * 64)
        records: list[Any] = []
        sink_id = loguru_logger.add(lambda message: records.append(message.record), level="INFO")
        try:
            await backend.broadcast_transaction("00")
        finally:
            loguru_logger.remove(sink_id)

        broadcast = next(
            record for record in records if "Broadcast transaction" in str(record["message"])
        )
        assert broadcast["extra"]["sensitive"] is True

    @pytest.mark.asyncio
    async def test_get_block_height_accepts_genesis_height(self):
        """An explicit zero height is valid at chain genesis."""
        backend = DescriptorWalletBackend()
        backend._rpc_call = AsyncMock(return_value={"blocks": 0})

        assert await backend.get_block_height() == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", [{}, {"blocks": None}, {"blocks": "1"}, {"blocks": -1}])
    async def test_get_block_height_rejects_invalid_response(self, response):
        """Missing or malformed Core heights fail instead of becoming zero."""
        backend = DescriptorWalletBackend()
        backend._rpc_call = AsyncMock(return_value=response)

        with pytest.raises(ValueError, match="getblockchaininfo 'blocks'"):
            await backend.get_block_height()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("btc_per_kb", "expected_sat_per_vbyte"),
        [(0.000001, 0.1), (0.000005, 0.5)],
    )
    async def test_estimate_fee_preserves_fractional_rpc_estimates(
        self, btc_per_kb: float, expected_sat_per_vbyte: float
    ) -> None:
        backend = DescriptorWalletBackend()
        backend._rpc_call = AsyncMock(return_value={"feerate": btc_per_kb})

        try:
            assert await backend.estimate_fee(target_blocks=6) == pytest.approx(
                expected_sat_per_vbyte
            )
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_get_mempool_spender_uses_core_request_shape(self) -> None:
        backend = DescriptorWalletBackend()
        txid = "ab" * 32
        backend._rpc_call = AsyncMock(
            return_value=[{"txid": txid, "vout": 3, "spendingtxid": "cd" * 32}]
        )

        result = await backend.get_mempool_spender(txid, 3)

        assert result == MempoolSpenderLookupResult(spending_txid="cd" * 32)
        backend._rpc_call.assert_awaited_once_with(
            "gettxspendingprevout", [[{"txid": txid, "vout": 3}]], use_wallet=False
        )

    @pytest.mark.asyncio
    async def test_get_mempool_spender_rejects_malformed_response(self) -> None:
        backend = DescriptorWalletBackend()
        backend._rpc_call = AsyncMock(return_value=[])

        with pytest.raises(ValueError, match="Malformed gettxspendingprevout"):
            await backend.get_mempool_spender("ab" * 32, 0)

    @pytest.mark.asyncio
    async def test_test_mempool_accept_parses_policy_diagnostics(self) -> None:
        backend = DescriptorWalletBackend()
        tx_hex = "02000000000000000000"
        txid = get_txid(tx_hex)
        backend._rpc_call = AsyncMock(
            return_value=[
                {
                    "txid": txid,
                    "allowed": False,
                    "reject-reason": "txn-mempool-conflict",
                    "reject-details": "replacement adds unconfirmed inputs",
                    "package-error": "package policy failed",
                }
            ]
        )

        result = await backend.test_mempool_accept(tx_hex)

        assert result == MempoolAcceptResult(
            allowed=False,
            reject_reason="txn-mempool-conflict",
            reject_details="replacement adds unconfirmed inputs",
            package_error="package policy failed",
        )
        backend._rpc_call.assert_awaited_once_with(
            "testmempoolaccept", [[tx_hex], 0], use_wallet=False
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("response", [None, [], [{"allowed": "yes"}], [{"allowed": True}]])
    async def test_test_mempool_accept_rejects_incomplete_response(self, response: object) -> None:
        backend = DescriptorWalletBackend()
        backend._rpc_call = AsyncMock(return_value=response)

        with pytest.raises(ValueError, match="Malformed testmempoolaccept"):
            await backend.test_mempool_accept("02000000000000000000")

    @pytest.mark.asyncio
    async def test_create_wallet_already_loaded(self):
        """Test create_wallet when wallet is already loaded."""
        backend = DescriptorWalletBackend(wallet_name="existing_wallet")
        backend._rpc_call = AsyncMock(return_value=["existing_wallet", "other_wallet"])

        result = await backend.create_wallet()

        assert result is True
        assert backend._wallet_loaded is True
        backend._rpc_call.assert_called_once_with("listwallets", use_wallet=False)

    @pytest.mark.asyncio
    async def test_create_wallet_load_existing(self):
        """Test create_wallet loading an existing wallet file."""
        backend = DescriptorWalletBackend(wallet_name="stored_wallet")

        call_count = 0

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            nonlocal call_count
            call_count += 1
            if method == "listwallets":
                return []  # Not loaded
            elif method == "loadwallet":
                return {"name": "stored_wallet"}
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc

        result = await backend.create_wallet()

        assert result is True
        assert backend._wallet_loaded is True

    @pytest.mark.asyncio
    async def test_create_wallet_new(self):
        """Test create_wallet creating a new wallet."""
        backend = DescriptorWalletBackend(wallet_name="new_wallet")

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "listwallets":
                return []
            elif method == "loadwallet":
                raise ValueError("Wallet not found")
            elif method == "createwallet":
                # Verify descriptor wallet params
                assert params[0] == "new_wallet"  # wallet_name
                assert params[1] is True  # disable_private_keys
                assert params[2] is True  # blank
                assert params[5] is True  # descriptors (MUST be True)
                return {"name": "new_wallet", "warning": ""}
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc

        result = await backend.create_wallet()

        assert result is True
        assert backend._wallet_loaded is True

    @pytest.mark.asyncio
    async def test_create_wallet_http_500_with_rpc_error(self):
        """Test create_wallet handles HTTP 500 with JSON-RPC error correctly."""
        backend = DescriptorWalletBackend(wallet_name="test_wallet")

        call_count = 0

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            nonlocal call_count
            call_count += 1
            if method == "listwallets":
                return []
            elif method == "loadwallet":
                # Simulate Bitcoin Core returning 500 status but with valid JSON-RPC error
                # This should be converted to ValueError by the fixed _rpc_call
                raise ValueError("RPC error -18: Wallet file verification failed")
            elif method == "createwallet":
                return {"name": "test_wallet", "warning": ""}
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc

        result = await backend.create_wallet()

        assert result is True
        assert backend._wallet_loaded is True
        # Should have called: listwallets, loadwallet (failed), createwallet
        assert call_count == 3

    # ------------------------------------------------------------------
    # Regression tests for issue #465: RPC error -4 "Wallet already loading"
    # ------------------------------------------------------------------

    def test_is_wallet_loading_error_detects_rpc_minus_4(self):
        """Static helper must match the error string Bitcoin Core emits."""
        # Actual format from Bitcoin Core ("Wallet already loading.")
        assert DescriptorWalletBackend._is_wallet_loading_error(
            ValueError("RPC error -4: Wallet already loading.")
        )
        # Variant phrasing seen across Core versions
        assert DescriptorWalletBackend._is_wallet_loading_error(
            ValueError("Wallet is already being loaded")
        )
        # Unrelated errors must not trigger the retry path
        assert not DescriptorWalletBackend._is_wallet_loading_error(
            ValueError("RPC error -18: Wallet not found")
        )
        assert not DescriptorWalletBackend._is_wallet_loading_error(
            ValueError("some generic failure")
        )

    @pytest.mark.asyncio
    async def test_create_wallet_retries_on_already_loading(self, monkeypatch):
        """When Bitcoin Core reports ``RPC error -4: Wallet already loading``,
        create_wallet should poll listwallets with backoff and succeed once
        the wallet finishes loading, instead of propagating the error and
        crashing the caller with a traceback (issue #465)."""
        backend = DescriptorWalletBackend(wallet_name="slow_wallet")

        # Skip real sleeps to keep the test fast.
        monkeypatch.setattr("asyncio.sleep", AsyncMock(return_value=None))

        call_log: list[str] = []
        listwallets_calls = {"count": 0}

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            call_log.append(method)
            if method == "listwallets":
                listwallets_calls["count"] += 1
                # First call: wallet not loaded yet.
                # Second call (inside retry poll loop): wallet has finished loading.
                if listwallets_calls["count"] == 1:
                    return []
                return ["slow_wallet"]
            if method == "loadwallet":
                # Core is still loading it from the previous (timed-out) request.
                raise ValueError("RPC error -4: Wallet already loading.")
            raise AssertionError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc

        result = await backend.create_wallet()

        assert result is True
        assert backend._wallet_loaded is True
        # We must have polled listwallets at least twice: initial check +
        # one poll that finds the wallet now loaded.
        assert listwallets_calls["count"] >= 2
        # loadwallet must have been attempted.
        assert "loadwallet" in call_log
        # createwallet must NOT have been called -- the wallet was already there.
        assert "createwallet" not in call_log

    @pytest.mark.asyncio
    async def test_create_wallet_gives_up_after_sustained_already_loading(self, monkeypatch):
        """If the "already loading" state never clears within the retry
        schedule, create_wallet must raise a clear error (not silently
        crash with a traceback deep in Bitcoin Core response parsing).
        """
        backend = DescriptorWalletBackend(wallet_name="stuck_wallet")
        monkeypatch.setattr("asyncio.sleep", AsyncMock(return_value=None))

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "listwallets":
                return []  # never appears
            if method == "loadwallet":
                raise ValueError("RPC error -4: Wallet already loading.")
            raise AssertionError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc

        with pytest.raises(ValueError, match="still loading"):
            await backend.create_wallet()

    @pytest.mark.asyncio
    async def test_is_wallet_setup_waits_out_already_loading(self, monkeypatch):
        """A fully-set-up wallet that is merely mid-load must not be reported
        as not-set-up (issue #465).

        ``is_wallet_setup`` is the first ``loadwallet`` site in the sync flow.
        If that load raises a transient ``RPC error -4: Wallet already loading``
        and the method returns False, the caller performs a needless full
        re-import/rescan. Instead it should poll until the load finishes and
        then report the (already imported) descriptors.
        """
        backend = DescriptorWalletBackend(wallet_name="loading_wallet")
        monkeypatch.setattr("asyncio.sleep", AsyncMock(return_value=None))

        listwallets_calls = {"count": 0}

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "listwallets":
                listwallets_calls["count"] += 1
                # Initial check: not loaded yet. Subsequent poll: loaded.
                if listwallets_calls["count"] == 1:
                    return []
                return ["loading_wallet"]
            if method == "loadwallet":
                raise ValueError("RPC error -4: Wallet already loading.")
            raise AssertionError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc
        # Descriptors already imported (wallet really is set up).
        backend.list_descriptors = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"desc": "wpkh(xpub.../0/*)"}] * 10
        )

        result = await backend.is_wallet_setup(expected_descriptor_count=10)

        assert result is True
        assert backend._wallet_loaded is True
        assert listwallets_calls["count"] >= 2

    @pytest.mark.asyncio
    async def test_is_wallet_setup_returns_false_when_load_never_clears(self, monkeypatch):
        """If the "already loading" state never clears, is_wallet_setup falls
        back to reporting not-set-up (so the caller can attempt setup, which
        has its own bounded retry) instead of hanging or crashing."""
        backend = DescriptorWalletBackend(wallet_name="stuck_wallet")
        monkeypatch.setattr("asyncio.sleep", AsyncMock(return_value=None))

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "listwallets":
                return []  # never appears
            if method == "loadwallet":
                raise ValueError("RPC error -4: Wallet already loading.")
            raise AssertionError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc

        result = await backend.is_wallet_setup()

        assert result is False

    @pytest.mark.asyncio
    async def test_ensure_wallet_loaded_waits_out_already_loading(self, monkeypatch):
        """The Bitcoin-Core-restart reload path must also tolerate the
        transient "already loading" state (issue #465) rather than logging a
        failure and returning False."""
        backend = DescriptorWalletBackend(wallet_name="reloading_wallet")
        monkeypatch.setattr("asyncio.sleep", AsyncMock(return_value=None))

        listwallets_calls = {"count": 0}

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "listwallets":
                listwallets_calls["count"] += 1
                if listwallets_calls["count"] == 1:
                    return []  # not loaded yet
                return ["reloading_wallet"]  # finished loading during poll
            if method == "loadwallet":
                raise ValueError("RPC error -4: Wallet already loading.")
            raise AssertionError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc

        result = await backend._ensure_wallet_loaded()

        assert result is True
        assert backend._wallet_loaded is True

    # ------------------------------------------------------------------
    # Regression tests for wallet-subsystem-disabled detection.
    #
    # If bitcoind runs with '-disablewallet=1' (or is built without wallet
    # support), every wallet RPC returns '-32601 Method not found'. The
    # backend must translate that into a clear, actionable error rather
    # than leaking the raw JSON-RPC code to the user (which previously
    # surfaced as 'RPC error -32601: Method not found' deep in a Rich
    # traceback during 'jm-wallet info').
    # ------------------------------------------------------------------

    def test_is_wallet_disabled_error_detects_method_not_found(self):
        """Helper must recognize -32601 'Method not found' from Bitcoin Core."""
        assert DescriptorWalletBackend._is_wallet_disabled_error(
            ValueError("RPC error -32601: Method not found")
        )
        # Case-insensitive phrasing variants.
        assert DescriptorWalletBackend._is_wallet_disabled_error(
            ValueError("rpc error: method not found")
        )
        # Unrelated errors must not match.
        assert not DescriptorWalletBackend._is_wallet_disabled_error(
            ValueError("RPC error -18: Wallet not found")
        )
        assert not DescriptorWalletBackend._is_wallet_disabled_error(
            ValueError("RPC error -4: Wallet already loading.")
        )

    @pytest.mark.asyncio
    async def test_create_wallet_raises_clear_error_when_wallet_subsystem_disabled(self):
        """When 'listwallets' returns -32601, create_wallet must raise a
        ValueError that names the wallet subsystem / '-disablewallet' as the
        root cause, instead of propagating the raw 'Method not found' string.
        """
        backend = DescriptorWalletBackend(wallet_name="any_wallet")

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "listwallets":
                raise ValueError("RPC error -32601: Method not found")
            raise AssertionError(
                f"create_wallet must not attempt '{method}' after listwallets fails with -32601"
            )

        backend._rpc_call = mock_rpc

        with pytest.raises(ValueError, match="disablewallet"):
            await backend.create_wallet()
        # Backend must NOT mark itself as loaded after this failure.
        assert backend._wallet_loaded is False

    @pytest.mark.asyncio
    async def test_import_descriptors(self, mock_backend: DescriptorWalletBackend):
        """Test importing descriptors into wallet."""
        backend = mock_backend

        descriptors = [
            {"desc": "wpkh(xpub.../0/*)", "range": [0, 999]},
            {"desc": "wpkh(xpub.../1/*)", "range": [0, 999]},
        ]

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getdescriptorinfo":
                # Return descriptor with checksum
                desc = params[0]
                return {"descriptor": f"{desc}#abcd1234"}
            elif method == "listdescriptors":
                # Pre-import range check + post-import verification.
                return {"descriptors": []}
            elif method == "importdescriptors":
                import_reqs = params[0]
                # Return success for all
                return [{"success": True} for _ in import_reqs]
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc

        result = await backend.import_descriptors(descriptors)

        assert result["success_count"] == 2
        assert result["error_count"] == 0
        assert backend._descriptors_imported is True

    @pytest.mark.asyncio
    async def test_import_range_expansion_log_omits_descriptor(
        self, mock_backend: DescriptorWalletBackend
    ) -> None:
        """Range expansion logging must not leak the descriptor (account xpub)."""
        from loguru import logger as loguru_logger

        backend = mock_backend
        desc = "wpkh(xpubSECRETACCOUNTKEY/0/*)"
        backend.get_descriptor_ranges = AsyncMock(return_value={desc: (0, 500)})  # type: ignore[method-assign]

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getdescriptorinfo":
                return {"descriptor": f"{params[0]}#abcd1234"}
            if method == "importdescriptors":
                return [{"success": True} for _ in params[0]]
            if method == "listdescriptors":
                return {"descriptors": []}
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        messages: list[str] = []
        sink_id = loguru_logger.add(lambda m: messages.append(str(m)), level="INFO")
        try:
            await backend.import_descriptors([{"desc": desc, "range": [0, 100]}])
        finally:
            loguru_logger.remove(sink_id)

        expansion = [m for m in messages if "import range" in m]
        assert expansion, messages
        assert "[0, 500]" in expansion[0]
        assert all("xpubSECRETACCOUNTKEY" not in m for m in messages)

    @pytest.mark.asyncio
    async def test_import_descriptors_partial_failure(self, mock_backend: DescriptorWalletBackend):
        """Test importing descriptors with some failures."""
        backend = mock_backend

        descriptors = ["desc1", "desc2", "desc3"]

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getdescriptorinfo":
                return {"descriptor": f"{params[0]}#check"}
            elif method == "importdescriptors":
                return [
                    {"success": True},
                    {"success": False, "error": {"message": "Invalid descriptor"}},
                    {"success": True},
                ]
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc

        result = await backend.import_descriptors(descriptors)

        assert result["success_count"] == 2
        assert result["error_count"] == 1
        assert backend._descriptors_imported is False

    @pytest.mark.asyncio
    async def test_import_descriptors_waits_for_active_rescan_and_retries(
        self, mock_backend: DescriptorWalletBackend
    ) -> None:
        """An existing Core rescan must not make descriptor import crash."""
        backend = mock_backend
        import_calls = 0

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            nonlocal import_calls
            if method == "getdescriptorinfo":
                return {"descriptor": f"{params[0]}#check"}
            if method == "importdescriptors":
                import_calls += 1
                if import_calls == 1:
                    raise ValueError(
                        "RPC error -4: Wallet is currently rescanning. "
                        "Abort existing rescan or wait."
                    )
                return [{"success": True}]
            if method == "listdescriptors":
                return {"descriptors": [{"desc": "addr(bcrt1qbond)#check"}]}
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc
        backend.wait_for_rescan_complete = AsyncMock(return_value=True)  # type: ignore[method-assign]

        result = await backend.import_descriptors(["addr(bcrt1qbond)"], rescan=False)

        assert result["success_count"] == 1
        assert import_calls == 2
        backend.wait_for_rescan_complete.assert_awaited_once_with(
            poll_interval=5.0,
            timeout=None,
            assume_started=True,
        )

    @pytest.mark.asyncio
    async def test_import_descriptors_reraises_unrelated_rpc_minus_four(
        self, mock_backend: DescriptorWalletBackend
    ) -> None:
        """Only RPC -4 errors that identify an active rescan are retryable."""
        backend = mock_backend

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getdescriptorinfo":
                return {"descriptor": f"{params[0]}#check"}
            if method == "importdescriptors":
                raise ValueError("RPC error -4: Wallet already loading.")
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc
        backend.wait_for_rescan_complete = AsyncMock(return_value=True)  # type: ignore[method-assign]

        with pytest.raises(ValueError, match="Wallet already loading"):
            await backend.import_descriptors(["addr(bcrt1qbond)"], rescan=False)

        backend.wait_for_rescan_complete.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_import_descriptors_wallet_not_loaded(self):
        """Test import_descriptors raises error if wallet not loaded."""
        backend = DescriptorWalletBackend(wallet_name="test_wallet")
        backend._wallet_loaded = False

        with pytest.raises(RuntimeError, match="Wallet not loaded"):
            await backend.import_descriptors(["desc1"])

    @pytest.mark.asyncio
    async def test_import_descriptors_rescan_timestamps(
        self, mock_backend: DescriptorWalletBackend
    ):
        """Test that rescan parameter correctly sets timestamp."""
        backend = mock_backend

        captured_requests = []

        async def mock_rpc(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "getdescriptorinfo":
                return {"descriptor": f"{params[0]}#check"}  # type: ignore
            elif method == "importdescriptors":
                # Capture the import requests to verify timestamp
                captured_requests.extend(params[0])  # type: ignore
                return [{"success": True} for _ in params[0]]  # type: ignore
            elif method == "listdescriptors":
                return {"descriptors": [{"desc": "test"}]}
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc  # type: ignore

        # Test rescan=True (should use timestamp=0)
        captured_requests.clear()
        await backend.import_descriptors(["desc1"], rescan=True)
        assert len(captured_requests) == 1
        assert captured_requests[0]["timestamp"] == 0, "rescan=True should use timestamp=0"

        # Test rescan=False (should use timestamp="now")
        captured_requests.clear()
        await backend.import_descriptors(["desc2"], rescan=False)
        assert len(captured_requests) == 1
        assert captured_requests[0]["timestamp"] == "now", "rescan=False should use timestamp='now'"

        # Test explicit timestamp override
        captured_requests.clear()
        await backend.import_descriptors(["desc3"], rescan=True, timestamp=1234567890)
        assert len(captured_requests) == 1
        assert captured_requests[0]["timestamp"] == 1234567890, (
            "explicit timestamp should override rescan"
        )

    @pytest.mark.asyncio
    async def test_import_descriptors_recovers_from_http_read_timeout(
        self, mock_backend: DescriptorWalletBackend
    ) -> None:
        """Regression test for issue #472.

        The first ``importdescriptors`` call with smart-scan can keep the HTTP
        connection open longer than the configured read timeout because the
        rescan it triggers runs synchronously inside the RPC. Instead of
        bubbling up an opaque ``httpx.ReadTimeout``, the backend should wait
        for the rescan to finish and confirm the import via ``listdescriptors``.
        """
        import httpx

        backend = mock_backend

        rescan_states = iter(
            [
                # First poll: rescan is in progress
                {"in_progress": True, "progress": 0.4},
                # Second poll: rescan finished
                {"in_progress": False, "progress": 1.0},
            ]
        )

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getdescriptorinfo":
                return {"descriptor": f"{params[0]}#check"}
            if method == "importdescriptors":
                # Simulate Bitcoin Core taking longer than IMPORT_RPC_TIMEOUT.
                raise httpx.ReadTimeout("simulated read timeout", request=None)
            if method == "getwalletinfo":
                state = next(rescan_states, {"in_progress": False})
                if state["in_progress"]:
                    return {
                        "scanning": {
                            "duration": 30,
                            "progress": state["progress"],
                        }
                    }
                return {"scanning": False}
            if method == "listdescriptors":
                return {"descriptors": [{"desc": "wpkh(xpub.../0/*)#check", "range": [0, 999]}]}
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc

        # Speed the wait_for_rescan_complete polling loop up so the test is
        # quick. The default 5s poll + 30s grace would otherwise dominate.
        original_wait = backend.wait_for_rescan_complete

        async def fast_wait(**kwargs):
            kwargs["poll_interval"] = 0.01
            kwargs.setdefault("startup_grace_period", 0.05)
            return await original_wait(**kwargs)

        backend.wait_for_rescan_complete = fast_wait  # type: ignore[method-assign]

        result = await backend.import_descriptors(
            [{"desc": "wpkh(xpub.../0/*)", "range": [0, 999]}],
            rescan=True,
            smart_scan=False,  # avoid the extra _get_smart_scan_timestamp call
            background_full_rescan=False,
        )

        assert result["success_count"] == 1
        assert result["error_count"] == 0
        assert backend._descriptors_imported is True

    @pytest.mark.asyncio
    async def test_import_descriptors_timeout_rejects_partial_verification(
        self, mock_backend: DescriptorWalletBackend
    ) -> None:
        import httpx

        backend = mock_backend
        backend.wait_for_rescan_complete = AsyncMock(return_value=True)  # type: ignore[method-assign]

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getdescriptorinfo":
                return {"descriptor": f"{params[0]}#check"}
            if method == "importdescriptors":
                raise httpx.ReadTimeout("simulated read timeout", request=None)
            if method == "listdescriptors":
                return {"descriptors": [{"desc": "wpkh(other/0/*)#check", "range": [0, 999]}]}
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc

        with pytest.raises(RuntimeError, match="missing or undersized"):
            await backend.import_descriptors(
                [{"desc": "wpkh(xpub.../0/*)", "range": [0, 999]}],
                rescan=True,
                smart_scan=False,
                background_full_rescan=False,
            )

    @pytest.mark.asyncio
    async def test_import_descriptors_reports_scan_progress_during_blocking_import(
        self, mock_backend: DescriptorWalletBackend
    ) -> None:
        """Issue #472 (UX): while ``importdescriptors`` blocks on the
        synchronous rescan Bitcoin Core runs inside the RPC, a concurrent
        monitor polls ``getwalletinfo`` and logs progress at INFO level so
        the first-time setup does not look frozen. The monitor must stop
        once the import returns.
        """
        import functools

        from loguru import logger as loguru_logger

        backend = mock_backend
        progress_polls: list[dict[str, Any]] = []

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getdescriptorinfo":
                return {"descriptor": f"{params[0]}#check"}
            if method == "importdescriptors":
                # Simulate a long synchronous rescan inside the RPC.
                await asyncio.sleep(0.2)
                return [{"success": True}]
            if method == "getwalletinfo":
                status = {"scanning": {"duration": 5, "progress": 0.42}}
                progress_polls.append(status)
                return status
            if method == "listdescriptors":
                return {"descriptors": [{"desc": "wpkh(xpub.../0/*)#check"}]}
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc
        # Speed the monitor's poll loop up so the test is quick.
        backend._log_import_scan_progress = functools.partial(  # type: ignore[method-assign]
            DescriptorWalletBackend._log_import_scan_progress, backend, poll_interval=0.01
        )

        messages: list[str] = []
        sink_id = loguru_logger.add(lambda m: messages.append(str(m)), level="INFO")
        try:
            result = await backend.import_descriptors(
                [{"desc": "wpkh(xpub.../0/*)", "range": [0, 999]}],
                rescan=True,
                timestamp=0,  # explicit genesis scan; skips _get_smart_scan_timestamp
                smart_scan=False,
                background_full_rescan=False,
            )
        finally:
            loguru_logger.remove(sink_id)

        assert result["success_count"] == 1
        assert progress_polls, "expected getwalletinfo polls while the import was blocking"
        assert any("Wallet history scan in progress: 42.0%" in m for m in messages)
        # The long-scan announcement is logged up front for old timestamps.
        assert any("scanning the blockchain for this wallet's history" in m for m in messages)

        # The monitor task must be cancelled once the import returns.
        polls_after_import = len(progress_polls)
        await asyncio.sleep(0.05)
        assert len(progress_polls) == polls_after_import, "progress monitor kept polling"

    @pytest.mark.asyncio
    async def test_import_scan_progress_monitor_cancelled_on_failure(
        self, mock_backend: DescriptorWalletBackend
    ) -> None:
        """The progress monitor must not outlive a failed import."""
        import functools

        backend = mock_backend
        progress_polls: list[str] = []

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getdescriptorinfo":
                return {"descriptor": f"{params[0]}#check"}
            if method == "importdescriptors":
                await asyncio.sleep(0.05)
                raise RuntimeError("simulated import failure")
            if method == "getwalletinfo":
                progress_polls.append(method)
                return {"scanning": {"duration": 1, "progress": 0.1}}
            if method == "listdescriptors":
                return {"descriptors": []}
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc
        backend._log_import_scan_progress = functools.partial(  # type: ignore[method-assign]
            DescriptorWalletBackend._log_import_scan_progress, backend, poll_interval=0.01
        )

        with pytest.raises(RuntimeError, match="simulated import failure"):
            await backend.import_descriptors(
                [{"desc": "wpkh(xpub.../0/*)", "range": [0, 999]}],
                rescan=True,
                timestamp=0,
                smart_scan=False,
                background_full_rescan=False,
            )

        polls_after_failure = len(progress_polls)
        await asyncio.sleep(0.05)
        assert len(progress_polls) == polls_after_failure, "progress monitor kept polling"

    @pytest.mark.asyncio
    async def test_import_descriptors_no_progress_monitor_without_rescan(
        self, mock_backend: DescriptorWalletBackend
    ) -> None:
        """``rescan=False`` (timestamp="now") never blocks on a rescan, so no
        progress monitor task should be started at all."""
        backend = mock_backend

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getdescriptorinfo":
                return {"descriptor": f"{params[0]}#check"}
            if method == "importdescriptors":
                return [{"success": True}]
            if method == "listdescriptors":
                return {"descriptors": [{"desc": "wpkh(xpub.../0/*)#check"}]}
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc
        monitor_started = False

        def recording_monitor(*args, **kwargs):
            # Record synchronously at call time: asyncio.create_task() calls
            # the coroutine function eagerly even if the task is cancelled
            # before it ever runs.
            nonlocal monitor_started
            monitor_started = True

            async def _noop() -> None:
                return None

            return _noop()

        backend._log_import_scan_progress = recording_monitor  # type: ignore[method-assign]

        result = await backend.import_descriptors(["wpkh(xpub.../0/*)"], rescan=False)

        assert result["success_count"] == 1
        assert monitor_started is False

    @pytest.mark.asyncio
    async def test_get_utxos(self, mock_backend: DescriptorWalletBackend):
        """Test getting UTXOs via listunspent."""
        backend = mock_backend

        mock_utxos = [
            {
                "txid": "abc123",
                "vout": 0,
                "amount": 0.01,
                "address": "bc1qtest1",
                "confirmations": 6,
                "scriptPubKey": "0014...",
            },
            {
                "txid": "def456",
                "vout": 1,
                "amount": 0.02,
                "address": "bc1qtest2",
                "confirmations": 0,  # Unconfirmed
                "scriptPubKey": "0014...",
            },
        ]

        backend._rpc_call = make_mock_rpc(
            {
                "getblockchaininfo": {"blocks": 1000},
                "listunspent": mock_utxos,
            }
        )

        utxos = await backend.get_utxos(["bc1qtest1", "bc1qtest2"])

        assert len(utxos) == 2
        assert utxos[0].txid == "abc123"
        assert utxos[0].value == 1_000_000  # 0.01 BTC in sats
        assert utxos[0].confirmations == 6
        # height = tip (1000) - confirmations (6) + 1 = 995
        assert utxos[0].height == 995

        assert utxos[1].txid == "def456"
        assert utxos[1].value == 2_000_000
        assert utxos[1].confirmations == 0  # Unconfirmed visible
        assert utxos[1].height is None

    @pytest.mark.asyncio
    async def test_get_utxos_propagates_rpc_failure(
        self, mock_backend: DescriptorWalletBackend
    ) -> None:
        mock_backend._rpc_call = AsyncMock(side_effect=RuntimeError("rpc unavailable"))

        with pytest.raises(RuntimeError, match="rpc unavailable"):
            await mock_backend.get_utxos(["bc1qtest1"])

    @pytest.mark.asyncio
    async def test_get_utxos_filter_addresses(self, mock_backend: DescriptorWalletBackend):
        """Test that get_utxos passes addresses to Bitcoin Core for filtering.

        When addresses are provided, we pass them to listunspent RPC and Bitcoin Core
        does the filtering. The mock simulates Bitcoin Core's behavior of returning
        only matching UTXOs.
        """
        backend = mock_backend

        # Simulate Bitcoin Core returning only the filtered UTXO
        # (Bitcoin Core does the filtering when addresses are provided)
        filtered_utxos = [
            {"txid": "abc", "vout": 0, "amount": 0.01, "address": "bc1qtest1", "confirmations": 1},
        ]

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getblockchaininfo":
                return {"blocks": 1000}
            elif method == "listunspent":
                # Verify that addresses are passed to Bitcoin Core
                assert params is not None
                assert len(params) >= 3, "Should have minconf, maxconf, addresses"
                addresses = params[2]
                assert addresses == ["bc1qtest1"], "Should pass addresses to Bitcoin Core"
                return filtered_utxos
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc

        # Filter to only bc1qtest1
        utxos = await backend.get_utxos(["bc1qtest1"])

        assert len(utxos) == 1
        assert utxos[0].address == "bc1qtest1"
        assert utxos[0].height == 1000  # 1000 - 1 + 1

    @pytest.mark.asyncio
    async def test_get_utxos_no_filter(self, mock_backend: DescriptorWalletBackend):
        """Test that get_utxos returns all UTXOs when no addresses provided.

        When addresses list is empty, we omit the addresses parameter entirely
        so Bitcoin Core returns all wallet UTXOs.
        """
        backend = mock_backend

        all_utxos = [
            {"txid": "abc", "vout": 0, "amount": 0.01, "address": "bc1qtest1", "confirmations": 1},
            {"txid": "def", "vout": 0, "amount": 0.02, "address": "bc1qtest2", "confirmations": 1},
            {"txid": "ghi", "vout": 0, "amount": 0.03, "address": "bc1qtest3", "confirmations": 1},
        ]

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getblockchaininfo":
                return {"blocks": 1000}
            elif method == "listunspent":
                # When no addresses, params should only have minconf and maxconf
                assert params is not None
                assert len(params) == 2, f"Should only have minconf, maxconf but got {params}"
                return all_utxos
            raise ValueError(f"Unexpected method: {method}")

        backend._rpc_call = mock_rpc

        # Get all UTXOs (empty address list)
        utxos = await backend.get_utxos([])

        assert len(utxos) == 3

    @pytest.mark.asyncio
    async def test_get_utxo_omits_empty_address_filter(
        self, mock_backend: DescriptorWalletBackend
    ) -> None:
        """An empty address filter makes Core return no wallet UTXOs."""
        txid = "ab" * 32
        mock_backend._rpc_call = AsyncMock(
            return_value=[
                {
                    "txid": txid,
                    "vout": 1,
                    "amount": 0.01,
                    "address": "bc1qtest1",
                    "confirmations": 2,
                    "scriptPubKey": "0014...",
                }
            ]
        )

        utxo = await mock_backend.get_utxo(txid, 1)

        assert utxo is not None
        assert utxo.txid == txid
        mock_backend._rpc_call.assert_awaited_once_with("listunspent", [0, 9999999])

    @pytest.mark.asyncio
    async def test_get_utxo_distinguishes_absent_output_from_rpc_failure(
        self, mock_backend: DescriptorWalletBackend
    ) -> None:
        txid = "ab" * 32
        mock_backend._rpc_call = AsyncMock(side_effect=[[], None])

        assert await mock_backend.get_utxo(txid, 1) is None

        mock_backend._rpc_call = AsyncMock(side_effect=[[], RuntimeError("RPC busy")])
        with pytest.raises(RuntimeError, match="RPC busy"):
            await mock_backend.get_utxo(txid, 1)

    @pytest.mark.asyncio
    async def test_get_wallet_balance(self, mock_backend: DescriptorWalletBackend):
        """Test getting wallet balance."""
        backend = mock_backend

        mock_balances = {
            "mine": {
                "trusted": 1.5,
                "untrusted_pending": 0.1,
            }
        }

        backend._rpc_call = AsyncMock(return_value=mock_balances)

        balance = await backend.get_wallet_balance()

        assert balance["confirmed"] == 150_000_000  # 1.5 BTC in sats
        assert balance["unconfirmed"] == 10_000_000  # 0.1 BTC in sats
        assert balance["total"] == 160_000_000

    @pytest.mark.asyncio
    async def test_get_transaction_from_wallet(self, mock_backend: DescriptorWalletBackend):
        """Test getting transaction that exists in wallet."""
        backend = mock_backend

        mock_tx = {
            "confirmations": 10,
            "blockheight": 800000,
            "blocktime": 1700000000,
            "hex": "0100000001...",
        }

        backend._rpc_call = AsyncMock(return_value=mock_tx)

        tx = await backend.get_transaction("txid123")

        assert tx is not None
        assert tx.txid == "txid123"
        assert tx.confirmations == 10
        assert tx.block_height == 800000

    @pytest.mark.asyncio
    async def test_rescan_blockchain(self, mock_backend: DescriptorWalletBackend):
        """Test blockchain rescan."""
        backend = mock_backend
        chain_tip = 800000

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getblockchaininfo":
                return {"blocks": chain_tip}
            return {"start_height": 0, "stop_height": chain_tip}

        backend._rpc_call = AsyncMock(side_effect=mock_rpc)

        result = await backend.rescan_blockchain(start_height=700000)

        assert result["start_height"] == 0
        backend._rpc_call.assert_called()

    @pytest.mark.asyncio
    async def test_rescan_blockchain_clamps_above_tip(self, mock_backend: DescriptorWalletBackend):
        """Rescan height above the chain tip is clamped to the current tip."""
        backend = mock_backend
        chain_tip = 50000  # signet — much lower than mainnet heights

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getblockchaininfo":
                return {"blocks": chain_tip}
            # Verify the height passed to rescanblockchain was clamped
            assert params == [chain_tip], f"Expected [{chain_tip}], got {params}"
            return {"start_height": chain_tip, "stop_height": chain_tip}

        backend._rpc_call = AsyncMock(side_effect=mock_rpc)

        # 481824 is the mainnet SegWit activation height; JAM sends this by default
        result = await backend.rescan_blockchain(start_height=481824)

        assert result["start_height"] == chain_tip

    @pytest.mark.asyncio
    async def test_rescan_blockchain_clamps_negative(self, mock_backend: DescriptorWalletBackend):
        """Negative rescan height is clamped to 0."""
        backend = mock_backend
        chain_tip = 100000

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getblockchaininfo":
                return {"blocks": chain_tip}
            assert params == [0], f"Expected [0], got {params}"
            return {"start_height": 0, "stop_height": chain_tip}

        backend._rpc_call = AsyncMock(side_effect=mock_rpc)

        result = await backend.rescan_blockchain(start_height=-1)

        assert result["start_height"] == 0

    @pytest.mark.asyncio
    async def test_rescan_blockchain_floors_at_creation_height(
        self, mock_backend: DescriptorWalletBackend
    ):
        """Rescan height below the wallet creation height is floored up to it,
        matching start_background_rescan behavior."""
        backend = mock_backend
        chain_tip = 900000
        creation_height = 800000
        backend.set_wallet_creation_height(creation_height)

        async def mock_rpc(method, params=None, client=None, use_wallet=True):
            if method == "getblockchaininfo":
                return {"blocks": chain_tip}
            assert params == [creation_height], f"Expected [{creation_height}], got {params}"
            return {"start_height": creation_height, "stop_height": chain_tip}

        backend._rpc_call = AsyncMock(side_effect=mock_rpc)

        result = await backend.rescan_blockchain(start_height=0)

        assert result["start_height"] == creation_height

    def test_can_provide_neutrino_metadata(self):
        """Test that backend can provide Neutrino metadata."""
        backend = DescriptorWalletBackend()
        assert backend.can_provide_neutrino_metadata() is True

    @pytest.mark.asyncio
    async def test_list_descriptors(self):
        """Test listing descriptors from wallet."""
        backend = DescriptorWalletBackend()
        backend._wallet_loaded = True
        backend._rpc_call = AsyncMock(
            return_value={
                "descriptors": [
                    {"desc": "wpkh(xpub.../0/*)#checksum", "active": True},
                    {"desc": "wpkh(xpub.../1/*)#checksum", "active": True},
                ]
            }
        )

        descriptors = await backend.list_descriptors()
        assert len(descriptors) == 2
        assert descriptors[0]["desc"].startswith("wpkh")
        assert descriptors[0]["active"] is True

    @pytest.mark.asyncio
    async def test_is_wallet_setup_true(self):
        """Test checking if wallet is set up (positive case)."""
        backend = DescriptorWalletBackend(wallet_name="test_wallet")
        backend._rpc_call = AsyncMock(
            side_effect=[
                ["test_wallet"],  # listwallets
                {
                    "descriptors": [
                        {"desc": "wpkh(xpub.../0/*)#checksum", "active": True},
                        {"desc": "wpkh(xpub.../1/*)#checksum", "active": True},
                    ]
                },  # listdescriptors
            ]
        )

        is_ready = await backend.is_wallet_setup(expected_descriptor_count=2)
        assert is_ready is True

    @pytest.mark.asyncio
    async def test_is_wallet_setup_false_no_wallet(self):
        """Test checking if wallet is set up (wallet doesn't exist)."""
        backend = DescriptorWalletBackend(wallet_name="nonexistent")
        backend._rpc_call = AsyncMock(
            side_effect=[
                [],  # listwallets - wallet not loaded
                ValueError("Wallet file verification failed"),  # loadwallet fails
            ]
        )

        is_ready = await backend.is_wallet_setup()
        assert is_ready is False

    @pytest.mark.asyncio
    async def test_is_wallet_setup_false_no_descriptors(self):
        """Test checking if wallet is set up (wallet exists but no descriptors)."""
        backend = DescriptorWalletBackend(wallet_name="test_wallet")
        backend._rpc_call = AsyncMock(
            side_effect=[
                ["test_wallet"],  # listwallets
                {"descriptors": []},  # listdescriptors - empty
            ]
        )

        is_ready = await backend.is_wallet_setup()
        assert is_ready is False


class TestWalletNameGeneration:
    """Tests for wallet name generation utilities."""

    def test_get_mnemonic_fingerprint(self):
        """Test mnemonic fingerprint generation."""
        mnemonic = TEST_MNEMONIC
        fp = get_mnemonic_fingerprint(mnemonic)

        assert len(fp) == 8
        assert fp.isalnum()

        # Same mnemonic should give same fingerprint
        assert get_mnemonic_fingerprint(mnemonic) == fp

        # Different mnemonic should give different fingerprint
        other = "zoo zoo zoo zoo zoo zoo zoo zoo zoo zoo zoo wrong"
        assert get_mnemonic_fingerprint(other) != fp

    def test_generate_wallet_name(self):
        """Test wallet name generation."""
        name = generate_wallet_name("abc12345", "mainnet")
        assert name == "jm_abc12345_mainnet"

        name = generate_wallet_name("def67890", "testnet")
        assert name == "jm_def67890_testnet"

        name = generate_wallet_name("xyz00000", "regtest")
        assert name == "jm_xyz00000_regtest"


@pytest.mark.docker
@pytest.mark.asyncio
async def test_descriptor_wallet_backend_integration():
    """Integration test requiring Docker Bitcoin Core service."""
    import uuid

    # Use unique wallet name to avoid conflicts
    wallet_name = f"jm_test_{uuid.uuid4().hex[:8]}"

    backend = DescriptorWalletBackend(
        rpc_url=TEST_RPC_URL,
        rpc_user=TEST_RPC_USER,
        rpc_password=TEST_RPC_PASSWORD,
        wallet_name=wallet_name,
    )

    try:
        # Check connection first
        try:
            height = await backend.get_block_height()
            assert height >= 0
        except Exception:
            pytest.skip(
                f"Bitcoin Core not available at {TEST_RPC_URL}. "
                "Start with: docker compose up -d bitcoin"
            )
            return

        # Create wallet
        result = await backend.create_wallet(disable_private_keys=True)
        assert result is True
        assert backend._wallet_loaded is True

        # Import a simple descriptor
        # Using a known valid testnet xpub from BIP32 test vectors
        # This won't have funds, just testing the import mechanism
        test_xpub = (
            "tpubD6NzVbkrYhZ4XgiXtGrdW5XDAPFCL9h7we1vwNCpn8tGbBcgfVYjXyhWo4E1xkh56hjod1Rh"
            "GjxbaTLV3X4FyWuejifB9jusQ46QzG87VKp"
        )
        # Bitcoin Core will add checksum automatically via getdescriptorinfo
        descriptors = [
            {"desc": f"wpkh({test_xpub}/0/*)", "range": [0, 10], "timestamp": "now"},
        ]

        import_result = await backend.import_descriptors(descriptors, rescan=False)
        assert import_result["success_count"] >= 1

        # Test listunspent (should return empty for this test wallet)
        utxos = await backend.get_utxos([])
        assert isinstance(utxos, list)

        # Test balance
        balance = await backend.get_wallet_balance()
        assert "total" in balance

        # Test fee estimation
        fee = await backend.estimate_fee(6)
        assert isinstance(fee, float)

    finally:
        # Cleanup: unload wallet
        try:
            await backend.unload_wallet()
        except Exception:
            pass
        await backend.close()


@pytest.mark.docker
@pytest.mark.asyncio
async def test_descriptor_wallet_with_funds():
    """Test descriptor wallet with actual funded addresses.

    This test:
    1. Creates a descriptor wallet
    2. Generates an address
    3. Mines to that address
    4. Verifies UTXO is visible via listunspent
    """
    import uuid

    wallet_name = f"jm_funded_{uuid.uuid4().hex[:8]}"

    # Create backend WITHOUT disable_private_keys so we can generate addresses
    backend = DescriptorWalletBackend(
        rpc_url=TEST_RPC_URL,
        rpc_user=TEST_RPC_USER,
        rpc_password=TEST_RPC_PASSWORD,
        wallet_name=wallet_name,
    )

    try:
        # Check connection
        try:
            await backend.get_block_height()
        except Exception:
            pytest.skip("Bitcoin Core not available")
            return

        # Create wallet with private keys enabled for address generation
        await backend._rpc_call(
            "createwallet",
            [wallet_name, False, False, "", False, True],  # descriptors=True
            use_wallet=False,
        )
        backend._wallet_loaded = True

        # Generate a new address from the wallet
        address = await backend.get_new_address("bech32")
        assert address.startswith("bcrt1")

        # Mine a block to this address
        await backend._rpc_call("generatetoaddress", [1, address], use_wallet=False)

        # Mine more blocks to make UTXO spendable (100 confirmations for coinbase)
        # For this test, we just need 1 block, the UTXO should be visible
        await backend._rpc_call(
            "generatetoaddress",
            [100, "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080"],
            use_wallet=False,
        )

        # Check UTXOs
        utxos = await backend.get_utxos([address])
        assert len(utxos) >= 1
        assert utxos[0].address == address
        assert utxos[0].value > 0  # Should have coinbase reward

        # Check balance
        balance = await backend.get_wallet_balance()
        assert balance["total"] > 0

    finally:
        try:
            await backend.unload_wallet()
        except Exception:
            pass
        await backend.close()


@pytest.mark.docker
@pytest.mark.asyncio
async def test_get_utxo_is_wallet_scoped_with_multiple_loaded_wallets() -> None:
    """Regression test for Core RPC error -19 during wallet UTXO lookup."""
    import uuid

    wallet_name = f"jm_utxo_{uuid.uuid4().hex[:8]}"
    other_wallet_name = f"jm_other_{uuid.uuid4().hex[:8]}"
    backend = DescriptorWalletBackend(
        rpc_url=TEST_RPC_URL,
        rpc_user=TEST_RPC_USER,
        rpc_password=TEST_RPC_PASSWORD,
        wallet_name=wallet_name,
    )

    try:
        await backend._rpc_call(
            "createwallet",
            [wallet_name, False, False, "", False, True],
            use_wallet=False,
        )
        backend._wallet_loaded = True
        await backend._rpc_call(
            "createwallet",
            [other_wallet_name, False, False, "", False, True],
            use_wallet=False,
        )

        address = await backend.get_new_address("bech32")
        block_hash = (
            await backend._rpc_call("generatetoaddress", [101, address], use_wallet=False)
        )[0]
        block = await backend._rpc_call("getblock", [block_hash], use_wallet=False)
        txid = block["tx"][0]

        with pytest.raises(ValueError, match=r"RPC error -19: Multiple wallets are loaded"):
            await backend._rpc_call("listunspent", use_wallet=False)

        utxo = await backend.get_utxo(txid, 0)

        assert utxo is not None
        assert utxo.txid == txid
        assert utxo.vout == 0
        assert utxo.address == address
        # The wallet listunspent path leaves height unset. A non-None height
        # would show that error -19 was swallowed and gettxout handled the lookup.
        assert utxo.height is None
    finally:
        try:
            await backend._rpc_call("unloadwallet", [other_wallet_name], use_wallet=False)
        except Exception:
            pass
        try:
            await backend.unload_wallet()
        except Exception:
            pass
        await backend.close()


@pytest.mark.docker
@pytest.mark.asyncio
async def test_descriptor_wallet_service_integration():
    """Test WalletService with DescriptorWalletBackend - full workflow.

    This test validates the complete flow:
    1. Create a WalletService with DescriptorWalletBackend
    2. Check if descriptor wallet is ready
    3. Setup descriptor wallet (import descriptors)
    4. Verify descriptors were imported
    5. Sync wallet and find UTXOs
    """
    import uuid

    from jmwallet.backends.descriptor_wallet import (
        get_mnemonic_fingerprint,
    )
    from jmwallet.wallet.service import WalletService

    # Use the standard test mnemonic which has funds in regtest
    mnemonic = TEST_MNEMONIC
    network = "regtest"

    # Generate deterministic wallet name
    fingerprint = get_mnemonic_fingerprint(mnemonic, "")
    # Use unique suffix to avoid conflicts with other tests
    wallet_name = f"jm_{fingerprint}_{uuid.uuid4().hex[:8]}_test"

    backend = DescriptorWalletBackend(
        rpc_url=TEST_RPC_URL,
        rpc_user=TEST_RPC_USER,
        rpc_password=TEST_RPC_PASSWORD,
        wallet_name=wallet_name,
    )

    try:
        # Check connection
        try:
            await backend.get_block_height()
        except Exception:
            pytest.skip("Bitcoin Core not available")
            return

        # Create wallet service
        wallet = WalletService(
            mnemonic=mnemonic,
            backend=backend,
            network=network,
            mixdepth_count=5,
            passphrase="",
        )

        # Check initial state - wallet should not be ready
        is_ready = await wallet.is_descriptor_wallet_ready()
        assert is_ready is False, "Fresh wallet should not be ready"

        # Setup descriptor wallet
        setup_result = await wallet.setup_descriptor_wallet(rescan=False)
        assert setup_result is True

        # Verify wallet is now ready
        is_ready = await wallet.is_descriptor_wallet_ready()
        assert is_ready is True, "Wallet should be ready after setup"

        # Verify descriptors were actually imported
        descriptors = await backend.list_descriptors()
        assert len(descriptors) >= 10, (
            f"Expected 10 descriptors (5 mixdepths x 2), got {len(descriptors)}"
        )

        # Sync wallet using descriptor wallet method
        await wallet.sync_with_descriptor_wallet()

        # The test mnemonic should have UTXOs in mixdepth 0 (from regtest funder)
        total_balance = await wallet.get_total_balance()
        # Note: May or may not have funds depending on test order
        # Just verify the sync completed without error
        assert total_balance >= 0

        # Verify first address matches expected derivation
        first_addr = wallet.get_receive_address(0, 0)
        assert first_addr.startswith("bcrt1"), f"Expected regtest address, got {first_addr}"

    finally:
        try:
            await backend.unload_wallet()
        except Exception:
            pass
        await backend.close()


@pytest.mark.docker
@pytest.mark.asyncio
async def test_slow_listdescriptors_does_not_break_reimport() -> None:
    """Reproduce the slow-node timeout bug end-to-end against real Core.

    Production scenario: a busy/slow Bitcoin Core node makes
    ``listdescriptors`` exceed the previous 30s default RPC timeout. The
    pre-import range fetch then silently fell back to ``{}``, so a
    subsequent ``importdescriptors`` was sent with a request range smaller
    than Core's existing range and rejected with::

        new range must include current range = [0,N]

    We simulate this faithfully by injecting an ``httpx.ReadTimeout`` for
    the *first* ``listdescriptors`` request -- exactly the failure mode
    httpx raises after ``client.timeout.read`` elapses without a response.
    The second import must still succeed: the fix raises a clear error on
    pre-fetch failure (no silent shrink), then the verification listdescriptors
    completes normally and the descriptor range is preserved.
    """
    import uuid

    wallet_name = f"jm_slow_ld_{uuid.uuid4().hex[:8]}"

    backend = DescriptorWalletBackend(
        rpc_url=TEST_RPC_URL,
        rpc_user=TEST_RPC_USER,
        rpc_password=TEST_RPC_PASSWORD,
        wallet_name=wallet_name,
    )

    # Confirm Bitcoin Core is reachable; otherwise skip cleanly.
    try:
        await backend.get_block_height()
    except Exception:
        await backend.close()
        pytest.skip("Bitcoin Core not available")
        return

    test_xpub = (
        "tpubD6NzVbkrYhZ4XgiXtGrdW5XDAPFCL9h7we1vwNCpn8tGbBcgfVYjXyhWo4E1xkh56hjod1Rh"
        "GjxbaTLV3X4FyWuejifB9jusQ46QzG87VKp"
    )

    try:
        await backend.create_wallet(disable_private_keys=True)

        # First import at a small range to populate Core's tracked range.
        first = await backend.import_descriptors(
            [{"desc": f"wpkh({test_xpub}/0/*)", "range": [0, 50], "timestamp": "now"}],
            rescan=False,
        )
        assert first["error_count"] == 0
        assert first["success_count"] >= 1

        # Now arrange for the *next* listdescriptors HTTP call (the
        # pre-import range fetch in import_descriptors) to raise
        # ``httpx.ReadTimeout`` exactly the way a real slow node would after
        # the read timeout elapses.
        original_post = backend.client.post
        injected_timeouts: list[bool] = []

        async def fail_first_listdescriptors(*args: Any, **kwargs: Any) -> Any:
            payload = kwargs.get("json")
            if (
                payload
                and isinstance(payload, dict)
                and payload.get("method") == "listdescriptors"
                and not injected_timeouts
            ):
                injected_timeouts.append(True)
                raise httpx.ReadTimeout("simulated slow node")
            return await original_post(*args, **kwargs)

        backend.client.post = fail_first_listdescriptors  # type: ignore[method-assign]

        # Re-import at a SMALLER range. Pre-fetch will hit the simulated
        # timeout. With the fix in place, this surfaces a clear RuntimeError
        # rather than silently sending a shrinking range that Core would
        # reject 14 minutes later.
        with pytest.raises(RuntimeError, match="non-shrinking import range"):
            await backend.import_descriptors(
                [{"desc": f"wpkh({test_xpub}/0/*)", "range": [0, 9], "timestamp": "now"}],
                rescan=False,
            )

        assert injected_timeouts, "Test setup error: timeout injection never fired"

        # Restore client and verify a follow-up retry (without injection)
        # succeeds and never shrinks the descriptor range.
        backend.client.post = original_post  # type: ignore[method-assign]

        retry = await backend.import_descriptors(
            [{"desc": f"wpkh({test_xpub}/0/*)", "range": [0, 9], "timestamp": "now"}],
            rescan=False,
        )
        assert retry["error_count"] == 0, (
            f"Retry after transient timeout should succeed. Results: {retry.get('results')}"
        )

        ranges = await backend.get_descriptor_ranges()
        assert ranges, "Expected at least one ranged descriptor after re-import"
        max_end = max(end for _, end in ranges.values())
        assert max_end >= 50, f"Descriptor range must not shrink, got max end={max_end}"

    finally:
        try:
            await backend.unload_wallet()
        except Exception:
            pass
        await backend.close()


# =============================================================================
# Smart Scan Tests
# =============================================================================


class TestSmartScan:
    """Tests for smart scan timestamp calculation."""

    @pytest.mark.asyncio
    async def test_smart_scan_timestamp_calculation(self) -> None:
        """Test that smart scan calculates timestamp correctly."""
        backend = DescriptorWalletBackend(wallet_name="test_smart_scan")

        rpc_calls: list[tuple[str, list[Any] | None]] = []

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            rpc_calls.append((method, params))
            if method == "getblockchaininfo":
                return {"blocks": 100_000, "headers": 100_000}
            elif method == "getblockhash":
                return "000000000000abcd1234"
            elif method == "getblockheader":
                return {"time": 1700000000}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        # Default lookback is 52,560 blocks (~1 year)
        # Current height: 100,000, lookback: 52,560 -> target: 47,440
        timestamp = await backend._get_smart_scan_timestamp()

        # Verify the RPC calls
        method_names = [call[0] for call in rpc_calls]
        assert "getblockchaininfo" in method_names
        assert "getblockhash" in method_names
        assert "getblockheader" in method_names
        # Check getblockhash was called with correct height
        getblockhash_calls = [call for call in rpc_calls if call[0] == "getblockhash"]
        assert getblockhash_calls[0][1] == [47_440]
        assert timestamp == 1700000000

    @pytest.mark.asyncio
    async def test_smart_scan_uses_configured_lookback(self) -> None:
        """The backend-level lookback setting replaces the hardcoded default."""
        backend = DescriptorWalletBackend(
            wallet_name="test_configured_lookback", scan_lookback_blocks=10
        )
        rpc_calls: list[tuple[str, list[Any] | None]] = []

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            rpc_calls.append((method, params))
            if method == "getblockchaininfo":
                return {"blocks": 100_000, "headers": 100_000}
            if method == "getblockhash":
                return "000000000000abcd1234"
            if method == "getblockheader":
                return {"time": 1700000000}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        assert await backend._get_smart_scan_timestamp() == 1700000000
        getblockhash_calls = [call for call in rpc_calls if call[0] == "getblockhash"]
        assert getblockhash_calls[0][1] == [99_990]

    @pytest.mark.asyncio
    async def test_configured_start_height_precedes_creation_height(self) -> None:
        """An explicit start height overrides both birthday and lookback hints."""
        backend = DescriptorWalletBackend(
            wallet_name="test_configured_start",
            scan_start_height=700_000,
            scan_lookback_blocks=10,
        )
        backend.set_wallet_creation_height(800_000)
        rpc_calls: list[tuple[str, list[Any] | None]] = []

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            rpc_calls.append((method, params))
            if method == "getblockchaininfo":
                return {"blocks": 900_000, "headers": 900_000}
            if method == "getblockhash":
                return "000000000000abcd1234"
            if method == "getblockheader":
                return {"time": 1700000000}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        assert await backend._get_smart_scan_timestamp() == 1700000000
        getblockhash_calls = [call for call in rpc_calls if call[0] == "getblockhash"]
        assert getblockhash_calls[0][1] == [700_000]

    @pytest.mark.asyncio
    async def test_smart_scan_clamps_to_zero(self) -> None:
        """Test that smart scan clamps to block 0 for short chains."""
        backend = DescriptorWalletBackend(wallet_name="test_clamp")

        rpc_calls: list[tuple[str, list[Any] | None]] = []

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            rpc_calls.append((method, params))
            if method == "getblockchaininfo":
                return {"blocks": 1000, "headers": 1000}
            elif method == "getblockhash":
                return "0000000000genesis"
            elif method == "getblockheader":
                return {"time": 1231006505}  # Genesis time
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        timestamp = await backend._get_smart_scan_timestamp()

        # 1000 - 52560 = negative, should clamp to 0
        getblockhash_calls = [call for call in rpc_calls if call[0] == "getblockhash"]
        assert getblockhash_calls[0][1] == [0]
        assert timestamp == 1231006505

    @pytest.mark.asyncio
    async def test_smart_scan_uses_creation_height(self) -> None:
        """Smart scan uses creation_height instead of lookback when set."""
        backend = DescriptorWalletBackend(wallet_name="test_creation_height")
        backend.set_wallet_creation_height(800000)

        rpc_calls: list[tuple[str, list[Any] | None]] = []

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            rpc_calls.append((method, params))
            if method == "getblockchaininfo":
                return {"blocks": 900000, "headers": 900000}
            elif method == "getblockhash":
                return "0000000000creation"
            elif method == "getblockheader":
                return {"time": 1710000000}  # Timestamp at creation height
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        timestamp = await backend._get_smart_scan_timestamp()

        # Should use creation_height=800000, not lookback=900000-52560=847440
        getblockhash_calls = [call for call in rpc_calls if call[0] == "getblockhash"]
        assert getblockhash_calls[0][1] == [800000]
        assert timestamp == 1710000000

    def test_set_wallet_creation_height(self) -> None:
        """set_wallet_creation_height stores the height."""
        backend = DescriptorWalletBackend(wallet_name="test_set_height")
        assert backend._wallet_creation_height is None
        backend.set_wallet_creation_height(800000)
        assert backend._wallet_creation_height == 800000

    def test_set_wallet_creation_height_none_clears_hint(self) -> None:
        """set_wallet_creation_height(None) clears any previously stored hint."""
        backend = DescriptorWalletBackend(wallet_name="test_clear_height")
        backend.set_wallet_creation_height(800000)
        backend.set_wallet_creation_height(None)
        assert backend._wallet_creation_height is None

    def test_set_wallet_creation_height_negative_ignored(self) -> None:
        """Negative creation heights are ignored to avoid invalid scan hints."""
        backend = DescriptorWalletBackend(wallet_name="test_negative_height")
        backend.set_wallet_creation_height(-1)
        assert backend._wallet_creation_height is None


# =============================================================================
# Background Rescan Tests
# =============================================================================


class TestBackgroundRescan:
    """Tests for background rescan functionality.

    ``start_background_rescan`` fires ``rescanblockchain`` via a
    short-timeout HTTP client and then polls ``getwalletinfo.scanning``
    until Bitcoin Core reports that the scan started, or raises if it
    never does. The scan itself is server-side, so we don't need any
    Python-side task plumbing.
    """

    @pytest.mark.asyncio
    async def test_start_background_rescan_kick_ignores_environment_proxies(self) -> None:
        """The short-lived rescan client must not inherit process proxy settings."""
        backend = DescriptorWalletBackend(wallet_name="test_rescan_proxy_isolation")
        backend._wallet_loaded = True
        backend._effective_rescan_height = AsyncMock(return_value=42)  # type: ignore[method-assign]
        backend._rpc_call = AsyncMock(return_value={"start_height": 42})  # type: ignore[method-assign]
        kick_client = MagicMock()
        kick_client.aclose = AsyncMock()

        try:
            with patch(
                "jmwallet.backends.descriptor_wallet.httpx.AsyncClient",
                return_value=kick_client,
            ) as mock_async_client:
                assert await backend.start_background_rescan(start_height=42) is True
        finally:
            await backend.close()

        mock_async_client.assert_called_once_with(
            timeout=2.0,
            auth=(backend.rpc_user, backend.rpc_password),
            trust_env=False,
        )
        kick_client.aclose.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_start_background_rescan_observes_scanning_started(self) -> None:
        """Happy path: the RPC times out (rescan runs server-side), then we
        observe scanning=true via getwalletinfo and return."""
        backend = DescriptorWalletBackend(wallet_name="test_rescan_observed")
        backend._wallet_loaded = True

        observed_kick = False

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            nonlocal observed_kick
            if method == "getblockchaininfo":
                return {"blocks": 100}
            if method == "rescanblockchain":
                observed_kick = True
                # Simulate the long-running RPC by raising TimeoutException.
                raise httpx.TimeoutException("simulated long-running rescan")
            if method == "getwalletinfo":
                return {"scanning": {"progress": 0.01, "duration": 1}}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        completed = await backend.start_background_rescan(start_height=42)

        assert observed_kick is True
        assert completed is False

    @pytest.mark.asyncio
    async def test_start_background_rescan_floors_at_creation_height(self) -> None:
        """When a wallet creation height is set, a rescan requested below it is
        floored up to the creation height so genesis blocks are not rescanned."""
        backend = DescriptorWalletBackend(wallet_name="test_rescan_floor")
        backend._wallet_loaded = True
        backend.set_wallet_creation_height(800000)

        captured_height: int | None = None

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            nonlocal captured_height
            if method == "getblockchaininfo":
                return {"blocks": 900000}
            if method == "rescanblockchain":
                captured_height = (params or [None])[0]
                raise httpx.TimeoutException("simulated long-running rescan")
            if method == "getwalletinfo":
                return {"scanning": {"progress": 0.01, "duration": 1}}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        # Request genesis (0); it must be floored up to the creation height.
        await backend.start_background_rescan(start_height=0)
        assert captured_height == 800000

    @pytest.mark.asyncio
    async def test_start_background_rescan_keeps_height_above_creation(self) -> None:
        """A requested height above the creation height is honored as-is."""
        backend = DescriptorWalletBackend(wallet_name="test_rescan_above")
        backend._wallet_loaded = True
        backend.set_wallet_creation_height(800000)

        captured_height: int | None = None

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            nonlocal captured_height
            if method == "getblockchaininfo":
                return {"blocks": 900000}
            if method == "rescanblockchain":
                captured_height = (params or [None])[0]
                raise httpx.TimeoutException("simulated long-running rescan")
            if method == "getwalletinfo":
                return {"scanning": {"progress": 0.01, "duration": 1}}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        await backend.start_background_rescan(start_height=850000)
        assert captured_height == 850000

    @pytest.mark.asyncio
    async def test_start_background_rescan_fast_path_returns_clean(self) -> None:
        """When rescanblockchain returns synchronously (regtest / already-synced),
        we accept that and return without polling."""
        backend = DescriptorWalletBackend(wallet_name="test_rescan_fast")
        backend._wallet_loaded = True

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "getblockchaininfo":
                return {"blocks": 100}
            if method == "rescanblockchain":
                return {"start_height": 0, "stop_height": 100}
            raise AssertionError(f"unexpected RPC after fast return: {method}")

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        completed = await backend.start_background_rescan(start_height=0)
        assert completed is True

    @pytest.mark.asyncio
    async def test_start_background_rescan_tolerates_already_rescanning(self) -> None:
        """RPC error -4 (wallet already rescanning) must not surface as a
        failure; the existing server-side scan is tracked instead."""
        backend = DescriptorWalletBackend(wallet_name="test_rescan_already")
        backend._wallet_loaded = True

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "getblockchaininfo":
                return {"blocks": 100}
            if method == "rescanblockchain":
                raise ValueError(
                    "RPC error -4: Wallet is currently rescanning. Abort existing rescan or wait."
                )
            if method == "getwalletinfo":
                return {"scanning": {"progress": 0.5, "duration": 60}}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        completed = await backend.start_background_rescan(start_height=0)
        assert completed is False

        with pytest.raises(RescanInProgressError):
            await backend.start_background_rescan(start_height=0, track_existing=False)

    @pytest.mark.asyncio
    async def test_start_background_rescan_reraises_other_rpc_errors(self) -> None:
        """RPC errors other than -4/already-rescanning still propagate."""
        backend = DescriptorWalletBackend(wallet_name="test_rescan_rpc_err")
        backend._wallet_loaded = True

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "getblockchaininfo":
                return {"blocks": 100}
            if method == "rescanblockchain":
                raise ValueError("RPC error -1: Block index out of range")
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        with pytest.raises(ValueError, match="RPC error -1"):
            await backend.start_background_rescan(start_height=50)

    @pytest.mark.asyncio
    async def test_start_background_rescan_clamps_above_tip(self) -> None:
        """A start height beyond the chain tip is clamped to the tip instead of
        letting Bitcoin Core reject the rescan with RPC error -8 (issue #556).

        481824 is the mainnet SegWit activation height; JAM sends this by
        default, which exceeds the tip on signet/testnet/regtest.
        """
        backend = DescriptorWalletBackend(wallet_name="test_rescan_clamp_tip")
        backend._wallet_loaded = True
        chain_tip = 50000

        captured_height: int | None = None

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            nonlocal captured_height
            if method == "getblockchaininfo":
                return {"blocks": chain_tip}
            if method == "rescanblockchain":
                captured_height = (params or [None])[0]
                raise httpx.TimeoutException("simulated long-running rescan")
            if method == "getwalletinfo":
                return {"scanning": {"progress": 0.01, "duration": 1}}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        await backend.start_background_rescan(start_height=481824)
        assert captured_height == chain_tip

    @pytest.mark.asyncio
    async def test_start_background_rescan_clamps_negative(self) -> None:
        """A negative start height is clamped to 0."""
        backend = DescriptorWalletBackend(wallet_name="test_rescan_clamp_neg")
        backend._wallet_loaded = True

        captured_height: int | None = None

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            nonlocal captured_height
            if method == "getblockchaininfo":
                return {"blocks": 100}
            if method == "rescanblockchain":
                captured_height = (params or [None])[0]
                raise httpx.TimeoutException("simulated long-running rescan")
            if method == "getwalletinfo":
                return {"scanning": {"progress": 0.01, "duration": 1}}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        await backend.start_background_rescan(start_height=-1)
        assert captured_height == 0

    @pytest.mark.asyncio
    async def test_start_background_rescan_raises_if_never_starts(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """If Bitcoin Core never reports scanning=true within the grace
        window, we raise so the caller can surface the failure rather than
        pretending the rescan kicked off."""
        backend = DescriptorWalletBackend(wallet_name="test_rescan_stuck")
        backend._wallet_loaded = True

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "rescanblockchain":
                raise httpx.TimeoutException("simulated long-running rescan")
            if method == "getblockchaininfo":
                return {"blocks": 0}
            if method == "getwalletinfo":
                return {"scanning": False}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        # Compress the 10s grace window so this test stays fast. We patch
        # asyncio.sleep to a no-op and event_loop.time to advance quickly.
        original_time = asyncio.get_event_loop().time()
        ticks = iter([original_time + 0.1 * i for i in range(1000)])

        async def fast_sleep(_: float) -> None:
            return None

        def fake_time() -> float:
            return next(ticks)

        monkeypatch.setattr(asyncio, "sleep", fast_sleep)
        loop = asyncio.get_event_loop()
        monkeypatch.setattr(loop, "time", fake_time)

        with pytest.raises(RuntimeError, match="never reported scanning"):
            await backend.start_background_rescan(start_height=0)

    @pytest.mark.asyncio
    async def test_start_background_rescan_requires_loaded_wallet(self) -> None:
        backend = DescriptorWalletBackend(wallet_name="test_rescan_unloaded")
        backend._wallet_loaded = False

        with pytest.raises(RuntimeError, match="Wallet not loaded"):
            await backend.start_background_rescan(start_height=0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [None, {"in_progress": False}])
    async def test_rescan_for_recovery_does_not_finish_from_idle_status(
        self, status: dict[str, bool] | None
    ) -> None:
        """Only the owned RPC response can complete a recovery rescan."""
        backend = DescriptorWalletBackend(wallet_name="test_recovery_status")
        backend._wallet_loaded = True
        backend._effective_rescan_height = AsyncMock(return_value=42)  # type: ignore[method-assign]
        rpc_started = asyncio.Event()
        release_rpc = asyncio.Event()
        status_checked = asyncio.Event()

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            assert method == "rescanblockchain"
            assert params == [42]
            rpc_started.set()
            await release_rpc.wait()
            return {"start_height": 42, "stop_height": 100}

        async def mock_status() -> dict[str, bool] | None:
            status_checked.set()
            return status

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]
        backend.get_rescan_status = mock_status  # type: ignore[method-assign]

        recovery_task = asyncio.create_task(backend.rescan_for_recovery())
        await rpc_started.wait()
        await status_checked.wait()
        assert recovery_task.done() is False

        release_rpc.set()
        await recovery_task

    @pytest.mark.asyncio
    async def test_rescan_for_recovery_reports_progress(self) -> None:
        backend = DescriptorWalletBackend(wallet_name="test_recovery_progress")
        backend._wallet_loaded = True
        backend._effective_rescan_height = AsyncMock(return_value=42)  # type: ignore[method-assign]
        release_rpc = asyncio.Event()
        observed_progress: list[float] = []

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            assert method == "rescanblockchain"
            await release_rpc.wait()
            return {"start_height": 42, "stop_height": 100}

        async def active_status() -> dict[str, float | bool]:
            return {"in_progress": True, "progress": 0.25}

        def record_progress(progress: float) -> None:
            observed_progress.append(progress)
            release_rpc.set()

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]
        backend.get_rescan_status = active_status  # type: ignore[method-assign]

        await backend.rescan_for_recovery(progress_callback=record_progress)

        assert observed_progress == [0.25]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("rpc_error", "match"),
        [
            ("RPC error -1: Rescan aborted", "Rescan aborted"),
            (
                "RPC error -4: Wallet is currently rescanning. Abort existing rescan or wait.",
                "currently rescanning",
            ),
        ],
    )
    async def test_rescan_for_recovery_propagates_abort_and_conflict(
        self, rpc_error: str, match: str
    ) -> None:
        """An aborted or unrelated rescan cannot count as recovery success."""
        backend = DescriptorWalletBackend(wallet_name="test_recovery_rejected")
        backend._wallet_loaded = True
        backend._effective_rescan_height = AsyncMock(return_value=42)  # type: ignore[method-assign]
        backend._rpc_call = AsyncMock(side_effect=ValueError(rpc_error))  # type: ignore[method-assign]
        backend.get_rescan_status = AsyncMock(return_value=None)  # type: ignore[method-assign]

        with pytest.raises(ValueError, match=match):
            await backend.rescan_for_recovery()

    @pytest.mark.asyncio
    async def test_rescan_for_recovery_cancels_task_and_closes_client(self) -> None:
        backend = DescriptorWalletBackend(wallet_name="test_recovery_cancel")
        backend._wallet_loaded = True
        backend._effective_rescan_height = AsyncMock(return_value=42)  # type: ignore[method-assign]
        rpc_started = asyncio.Event()
        rpc_cancelled = asyncio.Event()
        never_complete = asyncio.Event()
        recovery_client = MagicMock()
        recovery_client.aclose = AsyncMock()

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            assert method == "rescanblockchain"
            rpc_started.set()
            try:
                await never_complete.wait()
            except asyncio.CancelledError:
                rpc_cancelled.set()
                raise

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]
        backend.get_rescan_status = AsyncMock(return_value=None)  # type: ignore[method-assign]

        with patch(
            "jmwallet.backends.descriptor_wallet.httpx.AsyncClient",
            return_value=recovery_client,
        ) as mock_async_client:
            recovery_task = asyncio.create_task(backend.rescan_for_recovery())
            await rpc_started.wait()
            recovery_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await recovery_task

        assert rpc_cancelled.is_set()
        recovery_client.aclose.assert_awaited_once()
        mock_async_client.assert_called_once_with(
            timeout=RECOVERY_RESCAN_TIMEOUT,
            auth=(backend.rpc_user, backend.rpc_password),
            trust_env=False,
        )

    @pytest.mark.asyncio
    async def test_rescan_for_recovery_floors_height_and_validates_range(self) -> None:
        backend = DescriptorWalletBackend(wallet_name="test_recovery_floor")
        backend._wallet_loaded = True
        backend.set_wallet_creation_height(800)

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "getblockchaininfo":
                return {"blocks": 900}
            if method == "rescanblockchain":
                assert params == [800]
                return {"start_height": 800, "stop_height": 900}
            raise AssertionError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]
        backend.get_rescan_status = AsyncMock(return_value=None)  # type: ignore[method-assign]

        await backend.rescan_for_recovery(start_height=0)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("rpc_result", "match"),
        [
            (None, "no completion range"),
            ({}, "missing start_height"),
            ({"start_height": True, "stop_height": 100}, "start_height"),
            ({"start_height": 42, "stop_height": True}, "stop_height"),
            ({"start_height": 41, "stop_height": 100}, "unexpected start_height"),
            ({"start_height": 42, "stop_height": 41}, "invalid completion range"),
        ],
    )
    async def test_rescan_for_recovery_rejects_malformed_result(
        self, rpc_result: Any, match: str
    ) -> None:
        backend = DescriptorWalletBackend(wallet_name="test_recovery_result")
        backend._wallet_loaded = True
        backend._effective_rescan_height = AsyncMock(return_value=42)  # type: ignore[method-assign]
        backend._rpc_call = AsyncMock(return_value=rpc_result)  # type: ignore[method-assign]
        backend.get_rescan_status = AsyncMock(return_value=None)  # type: ignore[method-assign]

        with pytest.raises(ValueError, match=match):
            await backend.rescan_for_recovery()

    @pytest.mark.asyncio
    async def test_recovery_requires_loaded_wallet(self) -> None:
        backend = DescriptorWalletBackend()
        backend._rpc_call = AsyncMock()
        with pytest.raises(RuntimeError, match="Wallet not loaded"):
            await backend.rescan_for_recovery()
        backend._rpc_call.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("reply", [None, {}, {"scanning": None}, {"scanning": "false"}])
    async def test_rescan_status_missing_or_malformed_is_unknown(self, reply: Any) -> None:
        backend = DescriptorWalletBackend()
        backend._wallet_loaded = True
        backend._rpc_call = AsyncMock(return_value=reply)
        assert await backend.get_rescan_status() is None

    @pytest.mark.asyncio
    async def test_rescan_status_not_scanning(self) -> None:
        """Test rescan status when not scanning."""
        backend = DescriptorWalletBackend(wallet_name="test_status")
        backend._wallet_loaded = True

        backend._rpc_call = make_mock_rpc(
            {"getwalletinfo": {"scanning": False, "walletname": "test_wallet"}},
            strict=False,
            default={},
        )

        status = await backend.get_rescan_status()

        assert status is not None
        assert status["in_progress"] is False

    @pytest.mark.asyncio
    async def test_rescan_status_while_scanning(self) -> None:
        """Test rescan status during active scan."""
        backend = DescriptorWalletBackend(wallet_name="test_scanning")
        backend._wallet_loaded = True

        backend._rpc_call = make_mock_rpc(
            {
                "getwalletinfo": {
                    "scanning": {"duration": 120, "progress": 0.45},
                    "walletname": "test_wallet",
                }
            },
            strict=False,
            default={},
        )

        status = await backend.get_rescan_status()

        assert status is not None
        assert status["in_progress"] is True
        assert status["progress"] == 0.45
        assert status["duration"] == 120

    @pytest.mark.asyncio
    async def test_wait_for_known_rescan_requires_explicit_completion(self) -> None:
        """An unavailable status must not look like completion for a known scan."""
        backend = DescriptorWalletBackend(wallet_name="test_known_rescan")
        backend._wallet_loaded = True
        backend.get_rescan_status = AsyncMock(  # type: ignore[method-assign]
            side_effect=[None, {"in_progress": False}]
        )

        completed = await backend.wait_for_rescan_complete(
            poll_interval=0.01,
            timeout=1.0,
            assume_started=True,
        )

        assert completed is True
        assert backend.get_rescan_status.await_count == 2

    @pytest.mark.asyncio
    async def test_import_with_smart_scan_and_background_rescan(self) -> None:
        """import_descriptors triggers the rescan kick when configured."""
        backend = DescriptorWalletBackend(wallet_name="test_smart_background")
        backend._wallet_loaded = True

        rpc_calls: list[tuple[str, list[Any] | None]] = []

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            rpc_calls.append((method, params))
            if method == "getblockchaininfo":
                return {"blocks": 100_000, "headers": 100_000}
            elif method == "getblockhash":
                return "00000000hash"
            elif method == "getblock":
                return {"time": 1700000000}
            elif method == "importdescriptors":
                return [{"success": True}]
            elif method == "rescanblockchain":
                # Simulate the long-running RPC.
                raise httpx.TimeoutException("rescan running server-side")
            elif method == "getwalletinfo":
                return {"scanning": {"progress": 0.0, "duration": 0}}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        result = await backend.import_descriptors(
            descriptors=[
                {
                    "desc": "wpkh([fingerprint/84'/1'/0'/0/0]xpub...)#checksum",
                    "active": True,
                    "range": [0, 999],
                    "timestamp": "now",
                }
            ],
            smart_scan=True,
            background_full_rescan=True,
        )

        # Should have called getblockchaininfo for smart scan and
        # rescanblockchain to kick off the background rescan.
        method_names = [call[0] for call in rpc_calls]
        assert "getblockchaininfo" in method_names
        assert "rescanblockchain" in method_names
        assert result["background_rescan_started"] is True

    @pytest.mark.asyncio
    async def test_wait_for_rescan_complete_race_condition(self) -> None:
        """Test that wait_for_rescan_complete handles the race condition where
        getwalletinfo.scanning reports False before the rescan has actually started.

        Without the fix, the method would return True immediately on the first
        poll, before the rescan had even begun.  With the fix, it waits until
        it observes at least one in_progress=True poll, or a grace period.
        """
        backend = DescriptorWalletBackend(wallet_name="test_race")
        backend._wallet_loaded = True

        # Simulate: first 2 polls return not-scanning (rescan hasn't started),
        # then 2 polls return in-progress, then back to not-scanning (done).
        call_count = 0

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            nonlocal call_count
            if method == "getwalletinfo":
                call_count += 1
                if call_count <= 2:
                    # Not yet started
                    return {"scanning": False, "walletname": "test_race"}
                elif call_count <= 4:
                    # Scanning in progress
                    progress = 0.5 if call_count == 3 else 0.9
                    return {
                        "scanning": {"duration": 10, "progress": progress},
                        "walletname": "test_race",
                    }
                else:
                    # Done
                    return {"scanning": False, "walletname": "test_race"}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        result = await backend.wait_for_rescan_complete(
            poll_interval=0.01,  # Very fast polling for test
            timeout=5.0,
        )

        assert result is True
        # Should have polled multiple times -- at least 5 (2 not started +
        # 2 in progress + 1 done).
        assert call_count >= 5

    @pytest.mark.asyncio
    async def test_wait_for_rescan_complete_never_starts(self) -> None:
        """If the rescan never starts within the grace period, wait should
        return True (assuming it completed very quickly or was never needed)."""
        backend = DescriptorWalletBackend(wallet_name="test_never_starts")
        backend._wallet_loaded = True

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "getwalletinfo":
                return {"scanning": False, "walletname": "test_never"}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        result = await backend.wait_for_rescan_complete(
            poll_interval=0.01,
            timeout=60.0,
            startup_grace_period=0.1,  # Short grace period for testing
        )
        assert result is True

    @pytest.mark.asyncio
    async def test_wait_for_rescan_complete_timeout(self) -> None:
        """Test that wait_for_rescan_complete respects timeout."""
        backend = DescriptorWalletBackend(wallet_name="test_timeout")
        backend._wallet_loaded = True

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "getwalletinfo":
                # Always scanning (never finishes)
                return {
                    "scanning": {"duration": 999, "progress": 0.01},
                    "walletname": "test_timeout",
                }
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        result = await backend.wait_for_rescan_complete(
            poll_interval=0.01,
            timeout=0.15,
        )
        assert result is False


# =============================================================================
# Fidelity Bond Sync Tests
# =============================================================================


class TestFidelityBondSync:
    """Tests for syncing fidelity bonds with descriptor wallet backend."""

    @pytest.mark.asyncio
    async def test_sync_with_fidelity_bonds(self) -> None:
        """Test that sync_with_descriptor_wallet correctly handles fidelity bond addresses."""
        from jmwallet.backends.base import UTXO
        from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend
        from jmwallet.wallet.service import WalletService

        # Create backend with mock
        backend = DescriptorWalletBackend(wallet_name="test_fb_sync")
        backend._wallet_loaded = True
        backend._descriptors_imported = True

        # Mock the bond address and UTXO
        bond_address = TEST_BOND_ADDRESS
        bond_locktime = TEST_BOND_LOCKTIME  # 2025-01-15 00:00:00 UTC
        bond_index = 0
        bond_value = 29890

        # Mock get_all_utxos to return both regular and bond UTXOs
        async def mock_get_all_utxos() -> list[UTXO]:
            return [
                # Regular wallet UTXO
                UTXO(
                    txid=TEST_FAKE_TXID,
                    vout=0,
                    value=100000,
                    address="bc1qregularaddress123",
                    confirmations=100,
                    scriptpubkey="0014regular",
                ),
                # Fidelity bond UTXO (P2WSH)
                UTXO(
                    txid="def456" * 10 + "de",
                    vout=1,
                    value=bond_value,
                    address=bond_address,
                    confirmations=50,
                    scriptpubkey="0020" + "a" * 64,  # P2WSH scriptPubKey
                ),
            ]

        backend.get_all_utxos = mock_get_all_utxos  # type: ignore[method-assign]

        # Create wallet service with test mnemonic
        test_mnemonic = TEST_MNEMONIC
        wallet = WalletService(
            mnemonic=test_mnemonic,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
        )

        # Sync with fidelity bond addresses
        fidelity_bond_addresses = [(bond_address, bond_locktime, bond_index)]
        result = await wallet.sync_with_descriptor_wallet(fidelity_bond_addresses)

        # Verify that the bond UTXO was found in mixdepth 0
        mixdepth_0_utxos = result.get(0, [])

        # Find the bond UTXO in the results
        bond_utxos = [u for u in mixdepth_0_utxos if u.address == bond_address]
        assert len(bond_utxos) == 1, f"Expected 1 bond UTXO, found {len(bond_utxos)}"

        bond_utxo = bond_utxos[0]
        assert bond_utxo.value == bond_value
        assert bond_utxo.locktime == bond_locktime
        assert bond_utxo.is_timelocked is True

    @pytest.mark.asyncio
    async def test_sync_without_fidelity_bonds(self) -> None:
        """Test that sync_with_descriptor_wallet works without fidelity bonds."""
        from jmwallet.backends.base import UTXO
        from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend
        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(wallet_name="test_no_fb")
        backend._wallet_loaded = True
        backend._descriptors_imported = True

        # Mock get_all_utxos to return regular UTXOs only
        async def mock_get_all_utxos() -> list[UTXO]:
            return [
                UTXO(
                    txid=TEST_FAKE_TXID,
                    vout=0,
                    value=100000,
                    address="bc1qregularaddress123",
                    confirmations=100,
                    scriptpubkey="0014regular",
                ),
            ]

        backend.get_all_utxos = mock_get_all_utxos  # type: ignore[method-assign]

        test_mnemonic = TEST_MNEMONIC
        wallet = WalletService(
            mnemonic=test_mnemonic,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
        )

        # Sync without fidelity bonds
        result = await wallet.sync_with_descriptor_wallet()

        # Should complete without error
        assert result is not None

    @pytest.mark.asyncio
    async def test_setup_descriptor_wallet_with_fidelity_bonds(self) -> None:
        """Test that setup_descriptor_wallet imports fidelity bond addresses."""
        from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend
        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(wallet_name="test_setup_fb")

        imported_descriptors: list[dict[str, Any]] = []

        async def mock_rpc(
            method: str,
            params: list[Any] | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "listwallets":
                return ["test_setup_fb"]
            elif method == "listdescriptors":
                return {"descriptors": []}  # No descriptors yet
            elif method == "importdescriptors":
                if params:
                    imported_descriptors.extend(params[0])
                return [{"success": True} for _ in params[0]] if params else []
            elif method == "getblockchaininfo":
                return {"blocks": 100000}
            return {}

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]
        backend._wallet_loaded = True

        test_mnemonic = TEST_MNEMONIC
        wallet = WalletService(
            mnemonic=test_mnemonic,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
        )

        # Setup with fidelity bond addresses
        bond_address = TEST_BOND_ADDRESS
        bond_locktime = TEST_BOND_LOCKTIME
        bond_index = 0
        fidelity_bond_addresses = [(bond_address, bond_locktime, bond_index)]

        await wallet.setup_descriptor_wallet(
            rescan=False,
            fidelity_bond_addresses=fidelity_bond_addresses,
            check_existing=False,
        )

        # Verify that bond address was imported
        imported_descs_strs = [str(d.get("desc", "")) for d in imported_descriptors]
        bond_desc_imported = any(bond_address in desc for desc in imported_descs_strs)
        assert bond_desc_imported, (
            f"Bond address {bond_address} not found in imported descriptors: {imported_descs_strs}"
        )

    @pytest.mark.asyncio
    async def test_sync_with_external_fidelity_bond(self) -> None:
        """Test that sync correctly handles external fidelity bonds (index=-1).

        External fidelity bonds are bonds created from cold storage wallets.
        They have index=-1 and are stored in the bond registry. They must be
        properly recognized during sync to avoid being counted as spendable funds.
        """
        from jmwallet.backends.base import UTXO
        from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend
        from jmwallet.wallet.service import WalletService

        # Create backend with mock
        backend = DescriptorWalletBackend(wallet_name="test_external_fb")
        backend._wallet_loaded = True
        backend._descriptors_imported = True

        # External fidelity bond address (from cold storage, not derived from this wallet)
        external_bond_address = "bc1qxhxgfy77xl7fzdc3ayx27n03fh6dctkgd6tlgufpvzjzzcpmklgs4sdxyl"
        external_bond_locktime = 1738368000  # 2026-02-01 00:00:00 UTC
        external_bond_index = -1  # -1 indicates external/cold storage bond
        external_bond_value = 29791

        # Mock get_all_utxos to return the external bond UTXO
        async def mock_get_all_utxos() -> list[UTXO]:
            return [
                # External fidelity bond UTXO (P2WSH)
                UTXO(
                    txid="external" * 7 + "ab",
                    vout=0,
                    value=external_bond_value,
                    address=external_bond_address,
                    confirmations=100,
                    scriptpubkey="0020" + "b" * 64,  # P2WSH scriptPubKey
                ),
            ]

        backend.get_all_utxos = mock_get_all_utxos  # type: ignore[method-assign]

        # Create wallet service with test mnemonic
        test_mnemonic = TEST_MNEMONIC
        wallet = WalletService(
            mnemonic=test_mnemonic,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
        )

        # Sync with external fidelity bond address (index=-1)
        fidelity_bond_addresses = [
            (external_bond_address, external_bond_locktime, external_bond_index)
        ]
        result = await wallet.sync_with_descriptor_wallet(fidelity_bond_addresses)

        # Verify that the external bond UTXO was found in mixdepth 0
        mixdepth_0_utxos = result.get(0, [])

        # Find the bond UTXO in the results
        bond_utxos = [u for u in mixdepth_0_utxos if u.address == external_bond_address]
        assert len(bond_utxos) == 1, f"Expected 1 bond UTXO, found {len(bond_utxos)}"

        bond_utxo = bond_utxos[0]
        assert bond_utxo.value == external_bond_value
        assert bond_utxo.locktime == external_bond_locktime
        assert bond_utxo.is_fidelity_bond is True
        assert bond_utxo.is_timelocked is True  # Alias should also work

        # Verify that the bond is NOT counted in get_balance_for_offers
        balance_for_offers = await wallet.get_balance_for_offers(0)
        assert balance_for_offers == 0, (
            f"External bond should NOT be included in offers balance, got {balance_for_offers}"
        )

        # Verify that get_fidelity_bond_balance correctly returns the bond value
        fb_balance = await wallet.get_fidelity_bond_balance(0)
        assert fb_balance == external_bond_value, (
            f"Expected FB balance {external_bond_value}, got {fb_balance}"
        )

    def test_find_address_path_checks_fidelity_bond_registry(self, tmp_path: Path) -> None:
        """Test that _find_address_path checks the fidelity bond registry.

        Regression test for bug: During wallet sync, fidelity bond addresses
        were flagged as "out of range" because _find_address_path only searched
        branches [0, 1] (external/internal), but fidelity bonds use branch 2.

        The fix checks the fidelity bond registry before doing expensive derivation.
        This avoids triggering unnecessary extended range searches (~40 seconds).
        """
        from unittest.mock import MagicMock, patch

        from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend
        from jmwallet.wallet.bond_registry import BondRegistry, FidelityBondInfo
        from jmwallet.wallet.service import FIDELITY_BOND_BRANCH, WalletService

        backend = DescriptorWalletBackend(wallet_name="test_find_fb")
        backend._wallet_loaded = True
        backend._descriptors_imported = True

        test_mnemonic = TEST_MNEMONIC

        # Create wallet with data_dir so it can access bond registry
        wallet = WalletService(
            mnemonic=test_mnemonic,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
            data_dir=tmp_path,
        )

        # Create a mock bond in the registry
        bond_address = TEST_BOND_ADDRESS
        bond_locktime = TEST_BOND_LOCKTIME
        bond_index = 0

        mock_bond = FidelityBondInfo(
            address=bond_address,
            locktime=bond_locktime,
            locktime_human="2025-01-15 00:00:00 UTC",
            index=bond_index,
            path="m/84'/0'/0'/2/0",
            pubkey="02" + "ab" * 32,
            witness_script_hex="0014" + "ab" * 20,
            network="mainnet",
            created_at="2025-01-01T00:00:00Z",
            txid=TEST_FAKE_TXID,
            vout=0,
            value=29890,
            confirmations=100,
        )
        mock_registry = MagicMock(spec=BondRegistry)
        mock_registry.get_bond_by_address.return_value = mock_bond

        # Patch load_registry to return our mock
        with patch("jmwallet.wallet.bond_registry.load_registry", return_value=mock_registry):
            # Clear address cache to ensure we're testing the registry lookup
            wallet.address_cache.clear()

            # Find the address path - should find it in registry without deriving
            result = wallet._find_address_path(bond_address)

            # Verify the result
            assert result is not None, "Should have found address in bond registry"
            assert result == (0, FIDELITY_BOND_BRANCH, bond_index), (
                f"Expected (0, {FIDELITY_BOND_BRANCH}, {bond_index}), got {result}"
            )

            # Verify the address was cached
            assert bond_address in wallet.address_cache
            assert wallet.address_cache[bond_address] == (0, FIDELITY_BOND_BRANCH, bond_index)

            # Verify the locktime was cached
            assert hasattr(wallet, "fidelity_bond_locktime_cache")
            assert wallet.fidelity_bond_locktime_cache[bond_address] == bond_locktime

            # Verify that registry lookup was called
            mock_registry.get_bond_by_address.assert_called_once_with(bond_address)

    def test_find_address_path_without_data_dir_skips_registry(self) -> None:
        """Test that _find_address_path skips registry lookup when data_dir is None."""
        from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend
        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(wallet_name="test_no_data_dir")
        backend._wallet_loaded = True

        test_mnemonic = TEST_MNEMONIC

        # Create wallet WITHOUT data_dir
        wallet = WalletService(
            mnemonic=test_mnemonic,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
            data_dir=None,  # No data_dir
        )

        # Clear cache
        wallet.address_cache.clear()

        # Try to find a non-existent address with max_scan=0 to avoid long derivation
        # This should return None without errors (not crash due to missing data_dir)
        result = wallet._find_address_path("bc1qnonexistent123", max_scan=0)

        # Should return None (not found, and no crash)
        assert result is None


# =============================================================================
# Address History Tests
# =============================================================================


class TestAddressHistory:
    """Tests for tracking address history including spent addresses."""

    @pytest.mark.asyncio
    async def test_get_addresses_with_history(self) -> None:
        """``get_addresses_with_history`` collects every wallet-owned address
        that has at least one receive entry in ``listsinceblock``."""
        backend = DescriptorWalletBackend(wallet_name="test_addr_history")
        backend._wallet_loaded = True

        mock_lsb = {
            "transactions": [
                {"address": "bc1qtest1", "category": "receive", "txid": "abc"},
                {"address": "bc1qtest2", "category": "receive", "txid": "def"},
                {"address": "bc1qsend", "category": "send", "txid": "ghi"},
                {"address": "bc1qtest3", "category": "receive", "txid": "jkl"},
            ],
            "lastblock": "00" * 32,
        }

        backend._rpc_call = make_mock_rpc(
            {"listsinceblock": mock_lsb},
            strict=False,
            default={"transactions": []},
        )

        addresses = await backend.get_addresses_with_history()

        # Send-category entries describe external recipients, not wallet
        # ownership, and must be ignored.
        assert addresses == {"bc1qtest1", "bc1qtest2", "bc1qtest3"}

    @pytest.mark.asyncio
    async def test_get_addresses_with_history_empty(self) -> None:
        """Empty ``listsinceblock`` -> empty set."""
        backend = DescriptorWalletBackend(wallet_name="test_empty_history")
        backend._wallet_loaded = True

        backend._rpc_call = make_mock_rpc(
            {"listsinceblock": {"transactions": [], "lastblock": "00" * 32}},
            strict=False,
            default={"transactions": []},
        )

        addresses = await backend.get_addresses_with_history()

        assert addresses == set()

    @pytest.mark.asyncio
    async def test_get_addresses_with_history_includes_change_addresses(self) -> None:
        """Change outputs landing on internal descriptors appear in
        ``listsinceblock`` (when called with ``include_change=true``) as
        ``category="receive"`` and must be picked up.

        This is the exact case the previous ``listreceivedbyaddress``
        implementation dropped: Core hard-codes ``fIncludeChange=false`` and
        silently omitted every change address, which caused already-funded
        deposit addresses to be reissued once their UTXO had been spent.
        """
        backend = DescriptorWalletBackend(wallet_name="test_change_history")
        backend._wallet_loaded = True

        mock_lsb = {
            "transactions": [
                {"address": "bc1qexternal", "category": "receive", "txid": "aaa"},
                {"address": "bc1qchange", "category": "receive", "txid": "bbb"},
            ],
            "lastblock": "00" * 32,
        }

        backend._rpc_call = make_mock_rpc(
            {"listsinceblock": mock_lsb},
            strict=False,
            default={"transactions": []},
        )

        addresses = await backend.get_addresses_with_history()

        assert addresses == {"bc1qexternal", "bc1qchange"}

    @pytest.mark.asyncio
    async def test_get_addresses_with_history_uses_listsinceblock_with_include_change(
        self,
    ) -> None:
        """The RPC must be called with ``include_change=True`` (5th param).

        Without this flag Bitcoin Core silently omits change-branch
        outputs, which is the JoinMarket deposit-reuse bug. We also
        verify only one RPC call is made (no skip-based pagination).
        """
        backend = DescriptorWalletBackend(wallet_name="test_lsb_params")
        backend._wallet_loaded = True

        call_log: list[tuple[str, list[Any]]] = []

        async def tracking_rpc(method: str, params: Any = None, *args: Any, **kwargs: Any) -> Any:
            call_log.append((method, params))
            if method == "listsinceblock":
                return {"transactions": [], "lastblock": "00" * 32}
            return None

        backend._rpc_call = tracking_rpc  # type: ignore[method-assign]

        await backend.get_addresses_with_history()

        # Exactly one listsinceblock call (no pagination loop).
        lsb_calls = [c for c in call_log if c[0] == "listsinceblock"]
        assert len(lsb_calls) == 1, f"expected 1 listsinceblock call, got {len(lsb_calls)}"

        # Params: [blockhash, target_confirmations, include_watchonly,
        #          include_removed, include_change]
        params = lsb_calls[0][1]
        assert params[0] == "", "must start from genesis (empty blockhash)"
        assert params[2] is True, "include_watchonly must be true"
        assert params[4] is True, "include_change must be true (critical for privacy)"

    @pytest.mark.asyncio
    async def test_get_addresses_with_history_rpc_error_raises(self) -> None:
        """RPC errors must propagate so callers refuse to downgrade
        persisted state from a partial / empty enumeration.

        The previous implementation logged a warning and returned
        whatever it had collected so far. That silently caused the
        sync layer to operate on a partial view of the address
        history, which is the privacy bug that this rewrite fixes.
        """
        backend = DescriptorWalletBackend(wallet_name="test_lsb_error")
        backend._wallet_loaded = True

        async def failing_rpc(method: str, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("simulated RPC failure")

        backend._rpc_call = failing_rpc  # type: ignore[method-assign]

        with pytest.raises(RuntimeError, match="simulated RPC failure"):
            await backend.get_addresses_with_history()

    @pytest.mark.asyncio
    async def test_get_addresses_with_history_skips_when_wallet_not_loaded(self) -> None:
        """During initial setup the wallet may not be loaded yet; ``listsinceblock``
        would error with -18, so we skip it and return an empty set."""
        backend = DescriptorWalletBackend(wallet_name="test_not_loaded")
        backend._wallet_loaded = False

        call_log: list[str] = []

        async def tracking_rpc(method: str, params: Any = None, *args: Any, **kwargs: Any) -> Any:
            call_log.append(method)
            return []

        backend._rpc_call = tracking_rpc  # type: ignore[method-assign]

        addresses = await backend.get_addresses_with_history()

        assert addresses == set()
        assert "listsinceblock" not in call_log

    @pytest.mark.asyncio
    async def test_address_has_history_true(self) -> None:
        """Non-zero ``getreceivedbyaddress`` -> ``True``."""
        backend = DescriptorWalletBackend(wallet_name="test_addr_recv_true")
        backend._wallet_loaded = True
        backend._rpc_call = make_mock_rpc(
            {"getreceivedbyaddress": 0.00012345},
            strict=False,
            default=0.0,
        )

        result = await backend.address_has_history("bc1qfunded")
        assert result is True

    @pytest.mark.asyncio
    async def test_address_has_history_false(self) -> None:
        """Zero ``getreceivedbyaddress`` -> ``False`` (no funding ever)."""
        backend = DescriptorWalletBackend(wallet_name="test_addr_recv_false")
        backend._wallet_loaded = True
        backend._rpc_call = make_mock_rpc(
            {"getreceivedbyaddress": 0.0},
            strict=False,
            default=0.0,
        )

        result = await backend.address_has_history("bc1qnever")
        assert result is False

    @pytest.mark.asyncio
    async def test_address_has_history_includes_mempool(self) -> None:
        """``getreceivedbyaddress`` must be called with ``minconf=0`` so we
        also catch addresses funded by an unconfirmed mempool tx (which
        still leaks the address publicly)."""
        backend = DescriptorWalletBackend(wallet_name="test_addr_recv_mempool")
        backend._wallet_loaded = True

        call_log: list[tuple[str, list[Any]]] = []

        async def tracking_rpc(method: str, params: Any = None, *args: Any, **kwargs: Any) -> Any:
            call_log.append((method, params))
            return 0.0

        backend._rpc_call = tracking_rpc  # type: ignore[method-assign]

        await backend.address_has_history("bc1qcheck")

        assert call_log == [("getreceivedbyaddress", ["bc1qcheck", 0])]

    @pytest.mark.asyncio
    async def test_address_has_history_rpc_error_returns_none(self) -> None:
        """RPC error -> ``None`` so callers can degrade to sync-only path
        rather than block indefinitely or fail closed."""
        backend = DescriptorWalletBackend(wallet_name="test_addr_recv_err")
        backend._wallet_loaded = True

        async def failing_rpc(method: str, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("bitcoind unreachable")

        backend._rpc_call = failing_rpc  # type: ignore[method-assign]

        result = await backend.address_has_history("bc1qfail")
        assert result is None

    @pytest.mark.asyncio
    async def test_address_has_history_returns_none_when_wallet_not_loaded(self) -> None:
        """No wallet -> cannot call ``getreceivedbyaddress``; signal unknown."""
        backend = DescriptorWalletBackend(wallet_name="test_addr_recv_unloaded")
        backend._wallet_loaded = False

        result = await backend.address_has_history("bc1qany")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_wallet_scan_status_idle(self) -> None:
        """When Core is not rescanning, ``getwalletinfo.scanning`` is ``False``
        and the diagnostic snapshot reports no active scan plus a
        descriptor-coverage timestamp."""
        backend = DescriptorWalletBackend(wallet_name="test_scan_status_idle")
        backend._wallet_loaded = True

        # Simulate a wallet that was set up via smart-scan: descriptors
        # were imported with a unix timestamp one year before "now". The
        # wallet has one historical transaction with a blocktime older
        # than the descriptor timestamp (e.g. a coin spent into the
        # wallet right after descriptor import).
        one_year_ago = 1_700_000_000
        first_tx_blocktime = one_year_ago + 7 * 24 * 3600  # 1 week later
        backend._rpc_call = make_mock_rpc(
            {
                "getwalletinfo": {
                    "scanning": False,
                    "txcount": 42,
                },
                "listdescriptors": {
                    "descriptors": [
                        {"active": True, "timestamp": one_year_ago, "desc": "wpkh(.../0/*)"},
                        {"active": True, "timestamp": one_year_ago, "desc": "wpkh(.../1/*)"},
                        # Inactive descriptors (legacy) should be ignored.
                        {"active": False, "timestamp": 1, "desc": "old"},
                    ]
                },
                "listsinceblock": {
                    "transactions": [
                        {"blocktime": first_tx_blocktime + 60, "txid": "b"},
                        {"blocktime": first_tx_blocktime, "txid": "a"},
                    ]
                },
            },
            strict=False,
            default={},
        )

        status = await backend.get_wallet_scan_status()

        assert status["scanning_in_progress"] is False
        assert status["scan_progress"] is None
        assert status["scan_duration_s"] is None
        assert status["txcount"] == 42
        assert status["birthtime"] == first_tx_blocktime
        assert status["oldest_descriptor_timestamp"] == one_year_ago

    @pytest.mark.asyncio
    async def test_get_wallet_scan_status_in_progress(self) -> None:
        """When Core is rescanning, the dict surfaces progress and duration
        from the ``scanning`` sub-object."""
        backend = DescriptorWalletBackend(wallet_name="test_scan_status_running")
        backend._wallet_loaded = True

        backend._rpc_call = make_mock_rpc(
            {
                "getwalletinfo": {
                    "scanning": {"duration": 120, "progress": 0.42},
                    "txcount": 0,
                },
                "listdescriptors": {"descriptors": []},
                "listsinceblock": {"transactions": []},
            },
            strict=False,
            default={},
        )

        status = await backend.get_wallet_scan_status()

        assert status["scanning_in_progress"] is True
        assert status["scan_progress"] == pytest.approx(0.42)
        assert status["scan_duration_s"] == 120
        # Empty wallet -> birthtime falls back to oldest descriptor (None
        # here because no active descriptors).
        assert status["birthtime"] is None

    @pytest.mark.asyncio
    async def test_get_wallet_scan_status_wallet_not_loaded(self) -> None:
        """Before the wallet is loaded, the RPCs would fail with -18; the
        method short-circuits with an unknown scan state."""
        backend = DescriptorWalletBackend(wallet_name="test_scan_status_unloaded")
        backend._wallet_loaded = False

        # Should never reach RPC - any call here would raise.
        async def boom(*_a: Any, **_kw: Any) -> Any:
            raise AssertionError("RPC should not be called when wallet is not loaded")

        backend._rpc_call = boom  # type: ignore[method-assign]

        status = await backend.get_wallet_scan_status()

        assert status["scanning_in_progress"] is None
        assert status["txcount"] == 0
        assert status["oldest_descriptor_timestamp"] is None

    @pytest.mark.asyncio
    async def test_get_wallet_scan_status_rpc_errors_are_non_fatal(self) -> None:
        """If individual RPCs fail (e.g. listdescriptors not available on a
        very old node), the method still returns a usable dict instead of
        raising."""
        backend = DescriptorWalletBackend(wallet_name="test_scan_status_partial")
        backend._wallet_loaded = True

        async def partial(method: str, *_a: Any, **_kw: Any) -> Any:
            if method == "getwalletinfo":
                return {"txcount": 7, "scanning": False}
            raise RuntimeError(f"{method} not supported")

        backend._rpc_call = partial  # type: ignore[method-assign]

        status = await backend.get_wallet_scan_status()

        assert status["txcount"] == 7
        assert status["oldest_descriptor_timestamp"] is None

    @pytest.mark.asyncio
    async def test_get_wallet_scan_status_reports_unknown_after_wallet_info_failure(self) -> None:
        backend = DescriptorWalletBackend(wallet_name="test_scan_status_unavailable")
        backend._wallet_loaded = True

        backend._rpc_call = AsyncMock(side_effect=RuntimeError("Core unavailable"))  # type: ignore[method-assign]

        status = await backend.get_wallet_scan_status()

        assert status["scanning_in_progress"] is None

    @pytest.mark.asyncio
    async def test_sync_populates_addresses_with_history(self) -> None:
        """Test that sync_with_descriptor_wallet populates addresses_with_history."""
        from jmwallet.backends.base import UTXO
        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(wallet_name="test_sync_history")
        backend._wallet_loaded = True
        backend._descriptors_imported = True

        # Address that HAS a UTXO
        addr_with_utxo = "bc1qcurrentutxo"
        # Address that WAS used but now has 0 balance (fully spent)
        addr_spent = "bc1qspentaddr"

        async def mock_get_all_utxos() -> list[UTXO]:
            return [
                UTXO(
                    txid=TEST_FAKE_TXID,
                    vout=0,
                    value=100000,
                    address=addr_with_utxo,
                    confirmations=100,
                    scriptpubkey="0014current",
                ),
            ]

        async def mock_get_addresses_with_history() -> set[str]:
            return {addr_with_utxo, addr_spent}

        backend.get_all_utxos = mock_get_all_utxos  # type: ignore[method-assign]
        backend.get_addresses_with_history = mock_get_addresses_with_history  # type: ignore

        test_mnemonic = TEST_MNEMONIC
        wallet = WalletService(
            mnemonic=test_mnemonic,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
        )

        # Pre-populate address cache with our test addresses
        # This simulates what _populate_address_cache would do for real addresses
        wallet.address_cache[addr_with_utxo] = (0, 0, 0)
        wallet.address_cache[addr_spent] = (0, 0, 1)

        await wallet.sync_with_descriptor_wallet()

        # Both addresses should be in addresses_with_history
        assert addr_with_utxo in wallet.addresses_with_history
        assert addr_spent in wallet.addresses_with_history

    @pytest.mark.asyncio
    async def test_is_address_mine_true(self) -> None:
        """``is_address_mine`` returns True when getaddressinfo reports ismine."""
        backend = DescriptorWalletBackend(wallet_name="test_ismine_true")
        backend._wallet_loaded = True
        backend._rpc_call = make_mock_rpc(
            {"getaddressinfo": {"ismine": True, "address": "bc1qmine"}},
        )
        assert await backend.is_address_mine("bc1qmine") is True

    @pytest.mark.asyncio
    async def test_is_address_mine_false(self) -> None:
        """``is_address_mine`` returns False for addresses Core does not own."""
        backend = DescriptorWalletBackend(wallet_name="test_ismine_false")
        backend._wallet_loaded = True
        backend._rpc_call = make_mock_rpc(
            {"getaddressinfo": {"ismine": False, "address": "bc1qexternal"}},
        )
        assert await backend.is_address_mine("bc1qexternal") is False

    @pytest.mark.asyncio
    async def test_is_address_mine_rpc_error_returns_false(self) -> None:
        """RPC failures are treated as 'not mine' to avoid expensive false-positive scans."""
        backend = DescriptorWalletBackend(wallet_name="test_ismine_err")
        backend._wallet_loaded = True

        async def boom(*args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("rpc down")

        backend._rpc_call = boom  # type: ignore[method-assign]
        assert await backend.is_address_mine("bc1qany") is False

    @pytest.mark.asyncio
    async def test_filter_mine_addresses_partitions_inputs(self) -> None:
        """``filter_mine_addresses`` returns only addresses with ismine=True."""
        backend = DescriptorWalletBackend(wallet_name="test_filter_mine")
        backend._wallet_loaded = True

        responses = {
            "bc1qmine_a": True,
            "bc1qexternal_b": False,
            "bc1qmine_c": True,
        }

        async def _mock_batch(
            calls: Any,
            client: Any = None,
            use_wallet: bool = True,
            chunk_size: int = 500,
        ) -> list[Any]:
            # Each call is ("getaddressinfo", [addr]); return ismine flag per
            # address from the canned response table.
            out: list[Any] = []
            for method, params in calls:
                assert method == "getaddressinfo"
                addr = params[0]
                out.append({"ismine": responses[addr]})
            return out

        backend._rpc_batch_call = _mock_batch  # type: ignore[method-assign]

        mine = await backend.filter_mine_addresses(list(responses.keys()))
        assert mine == {"bc1qmine_a", "bc1qmine_c"}

    @pytest.mark.asyncio
    async def test_rpc_batch_call_assembles_and_reorders_responses(self) -> None:
        """``_rpc_batch_call`` sends one JSON body and maps responses by id.

        Bitcoin Core is allowed to reorder JSON-RPC batch responses; the
        helper must map them back to input order so callers can zip results
        with their original call list.
        """
        backend = DescriptorWalletBackend(wallet_name="test_batch_rpc")
        backend._wallet_loaded = True

        captured_payloads: list[Any] = []

        class FakeResponse:
            def __init__(self, body: Any) -> None:
                self._body = body

            def json(self) -> Any:
                return self._body

            def raise_for_status(self) -> None:
                return None

        class FakeClient:
            async def post(self, url: str, json: Any) -> FakeResponse:
                captured_payloads.append(json)
                # Reverse the order to prove the helper doesn't assume
                # in-order responses, and include one per-call error.
                rev = []
                for entry in reversed(json):
                    if entry["params"][0] == "addr_err":
                        rev.append(
                            {
                                "jsonrpc": "2.0",
                                "id": entry["id"],
                                "error": {"code": -1, "message": "boom"},
                            }
                        )
                    else:
                        rev.append(
                            {
                                "jsonrpc": "2.0",
                                "id": entry["id"],
                                "result": {"ok": entry["params"][0]},
                            }
                        )
                return FakeResponse(rev)

        backend.client = FakeClient()  # type: ignore[assignment]

        calls = [
            ("getaddressinfo", ["addr_a"]),
            ("getaddressinfo", ["addr_err"]),
            ("getaddressinfo", ["addr_c"]),
        ]
        results = await backend._rpc_batch_call(calls)

        # Single HTTP POST regardless of N.
        assert len(captured_payloads) == 1
        # Result order matches input order even though server reversed.
        assert results[0] == {"ok": "addr_a"}
        assert isinstance(results[1], ValueError)
        assert "boom" in str(results[1])
        assert results[2] == {"ok": "addr_c"}

    @pytest.mark.asyncio
    async def test_rpc_batch_call_chunks_large_inputs(self) -> None:
        """Inputs larger than ``chunk_size`` are split into multiple HTTP POSTs."""
        backend = DescriptorWalletBackend(wallet_name="test_batch_chunk")
        backend._wallet_loaded = True

        post_count = 0

        class FakeResponse:
            def __init__(self, body: Any) -> None:
                self._body = body

            def json(self) -> Any:
                return self._body

            def raise_for_status(self) -> None:
                return None

        class FakeClient:
            async def post(self, url: str, json: Any) -> FakeResponse:
                nonlocal post_count
                post_count += 1
                return FakeResponse(
                    [{"jsonrpc": "2.0", "id": e["id"], "result": e["params"][0]} for e in json]
                )

        backend.client = FakeClient()  # type: ignore[assignment]

        calls = [("getaddressinfo", [f"addr_{i}"]) for i in range(750)]
        results = await backend._rpc_batch_call(calls, chunk_size=200)

        # ceil(750 / 200) = 4 HTTP POSTs.
        assert post_count == 4
        # All results preserved in input order.
        assert results == [f"addr_{i}" for i in range(750)]

    @pytest.mark.asyncio
    async def test_rpc_batch_call_rejects_cross_chunk_and_boolean_ids(self) -> None:
        """Only exact integer response IDs from the active chunk can fill a result slot."""
        backend = DescriptorWalletBackend(wallet_name="test_batch_chunk_ids")
        backend._wallet_loaded = True
        post_count = 0

        class FakeResponse:
            def __init__(self, body: Any) -> None:
                self._body = body

            def json(self) -> Any:
                return self._body

            def raise_for_status(self) -> None:
                return None

        class FakeClient:
            async def post(self, url: str, json: Any) -> FakeResponse:
                nonlocal post_count
                post_count += 1
                if post_count == 1:
                    # True is not an exact integer ID, and 2 belongs to the
                    # following chunk rather than this one.
                    return FakeResponse(
                        [
                            {"jsonrpc": "2.0", "id": True, "result": "boolean"},
                            {"jsonrpc": "2.0", "id": 2, "result": "cross-chunk"},
                        ]
                    )
                return FakeResponse([{"jsonrpc": "2.0", "id": 3, "result": "second"}])

        backend.client = FakeClient()  # type: ignore[assignment]

        results = await backend._rpc_batch_call(
            [("getaddressinfo", [f"addr_{index}"]) for index in range(4)], chunk_size=2
        )

        assert all(isinstance(results[index], ValueError) for index in (0, 1, 2))
        assert "dropped response for call 2" in str(results[2])
        assert results[3] == "second"

    @pytest.mark.asyncio
    async def test_batch_get_address_info_converts_errors_to_none(self) -> None:
        """Per-address RPC errors surface as ``None`` to match the single-call contract."""
        backend = DescriptorWalletBackend(wallet_name="test_batch_gai")
        backend._wallet_loaded = True

        async def _mock_batch(
            calls: Any,
            client: Any = None,
            use_wallet: bool = True,
            chunk_size: int = 500,
        ) -> list[Any]:
            out: list[Any] = []
            for _, params in calls:
                if params[0] == "bad":
                    out.append(ValueError("rpc error -5: invalid address"))
                else:
                    out.append({"ismine": True, "desc": "wpkh()"})
            return out

        backend._rpc_batch_call = _mock_batch  # type: ignore[method-assign]

        result = await backend.batch_get_address_info(["good_a", "bad", "good_b"])
        assert result[0] == {"ismine": True, "desc": "wpkh()"}
        assert result[1] is None
        assert result[2] == {"ismine": True, "desc": "wpkh()"}

    @pytest.mark.asyncio
    async def test_batch_get_address_info_empty_input_short_circuits(self) -> None:
        """Empty input must not issue any RPC."""
        backend = DescriptorWalletBackend(wallet_name="test_batch_empty")
        backend._wallet_loaded = True

        called = False

        async def _mock_batch(*args: Any, **kwargs: Any) -> list[Any]:
            nonlocal called
            called = True
            return []

        backend._rpc_batch_call = _mock_batch  # type: ignore[method-assign]

        result = await backend.batch_get_address_info([])
        assert result == []
        assert not called, "empty input must not trigger any RPC"

    @pytest.mark.asyncio
    async def test_sync_skips_extended_scan_for_external_addresses(self) -> None:
        """Counterparty addresses must NOT trigger an extended-range BIP32 scan.

        Defense-in-depth: ``listreceivedbyaddress`` is ismine-only, so under
        normal operation no counterparty address can reach this code path.
        This test pins the behavior anyway: if a non-ours address ever leaks
        into ``addresses_with_history`` (e.g. via a future RPC change or test
        seam), sync must short-circuit via ``getaddressinfo`` instead of
        triggering the ~5000-index BIP32 derivation scan that historically
        caused multi-second-per-address slowdowns in ``jm-wallet info``.
        """
        from unittest.mock import MagicMock

        from jmwallet.backends.base import UTXO
        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(wallet_name="test_skip_ext_scan")
        backend._wallet_loaded = True
        backend._descriptors_imported = True

        own_addr = "bc1qown"
        external_addr = "bc1qexternal_counterparty"

        async def mock_get_all_utxos() -> list[UTXO]:
            return [
                UTXO(
                    txid=TEST_FAKE_TXID,
                    vout=0,
                    value=100000,
                    address=own_addr,
                    confirmations=10,
                    scriptpubkey="0014own",
                ),
            ]

        async def mock_get_addresses_with_history() -> set[str]:
            # Defensive: simulate a future RPC change where a non-ours address
            # leaks through; ``listreceivedbyaddress`` itself never returns
            # counterparties, but the sync layer must still cope.
            return {own_addr, external_addr}

        get_info_calls: list[str] = []

        async def mock_get_address_info(address: str) -> dict[str, Any] | None:
            get_info_calls.append(address)
            # external address: not ours according to Bitcoin Core
            return {"ismine": address == own_addr, "address": address}

        async def mock_batch_get_address_info(
            addresses: Any,
        ) -> list[dict[str, Any] | None]:
            return [await mock_get_address_info(a) for a in addresses]

        backend.get_all_utxos = mock_get_all_utxos  # type: ignore[method-assign]
        backend.get_addresses_with_history = mock_get_addresses_with_history  # type: ignore[method-assign]
        backend.get_address_info = mock_get_address_info  # type: ignore[method-assign]
        backend.batch_get_address_info = mock_batch_get_address_info  # type: ignore[method-assign]

        wallet = WalletService(
            mnemonic=TEST_MNEMONIC,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
        )
        # Cache has own_addr (in current range) but NOT external_addr.
        wallet.address_cache[own_addr] = (0, 0, 0)

        # Spy on the extended-range scan: it must not be invoked for the external
        # address. (It may still be invoked zero times overall, which is what we
        # want.)
        wallet._find_address_path_extended = MagicMock(  # type: ignore[method-assign]
            return_value=None
        )

        await wallet.sync_with_descriptor_wallet()

        # get_address_info was consulted for the unknown address.
        assert external_addr in get_info_calls, (
            "get_address_info should have been called for the external address"
        )

        # Extended scan must NOT have been called for the external address.
        called_args = [c.args[0] for c in wallet._find_address_path_extended.call_args_list]
        assert external_addr not in called_args, (
            f"extended scan should be skipped for external addresses, got: {called_args}"
        )

        # Own address still tracked.
        assert own_addr in wallet.addresses_with_history
        # External never gets added (it isn't ours).
        assert external_addr not in wallet.addresses_with_history

    @pytest.mark.asyncio
    async def test_sync_skips_extended_scan_when_desc_missing(self) -> None:
        """ismine address with no/empty desc must NOT trigger the BIP32 fallback.

        Regression test for the CI hang in ``test_maker_bot_connect_directory``:
        when ``getaddressinfo`` returned ``ismine=True`` with an empty/missing
        ``desc`` (or returned ``None`` outright), the sync code was queuing the
        address for ``_find_address_path_extended``, a multi-second BIP32
        derivation scan. That stalled ``MakerBot.start()`` past the 10s test
        readiness window. If the address were truly one of our wpkh
        derivations, Core would have emitted a wpkh desc, so we skip instead.
        """
        from unittest.mock import MagicMock

        from jmwallet.backends.base import UTXO
        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(wallet_name="test_skip_no_desc")
        backend._wallet_loaded = True
        backend._descriptors_imported = True

        own_addr = "bc1qown"
        ismine_no_desc = "bc1qismine_but_no_desc"
        info_none_addr = "bc1qinfo_returns_none"

        async def mock_get_all_utxos() -> list[UTXO]:
            return [
                UTXO(
                    txid=TEST_FAKE_TXID,
                    vout=0,
                    value=100000,
                    address=own_addr,
                    confirmations=10,
                    scriptpubkey="0014own",
                ),
            ]

        async def mock_get_addresses_with_history() -> set[str]:
            return {own_addr, ismine_no_desc, info_none_addr}

        async def mock_get_address_info(address: str) -> dict[str, Any] | None:
            if address == ismine_no_desc:
                # ismine but desc field is empty (unusual but observed).
                return {"ismine": True, "desc": "", "address": address}
            if address == info_none_addr:
                # RPC failure path.
                return None
            return {"ismine": True, "desc": "wpkh([abcd/0/0]ff)#cs", "address": address}

        async def mock_batch_get_address_info(
            addresses: Any,
        ) -> list[dict[str, Any] | None]:
            return [await mock_get_address_info(a) for a in addresses]

        backend.get_all_utxos = mock_get_all_utxos  # type: ignore[method-assign]
        backend.get_addresses_with_history = mock_get_addresses_with_history  # type: ignore[method-assign]
        backend.get_address_info = mock_get_address_info  # type: ignore[method-assign]
        backend.batch_get_address_info = mock_batch_get_address_info  # type: ignore[method-assign]

        wallet = WalletService(
            mnemonic=TEST_MNEMONIC,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
        )
        wallet.address_cache[own_addr] = (0, 0, 0)

        # Spy on the slow BIP32 fallback — it must not be invoked.
        wallet._find_address_path_extended = MagicMock(  # type: ignore[method-assign]
            return_value=None
        )

        await wallet.sync_with_descriptor_wallet()

        wallet._find_address_path_extended.assert_not_called()


class TestDescriptorRangeUpgrade:
    """Tests for descriptor range detection and upgrade functionality."""

    @pytest.mark.asyncio
    async def test_get_descriptor_ranges(self) -> None:
        """Test getting descriptor ranges from wallet."""
        backend = DescriptorWalletBackend(wallet_name="test_ranges")
        backend._wallet_loaded = True

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "listdescriptors":
                return {
                    "descriptors": [
                        {
                            "desc": "wpkh(xpub.../0/*)#checksum",
                            "range": [0, 999],
                        },
                        {
                            "desc": "wpkh(xpub.../1/*)#checksum",
                            "range": [0, 999],
                        },
                        {
                            "desc": "addr(bc1q...)#checksum",
                            # No range for addr() descriptors
                        },
                    ]
                }
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        ranges = await backend.get_descriptor_ranges()

        assert len(ranges) == 2  # Only ranged descriptors
        assert ranges["wpkh(xpub.../0/*)"] == (0, 999)
        assert ranges["wpkh(xpub.../1/*)"] == (0, 999)

    @pytest.mark.asyncio
    async def test_get_max_descriptor_range(self) -> None:
        """Test getting maximum descriptor range."""
        backend = DescriptorWalletBackend(wallet_name="test_max_range")
        backend._wallet_loaded = True

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "listdescriptors":
                return {
                    "descriptors": [
                        {"desc": "wpkh(xpub.../0/*)#abc", "range": [0, 4999]},
                        {"desc": "wpkh(xpub.../1/*)#def", "range": [0, 2999]},
                    ]
                }
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        max_range = await backend.get_max_descriptor_range()

        assert max_range == 4999

    @pytest.mark.asyncio
    async def test_get_max_descriptor_range_empty(self) -> None:
        """Test max range returns default when no descriptors."""
        backend = DescriptorWalletBackend(wallet_name="test_empty_range")
        backend._wallet_loaded = True

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "listdescriptors":
                return {"descriptors": []}
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        max_range = await backend.get_max_descriptor_range()

        # The backend returns an inclusive end index.
        from jmwallet.backends.descriptor_wallet import DEFAULT_GAP_LIMIT

        assert max_range == DEFAULT_GAP_LIMIT - 1

    @pytest.mark.asyncio
    async def test_upgrade_descriptor_ranges(self) -> None:
        """Test upgrading descriptor ranges."""
        backend = DescriptorWalletBackend(wallet_name="test_upgrade")
        backend._wallet_loaded = True

        import_calls: list[dict] = []

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "getdescriptorinfo":
                desc = params[0] if params else ""
                return {"descriptor": f"{desc}#mockchecksum"}
            if method == "importdescriptors":
                import_calls.append({"method": method, "params": params})
                return [{"success": True}]
            if method == "listdescriptors":
                return {"descriptors": [{"desc": "test", "range": [0, 999]}]}
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        descriptors = [
            {"desc": "wpkh(xpub.../0/*)", "range": [0, 999]},
            {"desc": "wpkh(xpub.../1/*)", "range": [0, 999]},
        ]

        result = await backend.upgrade_descriptor_ranges(descriptors, 4999, rescan=False)

        assert result["success_count"] == 1
        assert len(import_calls) == 1

        # Check that ranges were updated
        imported = import_calls[0]["params"][0]
        assert imported[0]["range"] == [0, 4999]
        assert imported[1]["range"] == [0, 4999]

    @pytest.mark.asyncio
    async def test_import_descriptors_never_shrinks_existing_range(self) -> None:
        """Re-importing must include any existing range to avoid Core's
        "new range must include current range" rejection.

        Reproduces the deep-wallet regression where a previous partial-failure
        import left descriptors at divergent ranges (e.g. [0,2802], [0,1500],
        [0,1100]) and a subsequent setup at the default scan_range=1000 would
        request range [0,999], which Bitcoin Core rejects.
        """
        backend = DescriptorWalletBackend(wallet_name="test_no_shrink")
        backend._wallet_loaded = True

        # Existing per-descriptor ranges in Core (divergent due to prior
        # partial-failure history).
        existing = {
            "wpkh(xpub.../0/*)": [0, 2802],
            "wpkh(xpub.../1/*)": [0, 1500],
            "wpkh(xpub.../2/*)": [0, 1100],
            "wpkh(xpub.../3/*)": [0, 999],
        }

        import_calls: list[dict] = []

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "getdescriptorinfo":
                desc = params[0] if params else ""
                return {"descriptor": f"{desc}#mockchecksum"}
            if method == "listdescriptors":
                return {
                    "descriptors": [
                        {"desc": f"{d}#mockchecksum", "range": r} for d, r in existing.items()
                    ]
                }
            if method == "importdescriptors":
                import_calls.append({"method": method, "params": params})
                assert params is not None
                return [{"success": True} for _ in params[0]]
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        # Caller asks for the small default range [0, 999] for every descriptor.
        descriptors = [{"desc": d, "range": [0, 999], "internal": False} for d in existing]

        result = await backend.import_descriptors(descriptors, rescan=False)

        assert result["error_count"] == 0
        assert len(import_calls) == 1
        sent = import_calls[0]["params"][0]
        # Each request range must be expanded to include the existing range.
        assert sent[0]["range"] == [0, 2802]
        assert sent[1]["range"] == [0, 1500]
        assert sent[2]["range"] == [0, 1100]
        # Descriptors with no larger existing range keep the requested range.
        assert sent[3]["range"] == [0, 999]

    @pytest.mark.asyncio
    async def test_default_rpc_client_uses_generous_read_timeout(self) -> None:
        """Blocking RPCs (``listdescriptors``, ``listreceivedbyaddress``,
        ``rescanblockchain``) can take far longer than 30s on a busy node or
        slow host. The default client must use a generous read timeout so
        these calls complete instead of raising ``ReadTimeout``, which would
        trigger fallback paths with stale data (e.g. an empty descriptor
        range map causing Core to later reject the import with "new range
        must include current range").
        """
        backend = DescriptorWalletBackend(wallet_name="test_timeout_policy")
        try:
            timeout = backend.client.timeout
            # Connect timeout stays short so we still detect dead nodes.
            assert timeout.connect is not None and timeout.connect <= 30.0
            # Read timeout is generous (much larger than the previous 30s
            # default) so blocking RPCs do not spuriously time out.
            assert timeout.read is not None and timeout.read >= 300.0
        finally:
            await backend.close()

    @pytest.mark.asyncio
    async def test_import_descriptors_raises_when_existing_range_fetch_fails(self) -> None:
        """When ``listdescriptors`` fails before an import we cannot safely
        build a non-shrinking range. Surface a clear error instead of
        emitting a request Core will reject 14 minutes later with the cryptic
        "new range must include current range" message.
        """
        backend = DescriptorWalletBackend(wallet_name="test_prefetch_fail")
        backend._wallet_loaded = True

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "getdescriptorinfo":
                desc = params[0] if params else ""
                return {"descriptor": f"{desc}#mockchecksum"}
            if method == "listdescriptors":
                raise httpx.ReadTimeout("listdescriptors timed out")
            if method == "importdescriptors":
                pytest.fail("importdescriptors must not be called when prefetch fails")
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        descriptors = [{"desc": "wpkh(xpub.../0/*)", "range": [0, 999], "internal": False}]

        with pytest.raises(RuntimeError, match="non-shrinking import range"):
            await backend.import_descriptors(descriptors, rescan=False)

    @pytest.mark.asyncio
    async def test_import_descriptors_extends_when_requested_is_larger(self) -> None:
        """When requested range exceeds existing, the larger one wins."""
        backend = DescriptorWalletBackend(wallet_name="test_extend")
        backend._wallet_loaded = True

        import_calls: list[dict] = []

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "getdescriptorinfo":
                desc = params[0] if params else ""
                return {"descriptor": f"{desc}#mockchecksum"}
            if method == "listdescriptors":
                return {
                    "descriptors": [{"desc": "wpkh(xpub.../0/*)#mockchecksum", "range": [0, 500]}]
                }
            if method == "importdescriptors":
                import_calls.append({"method": method, "params": params})
                assert params is not None
                return [{"success": True} for _ in params[0]]
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        descriptors = [{"desc": "wpkh(xpub.../0/*)", "range": [0, 4999], "internal": False}]
        result = await backend.import_descriptors(descriptors, rescan=False)

        assert result["error_count"] == 0
        assert import_calls[0]["params"][0][0]["range"] == [0, 4999]

    def test_clamp_descriptor_range_helper(self) -> None:
        """clamp_descriptor_range caps the span at Bitcoin Core's limit.

        Core's ParseDescriptorRange rejects ranges where high >= low + 1000000
        ("Range is too large"). A [0, N] range therefore allows at most
        1,000,000 indices (high <= 999999).
        """
        from jmwallet.backends.descriptor_wallet import (
            MAX_DESCRIPTOR_RANGE,
            clamp_descriptor_range,
        )

        assert MAX_DESCRIPTOR_RANGE == 1_000_000
        # Below the limit is untouched.
        assert clamp_descriptor_range(0, 999) == (0, 999)
        # Exactly the largest accepted span (high == low + 999999) is kept.
        assert clamp_descriptor_range(0, 999_999) == (0, 999_999)
        # One past the limit is clamped down.
        assert clamp_descriptor_range(0, 1_000_000) == (0, 999_999)
        assert clamp_descriptor_range(0, 5_000_000) == (0, 999_999)
        # Clamping respects a non-zero low bound (span, not absolute index).
        assert clamp_descriptor_range(10, 10 + 5_000_000) == (10, 10 + 999_999)

    @pytest.mark.asyncio
    async def test_import_descriptors_clamps_oversized_range(self) -> None:
        """An oversized requested range is clamped before reaching Core.

        Reproduces the "Range is too large" bug: a [0, N] range with
        N >= 1000000 made every descriptor fail and left the wallet without
        coverage. The fix clamps the high bound to 999999 so the import
        succeeds at the largest range Core accepts.
        """
        backend = DescriptorWalletBackend(wallet_name="test_clamp_oversized")
        backend._wallet_loaded = True

        import_calls: list[dict] = []

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "getdescriptorinfo":
                desc = params[0] if params else ""
                return {"descriptor": f"{desc}#mockchecksum"}
            if method == "listdescriptors":
                return {"descriptors": []}
            if method == "importdescriptors":
                import_calls.append({"method": method, "params": params})
                assert params is not None
                return [{"success": True} for _ in params[0]]
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        descriptors = [{"desc": "wpkh(xpub.../0/*)", "range": [0, 9_999_999], "internal": False}]
        result = await backend.import_descriptors(descriptors, rescan=False)

        assert result["error_count"] == 0
        assert result["success_count"] == 1
        # The range actually sent to Core is clamped to the maximum span.
        assert import_calls[0]["params"][0][0]["range"] == [0, 999_999]

    @pytest.mark.asyncio
    async def test_import_descriptors_clamps_after_expansion(self) -> None:
        """Expanding to include an existing range never exceeds Core's limit.

        If a descriptor's existing range plus the requested range would span
        more than 1,000,000 indices, the result is still clamped so Core does
        not reject the import.
        """
        backend = DescriptorWalletBackend(wallet_name="test_clamp_expanded")
        backend._wallet_loaded = True

        import_calls: list[dict] = []

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "getdescriptorinfo":
                desc = params[0] if params else ""
                return {"descriptor": f"{desc}#mockchecksum"}
            if method == "listdescriptors":
                # Existing range already near the limit.
                return {
                    "descriptors": [
                        {"desc": "wpkh(xpub.../0/*)#mockchecksum", "range": [0, 999_999]}
                    ]
                }
            if method == "importdescriptors":
                import_calls.append({"method": method, "params": params})
                assert params is not None
                return [{"success": True} for _ in params[0]]
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        # Request a range that, expanded against the existing one, would exceed
        # the limit.
        descriptors = [{"desc": "wpkh(xpub.../0/*)", "range": [0, 2_000_000], "internal": False}]
        result = await backend.import_descriptors(descriptors, rescan=False)

        assert result["error_count"] == 0
        assert import_calls[0]["params"][0][0]["range"] == [0, 999_999]

    @pytest.mark.asyncio
    async def test_check_and_upgrade_descriptor_range_no_upgrade_needed(self) -> None:
        """Test that no upgrade happens when range is sufficient."""
        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(wallet_name="test_no_upgrade")
        backend._wallet_loaded = True
        backend._descriptors_imported = True

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "listdescriptors":
                return {
                    "descriptors": [
                        {"desc": "wpkh(xpub.../0/*)#abc", "range": [0, 999]},
                    ]
                }
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        test_mnemonic = TEST_MNEMONIC
        wallet = WalletService(
            mnemonic=test_mnemonic,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
        )

        # Set up addresses_with_history with low indices
        wallet.address_cache["bc1q_test1"] = (0, 0, 50)
        wallet.address_cache["bc1q_test2"] = (0, 1, 100)
        wallet.addresses_with_history = {"bc1q_test1", "bc1q_test2"}

        # Current range (999) > highest used (100) + gap_limit (100)
        upgraded = await wallet.check_and_upgrade_descriptor_range(gap_limit=100)

        assert upgraded is False

    @pytest.mark.asyncio
    async def test_check_and_upgrade_descriptor_range_upgrade_needed(self) -> None:
        """Test that upgrade happens when range is insufficient."""
        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(wallet_name="test_upgrade_needed")
        backend._wallet_loaded = True
        backend._descriptors_imported = True

        upgrade_called = False
        new_range_used = 0

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            nonlocal upgrade_called, new_range_used
            if method == "listdescriptors":
                return {
                    "descriptors": [
                        {"desc": "wpkh(xpub.../0/*)#abc", "range": [0, 999]},
                    ]
                }
            if method == "getdescriptorinfo":
                desc = params[0] if params else ""
                return {"descriptor": f"{desc}#mockchecksum"}
            if method == "importdescriptors":
                upgrade_called = True
                # Extract the new range
                if params and params[0]:
                    new_range_used = params[0][0].get("range", [0, 0])[1]
                return [{"success": True} for _ in (params[0] if params else [])]
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        test_mnemonic = TEST_MNEMONIC
        wallet = WalletService(
            mnemonic=test_mnemonic,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
        )

        # Set up addresses_with_history with HIGH indices (beyond current range)
        wallet.address_cache["bc1q_high_idx"] = (0, 0, 950)
        wallet.addresses_with_history = {"bc1q_high_idx"}

        # With gap_limit=100, the inclusive end must reach 950 + 100 = 1050.
        # Current range is 999, so upgrade should be triggered
        upgraded = await wallet.check_and_upgrade_descriptor_range(gap_limit=100)

        assert upgraded is True
        assert upgrade_called is True
        assert new_range_used == 1050

    @pytest.mark.asyncio
    async def test_check_and_upgrade_descriptor_range_uses_configured_gap_limit(self) -> None:
        """The auto-expand buffer must default to the BIP44 gap limit (20),
        not the legacy hardcoded 100. With a small configured gap_limit the
        required inclusive range end is highest_used + gap_limit (issue #475 wiring)."""
        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(wallet_name="test_gap_limit_buffer")
        backend._wallet_loaded = True
        backend._descriptors_imported = True

        new_range_used = -1

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            nonlocal new_range_used
            if method == "listdescriptors":
                return {"descriptors": [{"desc": "wpkh(xpub.../0/*)#abc", "range": [0, 999]}]}
            if method == "getdescriptorinfo":
                desc = params[0] if params else ""
                return {"descriptor": f"{desc}#mockchecksum"}
            if method == "importdescriptors":
                if params and params[0]:
                    new_range_used = params[0][0].get("range", [0, 0])[1]
                return [{"success": True} for _ in (params[0] if params else [])]
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        # gap_limit=20 (the default); a used index of 1000 needs the inclusive
        # range end 1020. With the legacy hardcoded 100 buffer the end would be
        # 1100.
        wallet = WalletService(
            mnemonic=TEST_MNEMONIC,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
            gap_limit=20,
        )
        wallet.address_cache["bc1q_high_idx"] = (0, 0, 1000)
        wallet.addresses_with_history = {"bc1q_high_idx"}

        # Call with the wallet's configured gap_limit, as the sync path does.
        upgraded = await wallet.check_and_upgrade_descriptor_range(gap_limit=wallet.gap_limit)

        assert upgraded is True
        assert new_range_used == 1020

    @pytest.mark.asyncio
    async def test_populate_address_cache(self) -> None:
        """Test pre-populating address cache."""
        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(wallet_name="test_cache")
        backend._wallet_loaded = True

        test_mnemonic = TEST_MNEMONIC
        wallet = WalletService(
            mnemonic=test_mnemonic,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
        )

        # Should start empty
        assert len(wallet.address_cache) == 0

        # Populate the inclusive range [0, 10].
        await wallet._populate_address_cache(10)

        # 5 mixdepths * 2 branches * 11 indices = 110 addresses.
        assert len(wallet.address_cache) == 110

        # Verify addresses are properly cached
        addr = wallet.get_address(0, 0, 5)
        assert addr in wallet.address_cache
        assert wallet.address_cache[addr] == (0, 0, 5)

        range_end_addr = wallet.get_address(4, 1, 10)
        assert wallet.address_cache[range_end_addr] == (4, 1, 10)

        # A repeated or narrower request must not derive or resize anything.
        await wallet._populate_address_cache(9)
        assert len(wallet.address_cache) == 110

    @pytest.mark.asyncio
    async def test_sync_detects_spent_addresses_from_history(self) -> None:
        """Test that sync detects addresses with history even if empty and not cached.

        Regression test for bug: After importing a wallet, addresses that had
        received funds (now spent/empty) were shown as 'new' instead of 'used-empty'.

        The bug was that `get_addresses_with_history()` only added addresses to
        `addresses_with_history` if they were already in `address_cache`. If the
        cache wasn't populated far enough, spent addresses would be missed.

        The fix uses `_find_address_path()` which will derive and find addresses
        even if they're not in the initial cache.
        """
        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(wallet_name="test_spent_history")
        backend._wallet_loaded = True
        backend._descriptors_imported = True

        test_mnemonic = TEST_MNEMONIC
        wallet = WalletService(
            mnemonic=test_mnemonic,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
        )

        # Derive the address at index 1 (m/84'/0'/0'/0/1) - the address that was used
        spent_address = wallet.get_address(0, 0, 1)

        # Simulate scenario:
        # 1. Address cache is only populated to index 0 (e.g., small range)
        # 2. get_addresses_with_history() returns address at index 1 from node
        # 3. The address should still be tracked as having history

        # Clear the cache to simulate limited initial population
        wallet.address_cache.clear()
        # Only cache index 0
        wallet.get_address(0, 0, 0)

        # Verify the spent_address is NOT in cache (simulating the bug condition)
        assert spent_address not in wallet.address_cache

        # Mock RPC calls for sync
        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "listunspent":
                return []  # No UTXOs (everything was spent)
            if method == "getblockchaininfo":
                return {"blocks": 1000}
            if method == "listdescriptors":
                return {
                    "descriptors": [
                        {"desc": "wpkh(xpub.../0/*)#abc", "range": [0, 999]},
                    ]
                }
            if method == "listreceivedbyaddress":
                return []
            if method == "listtransactions":
                return [
                    {
                        "address": spent_address,
                        "category": "receive",
                        "txid": "a" * 64,
                    }
                ]
            if method == "listsinceblock":
                return {
                    "transactions": [
                        {
                            "address": spent_address,
                            "category": "receive",
                            "txid": "a" * 64,
                        }
                    ],
                    "lastblock": "00" * 32,
                }
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        # Run sync
        await wallet.sync_with_descriptor_wallet()

        # The spent address should now be in addresses_with_history
        # This is the bug we're testing - before the fix, it would NOT be added
        # because address_cache.get() would return None
        assert spent_address in wallet.addresses_with_history

        # Also verify it was added to the address_cache via _find_address_path
        assert spent_address in wallet.address_cache
        assert wallet.address_cache[spent_address] == (0, 0, 1)

        # Now verify the address shows as 'used-empty' not 'new'
        addresses = wallet.get_address_info_for_mixdepth(
            mixdepth=0,
            change=0,  # External addresses
            gap_limit=3,
            used_addresses=set(),
            history_addresses={},
        )

        # Find the address at index 1
        addr_1_info = next(a for a in addresses if a.index == 1)
        assert addr_1_info.status == "used-empty"
        assert addr_1_info.balance == 0

    @pytest.mark.asyncio
    async def test_sync_with_deep_history_wallet(self) -> None:
        """Test that sync handles wallets with deep history efficiently.

        This test simulates a wallet with a large transaction history where:
        1. Many addresses have been used across different indices
        2. The descriptor range is large (e.g., 5000)
        3. There are many addresses with history to process

        The test verifies that:
        - Sync completes without hanging
        - All addresses with history are tracked
        - Performance is reasonable (no O(n*m) explosion)
        """
        import time

        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(wallet_name="test_deep_history")
        backend._wallet_loaded = True
        backend._descriptors_imported = True

        test_mnemonic = TEST_MNEMONIC
        wallet = WalletService(
            mnemonic=test_mnemonic,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
        )

        # Pre-derive some addresses at high indices (simulating deep history)
        # In a real wallet, these might be at indices 2000, 3000, etc.
        high_index_addresses: list[str] = []
        for idx in [100, 500, 900]:
            addr = wallet.get_address(0, 0, idx)
            high_index_addresses.append(addr)

        # Clear cache to simulate fresh start
        wallet.address_cache.clear()

        # Track how many times expensive derivation is called
        derivation_count = 0
        original_get_address = wallet.get_address

        def counting_get_address(mixdepth: int, change: int, index: int) -> str:
            nonlocal derivation_count
            derivation_count += 1
            return original_get_address(mixdepth, change, index)

        wallet.get_address = counting_get_address  # type: ignore[method-assign]

        # Current descriptor range is [0, 999]
        current_range = 1000

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            if method == "listunspent":
                # Return a UTXO at index 900
                return [
                    {
                        "txid": "a" * 64,
                        "vout": 0,
                        "address": high_index_addresses[2],  # Index 900
                        "amount": 0.01,
                        "confirmations": 10,
                        "scriptPubKey": "0014" + "ab" * 20,
                    }
                ]
            if method == "listdescriptors":
                return {
                    "descriptors": [
                        {"desc": "wpkh(xpub.../0/*)#abc", "range": [0, current_range - 1]},
                        {"desc": "wpkh(xpub.../1/*)#def", "range": [0, current_range - 1]},
                    ]
                }
            if method == "listreceivedbyaddress":
                return []
            if method == "listtransactions":
                return [
                    {
                        "address": addr,
                        "category": "receive",
                        "txid": f"{i:064x}",
                    }
                    for i, addr in enumerate(high_index_addresses)
                ]
            if method == "listsinceblock":
                return {
                    "transactions": [
                        {
                            "address": addr,
                            "category": "receive",
                            "txid": f"{i:064x}",
                        }
                        for i, addr in enumerate(high_index_addresses)
                    ],
                    "lastblock": "00" * 32,
                }
            if method == "getdescriptorinfo":
                desc = params[0] if params else ""
                return {"descriptor": f"{desc}#mockchecksum"}
            if method == "importdescriptors":
                return [{"success": True}]
            if method == "getblockchaininfo":
                return {"blocks": 800000}
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        # Run sync and measure time
        start_time = time.time()
        await wallet.sync_with_descriptor_wallet()
        elapsed = time.time() - start_time

        # Verify all addresses with history were tracked
        for addr in high_index_addresses:
            assert addr in wallet.addresses_with_history, (
                f"Address at high index should be tracked: {addr}"
            )

        # The UTXO at index 900 should be found
        assert len(wallet.utxo_cache[0]) == 1
        assert wallet.utxo_cache[0][0].address == high_index_addresses[2]

        # Performance check: sync should complete in reasonable time
        # Address cache population for 1000 addresses takes ~4-5s on typical hardware
        # In the bug scenario, this could take minutes due to O(n*m) derivation
        assert elapsed < 15.0, f"Sync took too long: {elapsed:.2f}s"

        # Log derivation count for debugging
        # With proper caching, this should be ~= mixdepths * 2 * current_range
        # NOT mixdepths * 2 * current_range * num_addresses_to_check
        expected_derivations = 5 * 2 * current_range  # 10,000
        # Allow some overhead for additional lookups
        assert derivation_count < expected_derivations * 1.5, (
            f"Too many derivations: {derivation_count} (expected ~{expected_derivations})"
        )

    @pytest.mark.asyncio
    async def test_sync_with_very_large_range_upgrade(self) -> None:
        """Test that upgrading to a very large descriptor range doesn't hang.

        This test simulates a scenario where:
        1. Wallet initially has range [0, 999]
        2. History shows addresses used at very high indices
        3. Range needs to be upgraded significantly

        This is a regression test for the sync hanging issue reported by users
        with large wallets.
        """
        import time

        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(wallet_name="test_large_range")
        backend._wallet_loaded = True
        backend._descriptors_imported = True

        test_mnemonic = TEST_MNEMONIC
        wallet = WalletService(
            mnemonic=test_mnemonic,
            backend=backend,
            network="mainnet",
            mixdepth_count=5,
        )

        # Simulate a wallet that was used with the reference implementation
        # which might have addresses at very high indices
        # (reference impl uses different gap limit logic)

        # For this test, we'll have addresses at indices up to 2000
        # which is beyond the default range of 1000
        very_high_index = 2000
        high_index_address = wallet.get_address(0, 0, very_high_index)
        # Derive the matching compressed pubkey for the mocked getaddressinfo
        # descriptor; _resolve_descriptor_path verifies pubkey equality.
        high_index_pubkey_hex = (
            wallet.master_key.derive(f"{wallet.root_path}/0'/0/{very_high_index}")
            .get_public_key_bytes(compressed=True)
            .hex()
        )
        wallet.address_cache.clear()

        current_range = 1000
        upgrade_called = False
        new_range_after_upgrade = current_range

        async def mock_rpc_call(
            method: str,
            params: list | None = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            nonlocal upgrade_called, new_range_after_upgrade

            if method == "listunspent":
                return []  # No UTXOs
            if method == "listdescriptors":
                # Return current range (which gets updated after upgrade)
                range_end = new_range_after_upgrade - 1
                return {
                    "descriptors": [
                        {"desc": "wpkh(xpub.../0/*)#abc", "range": [0, range_end]},
                        {"desc": "wpkh(xpub.../1/*)#def", "range": [0, range_end]},
                    ]
                }
            if method == "listreceivedbyaddress":
                return []
            if method == "listtransactions":
                return [
                    {
                        "address": high_index_address,
                        "category": "receive",
                        "txid": "a" * 64,
                    }
                ]
            if method == "listsinceblock":
                return {
                    "transactions": [
                        {
                            "address": high_index_address,
                            "category": "receive",
                            "txid": "a" * 64,
                        }
                    ],
                    "lastblock": "00" * 32,
                }
            if method == "getdescriptorinfo":
                desc = params[0] if params else ""
                return {"descriptor": f"{desc}#mockchecksum"}
            if method == "importdescriptors":
                upgrade_called = True
                # Extract the new range from the import request
                if params and params[0]:
                    for req in params[0]:
                        if "range" in req:
                            new_range_after_upgrade = req["range"][1] + 1
                            break
                return [{"success": True} for _ in (params[0] if params else [])]
            if method == "getblockchaininfo":
                return {"blocks": 800000}
            if method == "getaddressinfo":
                # Simulate Bitcoin Core recognizing this as ours (it WAS imported
                # at this index in a prior wallet session, hence in history).
                # Real Core returns a fully-resolved wpkh descriptor for ismine
                # ranged derivations; the sync code uses that descriptor to
                # locate the (mixdepth, change, index) deterministically without
                # an O(mixdepths * 2 * range) BIP32 scan.
                addr = params[0] if params else ""
                if addr == high_index_address:
                    # Real Core returns the resolved-pubkey descriptor form
                    # ``wpkh([fp/change/index]<pubkey>)`` for ismine ranged
                    # derivations; the sync code parses that and verifies the
                    # pubkey against its own master key.
                    desc = f"wpkh([deadbeef/0/{very_high_index}]{high_index_pubkey_hex})#mockchk"
                    return {
                        "ismine": True,
                        "address": addr,
                        "desc": desc,
                    }
                return {"ismine": False, "address": addr}
            raise ValueError(f"Unexpected RPC: {method}")

        backend._rpc_call = mock_rpc_call  # type: ignore[method-assign]

        # Run sync and measure time
        start_time = time.time()
        await wallet.sync_with_descriptor_wallet()
        elapsed = time.time() - start_time

        # The high index address should be found and tracked
        # (after range upgrade)
        assert high_index_address in wallet.addresses_with_history

        # Range should have been upgraded to accommodate the high index
        assert upgrade_called, "Descriptor range should have been upgraded"
        # new range should be at least very_high_index + gap_limit + 1, using
        # the wallet's configured gap_limit (default 20, no longer hardcoded 100).
        assert new_range_after_upgrade >= very_high_index + wallet.gap_limit + 1

        # Performance: should complete in reasonable time
        # This test does two cache populations (initial 1000 + upgrade to 2101)
        # plus extended search, so allow up to 60 seconds
        # In the bug scenario (before fix), this would hang indefinitely
        assert elapsed < 60.0, f"Sync took too long: {elapsed:.2f}s (potential hang)"


# =============================================================================
# Wallet Auto-Reload Tests (Bitcoin Core restart resilience)
# =============================================================================


class TestWalletAutoReload:
    """Tests for automatic wallet reload when Bitcoin Core restarts.

    When Bitcoin Core is restarted, wallets are unloaded. The backend should
    detect RPC error -18 and transparently reload the wallet, then retry.
    """

    @pytest.mark.asyncio
    async def test_is_wallet_not_loaded_error_positive(self) -> None:
        """Test that _is_wallet_not_loaded_error detects error -18."""
        err = ValueError("RPC error -18: Requested wallet does not exist or is not loaded")
        assert DescriptorWalletBackend._is_wallet_not_loaded_error(err) is True

    @pytest.mark.asyncio
    async def test_is_wallet_not_loaded_error_negative(self) -> None:
        """Test that _is_wallet_not_loaded_error ignores other errors."""
        err = ValueError("RPC error -1: Something else went wrong")
        assert DescriptorWalletBackend._is_wallet_not_loaded_error(err) is False

    @pytest.mark.asyncio
    async def test_ensure_wallet_loaded_already_loaded(self) -> None:
        """Test _ensure_wallet_loaded when wallet is already in listwallets."""
        backend = DescriptorWalletBackend(wallet_name="test_wallet")
        backend._wallet_loaded = True

        calls: list[str] = []

        async def mock_rpc(
            method: str,
            params: Any = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            calls.append(method)
            if method == "listwallets":
                return ["test_wallet", "other_wallet"]
            raise ValueError(f"Unexpected: {method}")

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        result = await backend._ensure_wallet_loaded()

        assert result is True
        assert calls == ["listwallets"]

    @pytest.mark.asyncio
    async def test_ensure_wallet_loaded_reloads_after_restart(self) -> None:
        """Test _ensure_wallet_loaded reloads wallet after Bitcoin Core restart."""
        backend = DescriptorWalletBackend(wallet_name="test_wallet")
        backend._wallet_loaded = True

        calls: list[str] = []

        async def mock_rpc(
            method: str,
            params: Any = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            calls.append(method)
            if method == "listwallets":
                return []  # Wallet not loaded after restart
            if method == "loadwallet":
                return {"name": "test_wallet"}
            raise ValueError(f"Unexpected: {method}")

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        result = await backend._ensure_wallet_loaded()

        assert result is True
        assert calls == ["listwallets", "loadwallet"]

    @pytest.mark.asyncio
    async def test_ensure_wallet_loaded_fails_gracefully(self) -> None:
        """Test _ensure_wallet_loaded when Bitcoin Core is unreachable."""
        backend = DescriptorWalletBackend(wallet_name="test_wallet")
        backend._wallet_loaded = True

        async def mock_rpc(
            method: str,
            params: Any = None,
            client: Any = None,
            use_wallet: bool = True,
        ) -> Any:
            raise ConnectionError("Connection refused")

        backend._rpc_call = mock_rpc  # type: ignore[method-assign]

        result = await backend._ensure_wallet_loaded()

        assert result is False
        # _wallet_loaded should remain True so future calls still attempt RPC
        assert backend._wallet_loaded is True

    @pytest.mark.asyncio
    async def test_rpc_call_retries_on_wallet_not_loaded(self) -> None:
        """Test that _rpc_call automatically reloads wallet on error -18 and retries."""
        backend = DescriptorWalletBackend(wallet_name="test_wallet")
        backend._wallet_loaded = True

        call_log: list[tuple[str, str]] = []  # (method, url_type)

        async def mock_post(url: str, json: dict[str, Any]) -> Any:
            method = json["method"]
            url_type = "wallet" if "/wallet/" in url else "base"
            call_log.append((method, url_type))

            # First listunspent call: error -18 (wallet not loaded)
            if method == "listunspent" and len([c for c in call_log if c[0] == "listunspent"]) == 1:
                return _make_rpc_response(
                    json["id"],
                    error={
                        "code": -18,
                        "message": "Requested wallet does not exist or is not loaded",
                    },
                )

            # listwallets for reload check
            if method == "listwallets":
                return _make_rpc_response(json["id"], result=[])

            # loadwallet succeeds
            if method == "loadwallet":
                return _make_rpc_response(json["id"], result={"name": "test_wallet"})

            # Retry listunspent succeeds
            if method == "listunspent":
                return _make_rpc_response(json["id"], result=[])

            raise ValueError(f"Unexpected call: {method}")

        backend.client = _make_mock_http_client(mock_post)

        result = await backend._rpc_call("listunspent", [0, 9999999])

        assert result == []
        # Should have: listunspent (fail), listwallets, loadwallet, listunspent (success)
        methods = [c[0] for c in call_log]
        assert methods == ["listunspent", "listwallets", "loadwallet", "listunspent"]

    @pytest.mark.asyncio
    async def test_rpc_call_does_not_retry_non_wallet_errors(self) -> None:
        """Test that non-wallet errors are raised immediately without retry."""
        backend = DescriptorWalletBackend(wallet_name="test_wallet")
        backend._wallet_loaded = True

        call_count = 0

        async def mock_post(url: str, json: dict[str, Any]) -> Any:
            nonlocal call_count
            call_count += 1
            return _make_rpc_response(
                json["id"],
                error={"code": -1, "message": "Some other error"},
            )

        backend.client = _make_mock_http_client(mock_post)

        with pytest.raises(ValueError, match="RPC error -1"):
            await backend._rpc_call("listunspent", [0, 9999999])

        # Should only call once (no retry)
        assert call_count == 1

    @pytest.mark.asyncio
    async def test_rpc_call_does_not_retry_non_wallet_scoped_calls(self) -> None:
        """Test that use_wallet=False calls are not retried on error -18."""
        backend = DescriptorWalletBackend(wallet_name="test_wallet")
        backend._wallet_loaded = True

        call_count = 0

        async def mock_post(url: str, json: dict[str, Any]) -> Any:
            nonlocal call_count
            call_count += 1
            return _make_rpc_response(
                json["id"],
                error={"code": -18, "message": "Wallet not loaded"},
            )

        backend.client = _make_mock_http_client(mock_post)

        with pytest.raises(ValueError, match="RPC error -18"):
            await backend._rpc_call("getblockchaininfo", use_wallet=False)

        assert call_count == 1

    @pytest.mark.asyncio
    async def test_rpc_call_retries_only_once(self) -> None:
        """Test that the retry only happens once (no infinite loops)."""
        backend = DescriptorWalletBackend(wallet_name="test_wallet")
        backend._wallet_loaded = True

        call_log: list[str] = []

        async def mock_post(url: str, json: dict[str, Any]) -> Any:
            method = json["method"]
            call_log.append(method)

            # Both listunspent calls return -18
            if method == "listunspent":
                return _make_rpc_response(
                    json["id"],
                    error={"code": -18, "message": "Wallet not loaded"},
                )

            # Reload appears to succeed
            if method == "listwallets":
                return _make_rpc_response(json["id"], result=[])
            if method == "loadwallet":
                return _make_rpc_response(json["id"], result={"name": "test_wallet"})

            raise ValueError(f"Unexpected: {method}")

        backend.client = _make_mock_http_client(mock_post)

        with pytest.raises(ValueError, match="RPC error -18"):
            await backend._rpc_call("listunspent", [0, 9999999])

        # Should have: listunspent (fail), listwallets, loadwallet, listunspent (fail again)
        assert call_log == ["listunspent", "listwallets", "loadwallet", "listunspent"]

    @pytest.mark.asyncio
    async def test_rpc_call_raises_original_error_when_reload_fails(self) -> None:
        """Test that the original -18 error is raised when wallet reload fails."""
        backend = DescriptorWalletBackend(wallet_name="test_wallet")
        backend._wallet_loaded = True

        async def mock_post(url: str, json: dict[str, Any]) -> Any:
            method = json["method"]
            if method == "listunspent":
                return _make_rpc_response(
                    json["id"],
                    error={"code": -18, "message": "Wallet not loaded"},
                )
            if method == "listwallets":
                return _make_rpc_response(json["id"], result=[])
            if method == "loadwallet":
                return _make_rpc_response(
                    json["id"],
                    error={"code": -18, "message": "Wallet file not found"},
                )
            raise ValueError(f"Unexpected: {method}")

        backend.client = _make_mock_http_client(mock_post)

        with pytest.raises(ValueError, match="RPC error -18: Wallet not loaded"):
            await backend._rpc_call("listunspent", [0, 9999999])

        # _wallet_loaded remains True for future retry attempts
        assert backend._wallet_loaded is True

    @pytest.mark.asyncio
    async def test_get_utxos_recovers_after_bitcoind_restart(self) -> None:
        """Integration-style test: get_utxos recovers after Bitcoin Core restart."""
        backend = DescriptorWalletBackend(wallet_name="test_wallet")
        backend._wallet_loaded = True

        mock_utxos = [
            {
                "txid": "abc123",
                "vout": 0,
                "amount": 0.01,
                "address": "bc1qtest",
                "confirmations": 6,
                "scriptPubKey": "0014...",
            }
        ]

        first_attempt = True

        async def mock_post(url: str, json: dict[str, Any]) -> Any:
            nonlocal first_attempt
            method = json["method"]

            if method == "getblockchaininfo":
                return _make_rpc_response(json["id"], result={"blocks": 1000})

            if method == "listunspent":
                if first_attempt:
                    first_attempt = False
                    return _make_rpc_response(
                        json["id"],
                        error={
                            "code": -18,
                            "message": "Requested wallet does not exist or is not loaded",
                        },
                    )
                return _make_rpc_response(json["id"], result=mock_utxos)

            if method == "listwallets":
                return _make_rpc_response(json["id"], result=[])
            if method == "loadwallet":
                return _make_rpc_response(json["id"], result={"name": "test_wallet"})

            raise ValueError(f"Unexpected: {method}")

        backend.client = _make_mock_http_client(mock_post)

        utxos = await backend.get_utxos([])

        assert len(utxos) == 1
        assert utxos[0].txid == "abc123"
        assert utxos[0].value == 1_000_000


# ---------------------------------------------------------------------------
# Helpers for TestWalletAutoReload
# ---------------------------------------------------------------------------


class _MockResponse:
    """Minimal mock for httpx.Response."""

    def __init__(self, data: dict[str, Any], status_code: int = 200) -> None:
        self._data = data
        self.status_code = status_code

    def json(self) -> dict[str, Any]:
        return self._data

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("POST", "http://localhost"),
                response=self,  # type: ignore[arg-type]
            )


def _make_rpc_response(
    request_id: int,
    result: Any = None,
    error: dict[str, Any] | None = None,
) -> _MockResponse:
    """Create a mock RPC JSON response."""
    data: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id}
    if error:
        data["error"] = error
        return _MockResponse(data, status_code=500)
    data["result"] = result
    return _MockResponse(data)


def _make_mock_http_client(post_fn: Any) -> Any:
    """Create a mock httpx.AsyncClient with the given post function."""
    client = AsyncMock(spec=httpx.AsyncClient)
    client.post = post_fn
    return client


class TestSyncAllLazyInit:
    """``WalletService.sync_all`` should auto-run ``setup_descriptor_wallet``
    when the descriptor wallet has not been initialised yet.

    Production paths (jmwalletd.wallet_ops) call ``setup_descriptor_wallet``
    explicitly, but ad-hoc ``WalletService(...).sync()`` callers (tests,
    scripts) used to silently fall back to address scans against an unloaded
    wallet, which returned zero UTXOs. The lazy-init guard keeps the explicit
    path a no-op and rescues the implicit one.
    """

    @pytest.mark.asyncio
    async def test_sync_all_calls_setup_when_not_setup(self) -> None:
        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(
            rpc_url=TEST_RPC_URL,
            rpc_user=TEST_RPC_USER,
            rpc_password=TEST_RPC_PASSWORD,
            wallet_name="test_lazy_init",
        )
        wallet = WalletService(
            mnemonic=TEST_MNEMONIC,
            backend=backend,
            network="regtest",
            mixdepth_count=2,
            passphrase="",
        )

        backend.is_wallet_setup = AsyncMock(return_value=False)
        # Stub setup_descriptor_wallet on the WalletService to avoid driving
        # real Bitcoin Core RPC; we only assert it's invoked.
        setup_mock = AsyncMock(return_value=True)
        wallet.setup_descriptor_wallet = setup_mock  # type: ignore[method-assign]
        # Short-circuit the descriptor scan path so the test stays focused on
        # the lazy-init guard.
        wallet._sync_all_with_descriptors = AsyncMock(return_value={0: [], 1: []})  # type: ignore[method-assign]

        await wallet.sync_all()

        setup_mock.assert_awaited_once()
        await_args = setup_mock.await_args
        assert await_args is not None
        assert await_args.kwargs.get("rescan") is False

    @pytest.mark.asyncio
    async def test_sync_all_skips_setup_when_already_setup(self) -> None:
        from jmwallet.wallet.service import WalletService

        backend = DescriptorWalletBackend(
            rpc_url=TEST_RPC_URL,
            rpc_user=TEST_RPC_USER,
            rpc_password=TEST_RPC_PASSWORD,
            wallet_name="test_lazy_init_skip",
        )
        wallet = WalletService(
            mnemonic=TEST_MNEMONIC,
            backend=backend,
            network="regtest",
            mixdepth_count=2,
            passphrase="",
        )

        # Build the expected descriptors for this wallet
        expected_descriptors = []
        for mixdepth in range(2):
            xpub = wallet.get_account_xpub(mixdepth)
            for branch in [0, 1]:
                desc = f"wpkh({xpub}/{branch}/*)"
                expected_descriptors.append({"desc": f"{desc}#xxxxxxxx"})

        backend.is_wallet_setup = AsyncMock(return_value=True)
        backend.list_descriptors = AsyncMock(return_value=expected_descriptors)
        setup_mock = AsyncMock(return_value=True)
        wallet.setup_descriptor_wallet = setup_mock  # type: ignore[method-assign]
        wallet._sync_all_with_descriptors = AsyncMock(return_value={0: [], 1: []})  # type: ignore[method-assign]

        await wallet.sync_all()

        setup_mock.assert_not_awaited()


class _FakeRpcResponse:
    """Minimal httpx.Response stand-in for _rpc_call_inner tests."""

    def __init__(self, payload: Any, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> Any:
        return self._payload

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=None)  # type: ignore[arg-type]


class TestWalletScopedRpcRouting:
    """Regression tests: wallet-scoped RPCs must always target /wallet/<name>.

    The old code fell back to the base RPC URL whenever ``_wallet_loaded``
    was False (fresh backend instances that never ran ``setup_wallet``).
    On nodes with multiple loaded wallets Bitcoin Core answers
    ``RPC error -19: Multiple wallets are loaded``; on single-wallet nodes it
    silently serves the *wrong* wallet's data. Both broke ``get_transaction``
    (falling through to ``getrawtransaction``, which needs -txindex once the
    tx confirms) and stalled the tumbler's confirmation gate for 30 minutes
    per phase.
    """

    def _backend(self) -> DescriptorWalletBackend:
        return DescriptorWalletBackend(
            rpc_url=TEST_RPC_URL,
            rpc_user=TEST_RPC_USER,
            rpc_password=TEST_RPC_PASSWORD,
            wallet_name="routing_wallet",
        )

    @pytest.mark.asyncio
    async def test_wallet_scoped_call_targets_wallet_url_before_setup(self) -> None:
        backend = self._backend()
        assert backend._wallet_loaded is False
        backend.client.post = AsyncMock(  # type: ignore[method-assign]
            return_value=_FakeRpcResponse({"result": [], "error": None, "id": 1})
        )

        result = await backend._rpc_call("listunspent", [0, 9999999])

        assert result == []
        called_url = backend.client.post.await_args.args[0]
        assert called_url == f"{TEST_RPC_URL}/wallet/routing_wallet"

    @pytest.mark.asyncio
    async def test_node_scoped_call_targets_base_url(self) -> None:
        backend = self._backend()
        backend.client.post = AsyncMock(  # type: ignore[method-assign]
            return_value=_FakeRpcResponse({"result": 100, "error": None, "id": 1})
        )

        result = await backend._rpc_call("getblockcount", use_wallet=False)

        assert result == 100
        called_url = backend.client.post.await_args.args[0]
        assert called_url == TEST_RPC_URL

    @pytest.mark.asyncio
    async def test_wallet_not_loaded_triggers_on_demand_load_and_retry(self) -> None:
        """A -18 on a wallet-scoped call must attempt a load-on-demand and
        retry once, even when the backend never ran ``setup_wallet``."""
        backend = self._backend()
        responses = [
            _FakeRpcResponse(
                {
                    "result": None,
                    "error": {"code": -18, "message": "Requested wallet does not exist"},
                    "id": 1,
                }
            ),
            _FakeRpcResponse({"result": ["utxo"], "error": None, "id": 2}),
        ]
        backend.client.post = AsyncMock(side_effect=responses)  # type: ignore[method-assign]
        backend._ensure_wallet_loaded = AsyncMock(return_value=True)  # type: ignore[method-assign]

        result = await backend._rpc_call("listunspent")

        assert result == ["utxo"]
        backend._ensure_wallet_loaded.assert_awaited_once()
        # Both attempts targeted the wallet URL, never the base URL.
        urls = [call.args[0] for call in backend.client.post.await_args_list]
        assert urls == [f"{TEST_RPC_URL}/wallet/routing_wallet"] * 2

    @pytest.mark.asyncio
    async def test_batch_call_targets_wallet_url_before_setup(self) -> None:
        backend = self._backend()
        backend.client.post = AsyncMock(  # type: ignore[method-assign]
            return_value=_FakeRpcResponse([{"result": {}, "error": None, "id": 0}])
        )

        results = await backend._rpc_batch_call([("getaddressinfo", ["bcrt1qxyz"])])

        assert results == [{}]
        called_url = backend.client.post.await_args.args[0]
        assert called_url == f"{TEST_RPC_URL}/wallet/routing_wallet"

    @pytest.mark.asyncio
    async def test_ensure_wallet_loaded_marks_backend_loaded(self) -> None:
        """A wallet confirmed loaded in Core flips ``_wallet_loaded`` so
        wallet-scoped helpers stop early-returning on fresh instances."""
        backend = self._backend()
        backend._rpc_call = AsyncMock(return_value=["routing_wallet"])  # type: ignore[method-assign]

        assert await backend._ensure_wallet_loaded() is True
        assert backend._wallet_loaded is True

    @pytest.mark.asyncio
    async def test_ensure_wallet_loaded_failure_keeps_flag_false(self) -> None:
        backend = self._backend()

        async def rpc(method: str, params: list | None = None, **kwargs: Any) -> Any:
            if method == "listwallets":
                return []
            raise ValueError("RPC error -18: Wallet file not found")

        backend._rpc_call = AsyncMock(side_effect=rpc)  # type: ignore[method-assign]

        assert await backend._ensure_wallet_loaded() is False
        assert backend._wallet_loaded is False
