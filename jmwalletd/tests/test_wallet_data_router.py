"""Tests for jmwalletd.routers.wallet_data — wallet data query endpoints."""

from __future__ import annotations

import base64
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from fastapi.testclient import TestClient

from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend
from jmwallet.wallet.models import UTXOInfo
from jmwallet.wallet.service import WalletService
from jmwalletd.app import create_app
from jmwalletd.deps import get_daemon_state, set_daemon_state
from jmwalletd.state import DaemonState


@pytest.fixture
def authed_client(
    daemon_state_with_wallet: DaemonState,
) -> tuple[TestClient, str]:
    """TestClient with loaded wallet + valid auth token."""
    application = create_app(data_dir=daemon_state_with_wallet.data_dir)
    set_daemon_state(daemon_state_with_wallet)
    pair = daemon_state_with_wallet.token_authority.issue("test_wallet.jmdat")
    client = TestClient(application)
    return client, pair.token


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class TestWalletDisplay:
    def test_requires_auth(self, authed_client: tuple[TestClient, str]) -> None:
        client, _ = authed_client
        resp = client.get("/api/v1/wallet/test_wallet.jmdat/display")
        assert resp.status_code == 401

    def test_returns_display(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service

        # Mock the display-related methods
        ws.mixdepth_count = 5
        ws.get_address_info_for_mixdepth = Mock(return_value=[])

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/display",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["walletname"] == "test_wallet.jmdat"
        assert "walletinfo" in data
        ws.sync_with_registered_bonds.assert_awaited_once()

    def test_skips_sync_while_rescanning(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service

        state.rescanning = True
        ws.sync_with_registered_bonds.reset_mock()
        ws.mixdepth_count = 5
        ws.get_address_info_for_mixdepth = Mock(return_value=[])

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/display",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        ws.sync_with_registered_bonds.assert_not_awaited()


class TestWalletDisplayBalances:
    """Totals count every coin; available leaves out frozen and locked ones."""

    BTC = 100_000_000

    @pytest.fixture
    def wallet(self, authed_client: tuple[TestClient, str]) -> WalletService:
        """A real wallet holding 1 BTC and 2 BTC on two addresses of jar 0."""
        state = get_daemon_state()
        ws = WalletService(
            mnemonic=state.wallet_mnemonic,
            backend=DescriptorWalletBackend(wallet_name="test_wallet"),
            network="regtest",
            data_dir=state.data_dir,
        )
        ws.sync_with_registered_bonds = AsyncMock()  # type: ignore[method-assign]
        ws.utxo_cache = {md: [] for md in range(ws.mixdepth_count)}
        ws.utxo_cache[0] = [self._utxo(ws, index, (index + 1) * self.BTC) for index in range(2)]
        state.wallet_service = ws
        return ws

    @staticmethod
    def _utxo(ws: WalletService, index: int, value: int) -> UTXOInfo:
        return UTXOInfo(
            txid=f"{index + 1:064x}",
            vout=0,
            value=value,
            address=ws.get_address(0, 0, index),
            confirmations=6,
            scriptpubkey="0014" + "00" * 20,
            path=f"{ws.root_path}/0'/0/{index}",
            mixdepth=0,
        )

    @staticmethod
    def _walletinfo(authed_client: tuple[TestClient, str]) -> dict[str, Any]:
        client, token = authed_client
        resp = client.get("/api/v1/wallet/test_wallet.jmdat/display", headers=_auth_headers(token))
        assert resp.status_code == 200
        return resp.json()["walletinfo"]

    def test_frozen_coin_stays_in_the_total(
        self, authed_client: tuple[TestClient, str], wallet: WalletService
    ) -> None:
        wallet.freeze_utxo(wallet.utxo_cache[0][1].outpoint)

        info = self._walletinfo(authed_client)
        account = info["accounts"][0]
        branch = account["branches"][0]
        entries = {e["address"]: e for e in branch["entries"]}
        frozen = entries[wallet.utxo_cache[0][1].address]

        assert (info["total_balance"], info["available_balance"]) == ("3.00000000", "1.00000000")
        assert account["account_balance"] == "3.00000000"
        assert account["available_balance"] == "1.00000000"
        assert (branch["balance"], branch["available_balance"]) == ("3.00000000", "1.00000000")
        assert (frozen["amount"], frozen["available_balance"]) == ("2.00000000", "0.00000000")

    @pytest.mark.parametrize(
        ("locktime", "available"),
        [(4_102_444_800, "3.00000000"), (1_577_836_800, "8.00000000")],
        ids=["locked", "expired"],
    )
    def test_bond_is_available_once_its_lock_ends(
        self,
        authed_client: tuple[TestClient, str],
        wallet: WalletService,
        locktime: int,
        available: str,
    ) -> None:
        bond = self._utxo(wallet, 2, 5 * self.BTC)
        bond.locktime = locktime
        wallet.utxo_cache[0].append(bond)

        info = self._walletinfo(authed_client)

        assert (info["total_balance"], info["available_balance"]) == ("8.00000000", available)


class TestWalletDisplayWithHistory:
    """Verify that the display endpoint passes history data for address classification."""

    @patch("jmwalletd.routers.wallet_data.get_address_history_types", return_value={})
    def test_display_preserves_unsuccessful_output_roles(
        self, mock_get_history: MagicMock, authed_client: tuple[TestClient, str]
    ) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.mixdepth_count = 1
        ws.get_address_info_for_mixdepth = Mock(return_value=[])

        response = client.get(
            "/api/v1/wallet/test_wallet.jmdat/display", headers=_auth_headers(token)
        )

        assert response.status_code == 200
        mock_get_history.assert_called_once_with(
            state.data_dir,
            wallet_fingerprint=ws.wallet_fingerprint,
            preserve_flagged_roles=True,
        )

    @patch("jmwalletd.routers.wallet_data.get_address_history_types")
    @patch("jmwalletd.routers.wallet_data.get_used_addresses")
    def test_passes_history_data_to_address_info(
        self,
        mock_get_used: MagicMock,
        mock_get_history: MagicMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """The display endpoint should pass used_addresses and history_addresses."""
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service

        ws.mixdepth_count = 5
        ws.get_address_info_for_mixdepth = Mock(return_value=[])

        used = {"addr1", "addr2"}
        history = {"addr1": "cj_out", "addr2": "change"}
        mock_get_used.return_value = used
        mock_get_history.return_value = history

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/display",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200

        # Verify that history helpers were called with the data dir scoped to
        # the active wallet (issue #473: wallet_fingerprint isolation).
        mock_get_used.assert_called_once()
        used_args, used_kwargs = mock_get_used.call_args
        assert used_args == (state.data_dir,)
        assert "wallet_fingerprint" in used_kwargs

        mock_get_history.assert_called_once()
        hist_args, hist_kwargs = mock_get_history.call_args
        assert hist_args == (state.data_dir,)
        assert "wallet_fingerprint" in hist_kwargs

        # Verify get_address_info_for_mixdepth was called with history data.
        # It's called once for each (mixdepth, change) pair: 5 * 2 = 10 calls.
        assert ws.get_address_info_for_mixdepth.call_count == 10
        for call in ws.get_address_info_for_mixdepth.call_args_list:
            _, kwargs = call
            assert kwargs.get("used_addresses") == used
            assert kwargs.get("history_addresses") == history

    @patch("jmwalletd.routers.wallet_data.get_address_history_types")
    @patch("jmwalletd.routers.wallet_data.get_used_addresses")
    def test_empty_history_still_works(
        self,
        mock_get_used: MagicMock,
        mock_get_history: MagicMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """With no history, the display endpoint should still work."""
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service

        ws.mixdepth_count = 5
        ws.get_address_info_for_mixdepth = Mock(return_value=[])

        mock_get_used.return_value = set()
        mock_get_history.return_value = {}

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/display",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["walletname"] == "test_wallet.jmdat"

    def test_requires_auth(self, authed_client: tuple[TestClient, str]) -> None:
        client, _ = authed_client
        resp = client.get("/api/v1/wallet/test_wallet.jmdat/utxos")
        assert resp.status_code == 401

    def test_empty_utxos(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/utxos",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["utxos"] == []
        ws.sync_with_registered_bonds.assert_awaited_once()

    def test_utxos_skip_sync_while_rescanning(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service

        state.rescanning = True
        ws.sync_with_registered_bonds.reset_mock()

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/utxos",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        ws.sync_with_registered_bonds.assert_not_awaited()


class TestListUtxosFidelityBonds:
    """A funded fidelity bond must be returned by /utxos with a ``locktime``.

    JAM keys fidelity-bond detection off a truthy ``locktime`` field and parses
    the actual timestamp out of the ``path`` (``.../2/<index>:<locktime>``). If
    the bond is missing from the response (or the field is absent), the coins
    "disappear" from JAM. This guards both the presence of the bond UTXO and
    the legacy-compatible datetime formatting of the field.
    """

    def test_bond_utxo_surfaces_locktime(self, authed_client: tuple[TestClient, str]) -> None:
        from jmwallet.wallet.models import UTXOInfo

        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.mixdepth_count = 5

        # locktime 1748736000 == 2025-06-01 00:00:00 UTC (a 1st-of-month bond).
        bond_locktime = 1748736000
        bond = UTXOInfo(
            txid="aa" * 32,
            vout=0,
            value=200_000_000,
            address="bcrt1qbond",
            confirmations=10,
            scriptpubkey="0020" + "11" * 32,
            path=f"m/84'/1'/0'/2/0:{bond_locktime}",
            mixdepth=0,
            locktime=bond_locktime,
        )
        regular = UTXOInfo(
            txid="bb" * 32,
            vout=1,
            value=50_000_000,
            address="bcrt1qregular",
            confirmations=5,
            scriptpubkey="0014" + "22" * 20,
            path="m/84'/1'/1'/0/3",
            mixdepth=1,
        )
        ws.utxo_cache = {0: [bond], 1: [regular], 2: [], 3: [], 4: []}

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/utxos",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        utxos = {u["utxo"]: u for u in resp.json()["utxos"]}

        bond_entry = utxos[f"{'aa' * 32}:0"]
        # Legacy joinmarket-clientserver UTC datetime string format.
        assert bond_entry["locktime"] == "2025-06-01 00:00:00"
        # The path carries the parseable unix timestamp JAM extracts.
        assert bond_entry["path"].endswith(f":{bond_locktime}")
        assert bond_entry["mixdepth"] == 0

        # Regular UTXOs must not carry a locktime (field omitted / null).
        regular_entry = utxos[f"{'bb' * 32}:1"]
        assert regular_entry["locktime"] is None


class TestNewAddress:
    def test_requires_auth(self, authed_client: tuple[TestClient, str]) -> None:
        client, _ = authed_client
        resp = client.get("/api/v1/wallet/test_wallet.jmdat/address/new/0")
        assert resp.status_code == 401

    def test_get_new_address(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.mixdepth_count = 5
        ws.get_new_address_verified = AsyncMock(return_value="bcrt1qnewaddr123")

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/address/new/0",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["address"] == "bcrt1qnewaddr123"

    def test_get_new_address_calls_wallet_service_each_time(
        self, authed_client: tuple[TestClient, str]
    ) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.mixdepth_count = 5
        ws.get_new_address_verified = AsyncMock(side_effect=["bcrt1qaddr1", "bcrt1qaddr2"])

        resp1 = client.get(
            "/api/v1/wallet/test_wallet.jmdat/address/new/0",
            headers=_auth_headers(token),
        )
        resp2 = client.get(
            "/api/v1/wallet/test_wallet.jmdat/address/new/0",
            headers=_auth_headers(token),
        )

        assert resp1.status_code == 200
        assert resp2.status_code == 200
        assert resp1.json()["address"] == "bcrt1qaddr1"
        assert resp2.json()["address"] == "bcrt1qaddr2"
        assert ws.get_new_address_verified.call_count == 2

    def test_invalid_mixdepth(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.wallet_service.mixdepth_count = 5

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/address/new/99",
            headers=_auth_headers(token),
        )
        # Should return 400 for invalid mixdepth
        assert resp.status_code in (400, 422)

    def test_walletname_must_match_unlocked_wallet(
        self, authed_client: tuple[TestClient, str]
    ) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.wallet_service.mixdepth_count = 5

        resp = client.get(
            "/api/v1/wallet/other_wallet.jmdat/address/new/0",
            headers=_auth_headers(token),
        )
        # require_wallet_match intercepts before business logic: 404, not 400
        assert resp.status_code == 404


class TestGetSeed:
    def test_requires_auth(self, authed_client: tuple[TestClient, str]) -> None:
        client, _ = authed_client
        resp = client.get("/api/v1/wallet/test_wallet.jmdat/getseed")
        assert resp.status_code == 401

    def test_returns_seed(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.wallet_mnemonic = "abandon " * 11 + "about"

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/getseed",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["seedphrase"] == "abandon " * 11 + "about"

    def test_errors_when_no_mnemonic_set(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.wallet_mnemonic = ""

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/getseed",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 400
        assert "Seed phrase is not available" in resp.json()["message"]


class TestFreeze:
    def test_requires_auth(self, authed_client: tuple[TestClient, str]) -> None:
        client, _ = authed_client
        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze",
            json={"utxo-string": "abc:0", "freeze": True},
        )
        assert resp.status_code == 401

    def test_freeze_utxo(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.freeze_utxo = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze",
            json={"utxo-string": "abc123:0", "freeze": True},
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        ws.freeze_utxo.assert_called_once_with("abc123:0")

    def test_unfreeze_utxo(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.unfreeze_utxo = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze",
            json={"utxo-string": "abc123:0", "freeze": False},
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        ws.unfreeze_utxo.assert_called_once_with("abc123:0")


class TestFreezeBatch:
    """POST /freeze-batch — atomic batched freeze/unfreeze (issue #596)."""

    def test_requires_auth(self, authed_client: tuple[TestClient, str]) -> None:
        client, _ = authed_client
        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={"entries": [{"utxo-string": "abc:0", "freeze": True}]},
        )
        assert resp.status_code == 401

    def test_mixed_batch_forwards_pairs_in_order(
        self, authed_client: tuple[TestClient, str]
    ) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={
                "entries": [
                    {"utxo-string": "aa" * 32 + ":0", "freeze": True},
                    {"utxo-string": "bb" * 32 + ":1", "freeze": False},
                ]
            },
            headers=_auth_headers(token),
        )

        assert resp.status_code == 200
        ((changes,), _kwargs) = ws.set_utxos_frozen.call_args
        assert list(changes) == [
            ("aa" * 32 + ":0", True),
            ("bb" * 32 + ":1", False),
        ]

    def test_empty_batch_is_rejected(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={"entries": []},
            headers=_auth_headers(token),
        )

        assert resp.status_code == 422
        ws.set_utxos_frozen.assert_not_called()

    def test_duplicate_outpoint_is_rejected(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()
        outpoint = "aa" * 32 + ":0"

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={
                "entries": [
                    {"utxo-string": outpoint, "freeze": True},
                    {"utxo-string": outpoint, "freeze": False},
                ]
            },
            headers=_auth_headers(token),
        )

        assert resp.status_code == 400
        assert "Duplicate" in resp.json()["message"]
        ws.set_utxos_frozen.assert_not_called()

    def test_duplicate_outpoint_with_different_case_and_padding_is_rejected(
        self, authed_client: tuple[TestClient, str]
    ) -> None:
        """A raw-string dedup would miss this: same UTXO, different formatting."""
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={
                "entries": [
                    {"utxo-string": "AA" * 32 + ":0", "freeze": True},
                    {"utxo-string": "aa" * 32 + ":00", "freeze": False},
                ]
            },
            headers=_auth_headers(token),
        )

        assert resp.status_code == 400
        assert "Duplicate" in resp.json()["message"]
        ws.set_utxos_frozen.assert_not_called()

    def test_malformed_outpoint_is_rejected(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={"entries": [{"utxo-string": "not-an-outpoint", "freeze": True}]},
            headers=_auth_headers(token),
        )

        assert resp.status_code == 400
        ws.set_utxos_frozen.assert_not_called()

    def test_non_hex_txid_is_rejected(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={"entries": [{"utxo-string": "zz" * 32 + ":0", "freeze": True}]},
            headers=_auth_headers(token),
        )

        assert resp.status_code == 400
        ws.set_utxos_frozen.assert_not_called()

    def test_wrong_length_txid_is_rejected(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={"entries": [{"utxo-string": "aa" * 31 + ":0", "freeze": True}]},
            headers=_auth_headers(token),
        )

        assert resp.status_code == 400
        ws.set_utxos_frozen.assert_not_called()

    def test_negative_vout_is_rejected(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={"entries": [{"utxo-string": "aa" * 32 + ":-1", "freeze": True}]},
            headers=_auth_headers(token),
        )

        assert resp.status_code == 400
        ws.set_utxos_frozen.assert_not_called()

    def test_whitespace_padded_txid_is_rejected(
        self, authed_client: tuple[TestClient, str]
    ) -> None:
        """64 characters but only 62 are real hex -- bytes.fromhex() tolerates the
        embedded spaces and would silently accept this as a 31-byte txid."""
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={"entries": [{"utxo-string": "aa" * 31 + "  " + ":0", "freeze": True}]},
            headers=_auth_headers(token),
        )

        assert resp.status_code == 400
        ws.set_utxos_frozen.assert_not_called()

    def test_vout_above_uint32_max_is_rejected(self, authed_client: tuple[TestClient, str]) -> None:
        """vout must fit Bitcoin's uint32 range; 0xFFFFFFFF + 1 overflows it."""
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={"entries": [{"utxo-string": "aa" * 32 + ":4294967296", "freeze": True}]},
            headers=_auth_headers(token),
        )

        assert resp.status_code == 400
        ws.set_utxos_frozen.assert_not_called()

    def test_vout_at_uint32_max_is_accepted(self, authed_client: tuple[TestClient, str]) -> None:
        """0xFFFFFFFF itself is the boundary and must still be valid."""
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={"entries": [{"utxo-string": "aa" * 32 + ":4294967295", "freeze": True}]},
            headers=_auth_headers(token),
        )

        assert resp.status_code == 200
        ws.set_utxos_frozen.assert_called_once()

    def test_uppercase_and_padded_outpoint_is_normalized_before_applying(
        self, authed_client: tuple[TestClient, str]
    ) -> None:
        """A wrongly-cased/padded outpoint must still hit the canonical cached UTXO,
        not silently no-op under its raw key while the endpoint reports success."""
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={"entries": [{"utxo-string": "AA" * 32 + ":00", "freeze": True}]},
            headers=_auth_headers(token),
        )

        assert resp.status_code == 200
        ((changes,), _kwargs) = ws.set_utxos_frozen.call_args
        assert list(changes) == [("aa" * 32 + ":0", True)]

    def test_rejects_while_coinjoin_running(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.taker_running = True
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={"entries": [{"utxo-string": "aa" * 32 + ":0", "freeze": True}]},
            headers=_auth_headers(token),
        )

        assert resp.status_code == 400
        ws.set_utxos_frozen.assert_not_called()

    def test_batch_size_cap_is_enforced(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.set_utxos_frozen = Mock()
        entries = [{"utxo-string": f"{i:064x}:0", "freeze": True} for i in range(501)]

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/freeze-batch",
            json={"entries": entries},
            headers=_auth_headers(token),
        )

        assert resp.status_code == 422
        ws.set_utxos_frozen.assert_not_called()


class TestConfigGet:
    def test_requires_auth(self, authed_client: tuple[TestClient, str]) -> None:
        client, _ = authed_client
        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/configget",
            json={"section": "POLICY", "field": "tx_fees"},
        )
        assert resp.status_code == 401

    @patch("jmcore.settings.get_settings")
    def test_get_policy_tx_fees(
        self,
        mock_get_settings: MagicMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """tx_fees maps to wallet.default_fee_block_target via _POLICY_FIELD_MAP."""
        client, token = authed_client
        mock_wallet = MagicMock()
        mock_wallet.default_fee_block_target = 3
        mock_settings = MagicMock()
        mock_settings.wallet = mock_wallet
        mock_get_settings.return_value = mock_settings

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/configget",
            json={"section": "POLICY", "field": "tx_fees"},
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["configvalue"] == "3"

    @patch("jmcore.settings.get_settings")
    def test_get_policy_max_cj_fee_abs(
        self,
        mock_get_settings: MagicMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """max_cj_fee_abs maps to taker.max_cj_fee_abs via _POLICY_FIELD_MAP."""
        client, token = authed_client
        mock_taker = MagicMock()
        mock_taker.max_cj_fee_abs = 500
        mock_settings = MagicMock()
        mock_settings.taker = mock_taker
        mock_get_settings.return_value = mock_settings

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/configget",
            json={"section": "POLICY", "field": "max_cj_fee_abs"},
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["configvalue"] == "500"

    def test_get_policy_max_sweep_fee_change(
        self,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """max_sweep_fee_change returns value from settings and supports overrides."""
        client, token = authed_client
        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/configget",
            json={"section": "POLICY", "field": "max_sweep_fee_change"},
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["configvalue"] == "0.8"

        # Verify configset override works
        state = get_daemon_state()
        state.config_overrides["POLICY"] = {"max_sweep_fee_change": "0.5"}
        resp2 = client.post(
            "/api/v1/wallet/test_wallet.jmdat/configget",
            json={"section": "POLICY", "field": "max_sweep_fee_change"},
            headers=_auth_headers(token),
        )
        assert resp2.status_code == 200
        assert resp2.json()["configvalue"] == "0.5"

    def test_get_from_overrides(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.config_overrides["POLICY"] = {"tx_fees": "5000"}

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/configget",
            json={"section": "POLICY", "field": "tx_fees"},
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["configvalue"] == "5000"


class TestConfigSet:
    def test_set_config(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/configset",
            json={"section": "POLICY", "field": "tx_fees", "value": "7000"},
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        state = get_daemon_state()
        assert state.config_overrides["POLICY"]["tx_fees"] == "7000"


class TestTimelockAddress:
    @patch("jmwalletd.routers.wallet_data.save_registry")
    @patch("jmwalletd.routers.wallet_data.load_registry")
    def test_get_timelock_address(
        self,
        mock_load_registry: Mock,
        mock_save_registry: Mock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.get_fidelity_bond_address = Mock(return_value="bcrt1qfidelity123")
        mock_key = MagicMock()
        mock_key.get_public_key_bytes.return_value = bytes(33)
        ws.get_fidelity_bond_key = Mock(return_value=mock_key)
        ws.get_fidelity_bond_script = Mock(return_value=b"\x00" * 32)
        ws.network = "signet"
        ws.root_path = "m/84'/1'/0'"
        mock_registry = MagicMock()
        mock_registry.bonds = []
        mock_registry.get_bond_by_address.return_value = None
        mock_load_registry.return_value = mock_registry

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/address/timelock/new/2026-06",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        assert resp.json()["address"] == "bcrt1qfidelity123"
        # Check that it was called with the correct timenumber for 2026-06
        ws.get_fidelity_bond_address.assert_called_once()
        args = ws.get_fidelity_bond_address.call_args
        # 2026-06 -> timenumber 77 (months since Jan 2020)
        assert args[0][0] == 77  # timenumber is first arg
        # Check that the bond was saved to the registry
        mock_save_registry.assert_called_once()
        mock_registry.add_bond.assert_called_once()

    def test_invalid_date_format(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/address/timelock/new/invalid-date",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 400

    @pytest.mark.parametrize("lockdate", ["0000-01", "2019-12", "2100-01", "10000-01"])
    def test_date_out_of_range(self, authed_client: tuple[TestClient, str], lockdate: str) -> None:
        client, token = authed_client
        resp = client.get(
            f"/api/v1/wallet/test_wallet.jmdat/address/timelock/new/{lockdate}",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 400


class TestSignMessage:
    @patch("jmcore.crypto.bitcoin_message_hash")
    @patch("jmwalletd.routers.wallet_data.CKey")
    def test_sign_message_success(
        self,
        mock_privkey_cls: Mock,
        mock_hash: Mock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service

        # Setup mocks
        mock_hash.return_value = b"msg_hash"

        mock_pk_instance = Mock()
        compact_signature = bytes(range(64))
        recovery_id = 3
        mock_pk_instance.sign_compact.return_value = compact_signature, recovery_id
        mock_privkey_cls.return_value = mock_pk_instance

        # Wallet service mocks
        mock_key = Mock()
        mock_key.private_key = b"\x01" * 32
        mock_key.address = "bcrt1qaddr123"
        ws.get_key_for_address.return_value = mock_key
        # mock get_address to return the address needed for lookup
        ws.get_address.return_value = "bcrt1qaddr123"

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/signmessage",
            json={"hd_path": "m/84'/0'/0'/0/5", "message": "hello"},
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert base64.b64decode(data["signature"]) == bytes([31 + recovery_id]) + compact_signature
        assert data["address"] == "bcrt1qaddr123"
        assert data["message"] == "hello"
        mock_privkey_cls.assert_called_once_with(mock_key.private_key)
        mock_pk_instance.sign_compact.assert_called_once_with(mock_hash.return_value)

    def test_sign_message_invalid_path(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/signmessage",
            json={"hd_path": "short/path", "message": "hello"},
            headers=_auth_headers(token),
        )
        assert resp.status_code == 400

    def test_sign_message_key_not_found(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service
        ws.get_address.return_value = "addr1"
        ws.get_key_for_address.return_value = None

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/signmessage",
            json={"hd_path": "m/84'/0'/0'/0/5", "message": "hello"},
            headers=_auth_headers(token),
        )
        assert resp.status_code == 400


class TestRescan:
    def test_rescan_success(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/rescanblockchain/0",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200

    def test_rescan_not_supported(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        ws = state.wallet_service

        # Remove the rescan interface from the backend mock
        ws.backend = Mock(spec=object)

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/rescanblockchain/0",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 400

    def test_requires_auth(self, authed_client: tuple[TestClient, str]) -> None:
        client, _ = authed_client
        resp = client.get("/api/v1/wallet/test_wallet.jmdat/rescanblockchain/0")
        assert resp.status_code == 401

    def test_rescan_info(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.rescanning = False
        state.rescan_progress = 0.0

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/getrescaninfo",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["rescanning"] is False

    def test_rescan_info_reports_last_failure(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.rescanning = False
        state.rescan_error = "block data unavailable"

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/getrescaninfo",
            headers=_auth_headers(token),
        )

        assert resp.status_code == 200
        assert resp.json() == {
            "rescanning": False,
            "progress": None,
            "error": "block data unavailable",
        }

    def test_rescan_info_reports_core_progress(self, authed_client: tuple[TestClient, str]) -> None:
        """Progress comes from Bitcoin Core's getwalletinfo, not the stale
        daemon-side counter (issue #550)."""
        client, token = authed_client
        state = get_daemon_state()
        state.rescanning = True
        state.rescan_progress = 0.0
        state.wallet_service.backend.get_rescan_status = AsyncMock(
            return_value={"in_progress": True, "progress": 0.42, "duration": 17}
        )

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/getrescaninfo",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["rescanning"] is True
        assert data["progress"] == 0.42

    def test_rescan_info_true_when_core_scans_despite_stale_flag(
        self, authed_client: tuple[TestClient, str]
    ) -> None:
        """Even if the daemon-side flag went stale (issue #551), Core's
        scanning state wins."""
        client, token = authed_client
        state = get_daemon_state()
        state.rescanning = False
        state.wallet_service.backend.get_rescan_status = AsyncMock(
            return_value={"in_progress": True, "progress": 0.788, "duration": 388}
        )

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/getrescaninfo",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["rescanning"] is True
        assert data["progress"] == 0.788

    def test_rescan_info_falls_back_to_daemon_flag_on_rpc_error(
        self, authed_client: tuple[TestClient, str]
    ) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.rescanning = True
        state.rescan_progress = 0.1
        state.wallet_service.backend.get_rescan_status = AsyncMock(
            side_effect=RuntimeError("rpc down")
        )

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/getrescaninfo",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["rescanning"] is True
        assert data["progress"] == 0.1


class TestRunRescan:
    """Unit tests for the background rescan driver coroutine."""

    async def test_duplicate_request_reuses_active_tracking_task(
        self, daemon_state_with_wallet: DaemonState, auth_token: str
    ) -> None:
        from jmwalletd.routers.wallet_data import rescan_blockchain

        state = daemon_state_with_wallet
        existing_task = MagicMock()
        existing_task.done.return_value = False
        state._rescan_task = existing_task

        response = await rescan_blockchain(
            walletname=state.wallet_name,
            blockheight=0,
            _auth={},
            _wallet=None,
            state=state,
            token=auth_token,
        )

        assert response.walletname == state.wallet_name
        state.wallet_service.start_history_rescan.assert_not_awaited()

    async def test_uses_background_rescan_and_tracks_progress(
        self, daemon_state_with_wallet: DaemonState
    ) -> None:
        from jmwalletd.routers.wallet_data import _run_rescan

        state = daemon_state_with_wallet
        backend = state.wallet_service.backend
        backend.get_rescan_status = AsyncMock(return_value={"in_progress": False})
        state.wallet_service.start_history_rescan = AsyncMock(return_value=False)

        observed: list[float] = []

        async def fake_wait(progress_callback: Callable[[float], None]) -> None:
            progress_callback(0.42)
            observed.append(state.rescan_progress)

        state.wallet_service.wait_for_history_scan = AsyncMock(side_effect=fake_wait)

        state.rescanning = True
        await _run_rescan(state, 123)

        state.wallet_service.start_history_rescan.assert_awaited_once_with(123)
        state.wallet_service.wait_for_history_scan.assert_awaited_once()
        assert observed == [0.42]
        # Flags are reset once the scan finished.
        assert state.rescanning is False
        assert state.rescan_progress == 0.0

    async def test_fast_synchronous_rescan_skips_wait(
        self, daemon_state_with_wallet: DaemonState
    ) -> None:
        from jmwalletd.routers.wallet_data import _run_rescan

        state = daemon_state_with_wallet
        backend = state.wallet_service.backend
        backend.get_rescan_status = AsyncMock(return_value={"in_progress": False})
        state.wallet_service.start_history_rescan = AsyncMock(return_value=True)
        state.wallet_service.wait_for_history_scan = AsyncMock()

        state.rescanning = True
        await _run_rescan(state, 0)

        state.wallet_service.start_history_rescan.assert_awaited_once_with(0)
        state.wallet_service.wait_for_history_scan.assert_not_awaited()
        assert state.rescanning is False

    async def test_attaches_to_existing_core_rescan(
        self, daemon_state_with_wallet: DaemonState
    ) -> None:
        """If Core is already rescanning, track it instead of kicking a new
        scan (which would fail with RPC error -4)."""
        from jmwalletd.routers.wallet_data import _run_rescan

        state = daemon_state_with_wallet
        backend = state.wallet_service.backend
        backend.get_rescan_status = AsyncMock(
            return_value={"in_progress": True, "progress": 0.5, "duration": 10}
        )
        state.wallet_service.start_history_rescan = AsyncMock()
        state.wallet_service.wait_for_history_scan = AsyncMock()

        state.rescanning = True
        await _run_rescan(state, 12345)

        state.wallet_service.start_history_rescan.assert_not_awaited()
        state.wallet_service.wait_for_history_scan.assert_awaited_once()
        assert state.rescanning is False

    async def test_resets_flags_on_failure(self, daemon_state_with_wallet: DaemonState) -> None:
        from jmwalletd.routers.wallet_data import _run_rescan

        state = daemon_state_with_wallet
        backend = state.wallet_service.backend
        backend.get_rescan_status = AsyncMock(return_value={"in_progress": False})
        state.wallet_service.start_history_rescan = AsyncMock(side_effect=RuntimeError("boom"))

        state.rescanning = True
        await _run_rescan(state, 0)

        assert state.rescanning is False
        assert state.rescan_progress == 0.0
        assert state.rescan_error == "boom"

    async def test_reports_unfinished_rescan(self, daemon_state_with_wallet: DaemonState) -> None:
        from jmwalletd.routers.wallet_data import _run_rescan

        state = daemon_state_with_wallet
        backend = state.wallet_service.backend
        backend.get_rescan_status = AsyncMock(return_value={"in_progress": False})
        state.wallet_service.start_history_rescan = AsyncMock(return_value=False)
        state.wallet_service.wait_for_history_scan = AsyncMock(
            side_effect=RuntimeError("did not finish")
        )

        state.rescanning = True
        await _run_rescan(state, 0)

        assert state.rescanning is False
        assert state.rescan_error == "did not finish"

    async def test_light_client_endpoint_starts_rescan_without_progress_fraction(
        self, daemon_state_with_wallet: DaemonState, auth_token: str
    ) -> None:
        """Neutrino honors the requested height instead of rejecting the rescan."""
        import asyncio

        from jmwalletd.routers.wallet_data import rescan_blockchain

        state = daemon_state_with_wallet
        ws = state.wallet_service
        ws.backend = Mock(spec=["supports_watch_address"])
        ws.backend.supports_watch_address = True
        release = asyncio.Event()

        async def rescan(_height: int) -> list[object]:
            await release.wait()
            return []

        ws.rescan_light_client_history = AsyncMock(side_effect=rescan)
        ws.sync_with_registered_bonds = AsyncMock()

        await rescan_blockchain(
            walletname=state.wallet_name,
            blockheight=769000,
            _auth={},
            _wallet=None,
            state=state,
            token=auth_token,
        )
        await asyncio.sleep(0)
        assert await state.live_rescan_status() == (True, None)

        release.set()
        assert state._rescan_task is not None
        await state._rescan_task
        ws.rescan_light_client_history.assert_awaited_once_with(769000)
        ws.sync_with_registered_bonds.assert_awaited_once()
        assert state.rescan_error is None
        assert await state.live_rescan_status() == (False, None)

    async def test_light_client_rescan_waits_for_unlock_sync(
        self, daemon_state_with_wallet: DaemonState
    ) -> None:
        """The post-unlock sync finishes first, and clearing its flag does not end the rescan."""
        import asyncio

        from jmwalletd.routers.wallet_data import _run_rescan

        state = daemon_state_with_wallet
        ws = state.wallet_service
        ws.backend = Mock(spec=["supports_watch_address"])
        ws.backend.supports_watch_address = True
        order: list[str] = []
        sync_release = asyncio.Event()

        async def unlock_sync() -> None:
            try:
                await sync_release.wait()
                order.append("unlock-sync")
            finally:
                state.rescanning = False
                state.rescan_progress = 0.0

        async def rescan(height: int) -> list[object]:
            order.append(f"rescan:{height}")
            assert state.rescanning is True
            assert state.rescan_progress is None
            return []

        ws.rescan_light_client_history = AsyncMock(side_effect=rescan)
        ws.sync_with_registered_bonds = AsyncMock()
        state._wallet_sync_task = asyncio.create_task(unlock_sync())
        state.rescanning = True
        state._rescan_task = asyncio.create_task(_run_rescan(state, 769000))

        await asyncio.sleep(0)
        sync_release.set()
        await state._wallet_sync_task
        # The unlock sync cleared the flag, but the rescan task still counts.
        assert (await state.live_rescan_status())[0] is True
        await state._rescan_task

        assert order == ["unlock-sync", "rescan:769000"]
        assert state.rescanning is False

    async def test_light_client_rescan_failure_is_reported(
        self, daemon_state_with_wallet: DaemonState
    ) -> None:
        from jmwalletd.routers.wallet_data import _run_rescan

        state = daemon_state_with_wallet
        ws = state.wallet_service
        ws.backend = Mock(spec=["supports_watch_address"])
        ws.backend.supports_watch_address = True
        ws.rescan_light_client_history = AsyncMock(side_effect=ValueError("in the future"))
        ws.sync_with_registered_bonds = AsyncMock()

        state.rescanning = True
        await _run_rescan(state, 99_999_999)

        assert state.rescan_error == "in the future"
        assert state.rescanning is False
        ws.sync_with_registered_bonds.assert_not_awaited()


class TestYieldGenReport:
    def _append_maker_entry(
        self,
        data_dir: Path,
        *,
        cj_amount: int,
        fee_received: int,
        txfee_contribution: int,
        input_value: int = 612_345,
        success: bool = True,
        txid: str = "ab" * 32,
    ) -> None:
        """Write a maker row into the daemon data dir's history.csv."""
        from jmwallet.history import (
            TransactionHistoryEntry,
            append_history_entry,
        )

        entry = TransactionHistoryEntry(
            timestamp="2024-01-01T10:00:00",
            completed_at="2024-01-01T10:05:00",
            confirmed_at="2024-01-01T10:05:00",
            role="maker",
            success=success,
            confirmations=1 if success else 0,
            txid=txid,
            cj_amount=cj_amount,
            counterparty_nicks="J5xtaker",
            fee_received=fee_received,
            txfee_contribution=txfee_contribution,
            net_fee=fee_received - txfee_contribution,
            utxos_used=f"{txid}:0,{txid}:1",
            network="regtest",
            wallet_fingerprint="deadbeef",
            input_value=input_value,
        )
        append_history_entry(entry, data_dir=data_dir)

    def test_empty_report_returns_header_only(self, authed_client: tuple[TestClient, str]) -> None:
        """With no maker history the report is still returned with its header."""
        client, token = authed_client
        resp = client.get(
            "/api/v1/wallet/yieldgen/report",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        rows = resp.json()["yigen_data"]
        assert rows[0].startswith("timestamp,cj amount/satoshi,")
        assert len(rows) == 1

    def test_report_synthesized_from_maker_history(
        self, authed_client: tuple[TestClient, str], data_dir: Path
    ) -> None:
        """A successful maker CoinJoin appears as a reference-format earnings row."""
        client, token = authed_client
        get_daemon_state().wallet_service.wallet_fingerprint = "deadbeef"
        self._append_maker_entry(
            data_dir, cj_amount=100_000, fee_received=2_680, txfee_contribution=200
        )

        resp = client.get(
            "/api/v1/wallet/yieldgen/report",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        rows = resp.json()["yigen_data"]
        assert len(rows) == 2
        earning = rows[-1].split(",")
        # cj amount, input count, input value, cjfee, earned
        assert earning[1] == "100000"
        assert earning[2] == "2"  # two utxos_used
        assert earning[3] == "612345"
        assert earning[4] == "2680"  # cjfee = fee_received
        assert earning[5] == str(2_680 - 200)  # earned = net_fee

    def test_report_scoped_to_active_wallet(
        self, authed_client: tuple[TestClient, str], data_dir: Path
    ) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.wallet_service.wallet_fingerprint = "deadbeef"
        self._append_maker_entry(
            data_dir,
            txid="aa" * 32,
            cj_amount=100_000,
            fee_received=2_680,
            txfee_contribution=200,
        )

        from jmwallet.history import TransactionHistoryEntry, append_history_entry

        append_history_entry(
            TransactionHistoryEntry(
                timestamp="2024-01-02T10:00:00",
                role="maker",
                success=True,
                confirmations=1,
                txid="bb" * 32,
                cj_amount=200_000,
                fee_received=5_000,
                wallet_fingerprint="cafebabe",
            ),
            data_dir=data_dir,
        )

        resp = client.get(
            "/api/v1/wallet/yieldgen/report",
            headers=_auth_headers(token),
        )

        assert resp.status_code == 200
        rows = resp.json()["yigen_data"]
        assert len(rows) == 2
        assert "100000" in rows[1]
        assert "200000" not in rows[1]

    def test_pending_maker_entry_excluded(
        self, authed_client: tuple[TestClient, str], data_dir: Path
    ) -> None:
        """Unconfirmed/failed maker rows are not reported as earnings."""
        client, token = authed_client
        self._append_maker_entry(
            data_dir,
            cj_amount=50_000,
            fee_received=0,
            txfee_contribution=0,
            success=False,
            txid="cd" * 32,
        )

        resp = client.get(
            "/api/v1/wallet/yieldgen/report",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        rows = resp.json()["yigen_data"]
        # Only the header remains (the pending row is excluded).
        assert len(rows) == 1

    def test_requires_auth(self, authed_client: tuple[TestClient, str]) -> None:
        # Without a bearer token the endpoint must reject the request to avoid
        # leaking yield-gen earnings to unauthenticated callers.
        client, _ = authed_client
        resp = client.get("/api/v1/wallet/yieldgen/report")
        assert resp.status_code == 401

    def test_rejects_invalid_token(self, authed_client: tuple[TestClient, str]) -> None:
        client, _ = authed_client
        resp = client.get(
            "/api/v1/wallet/yieldgen/report",
            headers=_auth_headers("not-a-real-token"),
        )
        assert resp.status_code == 401


class TestWalletHistory:
    """GET /wallet/{walletname}/history returns the wallet's history.csv rows."""

    def _append(
        self,
        data_dir: Path,
        *,
        role: str = "maker",
        cj_amount: int = 100_000,
        fee_received: int = 0,
        fingerprint: str = "deadbeef",
        txid: str = "ab" * 32,
        timestamp: str = "2024-01-01T10:00:00",
        source: str = "protocol",
        broadcast_method: str = "",
        broadcast_policy: str = "",
        broadcast_fallback_reason: str = "",
    ) -> None:
        from jmwallet.history import TransactionHistoryEntry, append_history_entry

        append_history_entry(
            TransactionHistoryEntry(
                timestamp=timestamp,
                role=role,  # type: ignore[arg-type]
                success=True,
                confirmations=1,
                txid=txid,
                cj_amount=cj_amount,
                counterparty_nicks="J5peer",
                fee_received=fee_received,
                network="regtest",
                wallet_fingerprint=fingerprint,
                source=source,  # type: ignore[arg-type]
                broadcast_method=broadcast_method,
                broadcast_policy=broadcast_policy,
                broadcast_fallback_reason=broadcast_fallback_reason,
            ),
            data_dir=data_dir,
        )

    def test_empty_history(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        # Active wallet fingerprint must be a concrete value for read_history.
        get_daemon_state().wallet_service.wallet_fingerprint = "deadbeef"
        resp = client.get("/api/v1/wallet/test_wallet.jmdat/history", headers=_auth_headers(token))
        assert resp.status_code == 200
        assert resp.json()["history"] == []

    def test_returns_wallet_history_entries(
        self, authed_client: tuple[TestClient, str], data_dir: Path
    ) -> None:
        client, token = authed_client
        get_daemon_state().wallet_service.wallet_fingerprint = "deadbeef"
        self._append(
            data_dir,
            role="maker",
            cj_amount=100_000,
            fee_received=2_500,
            source="onchain",
            broadcast_method="self-fallback",
            broadcast_policy="random-peer",
            broadcast_fallback_reason="peer_delivery_failed",
        )

        resp = client.get("/api/v1/wallet/test_wallet.jmdat/history", headers=_auth_headers(token))
        assert resp.status_code == 200
        history = resp.json()["history"]
        assert len(history) == 1
        assert history[0]["role"] == "maker"
        assert history[0]["cj_amount"] == 100_000
        assert history[0]["fee_received"] == 2_500
        assert history[0]["txid"] == "ab" * 32
        assert history[0]["source"] == "onchain"
        assert history[0]["broadcast_method"] == "self-fallback"
        assert history[0]["broadcast_policy"] == "random-peer"
        assert history[0]["broadcast_fallback_reason"] == "peer_delivery_failed"

    def test_scoped_to_active_wallet_fingerprint(
        self, authed_client: tuple[TestClient, str], data_dir: Path
    ) -> None:
        client, token = authed_client
        get_daemon_state().wallet_service.wallet_fingerprint = "deadbeef"
        # One entry for the active wallet, one for a different wallet.
        self._append(data_dir, fingerprint="deadbeef", txid="aa" * 32)
        self._append(data_dir, fingerprint="cafebabe", txid="bb" * 32)

        resp = client.get("/api/v1/wallet/test_wallet.jmdat/history", headers=_auth_headers(token))
        assert resp.status_code == 200
        history = resp.json()["history"]
        assert len(history) == 1
        assert history[0]["txid"] == "aa" * 32

    def test_limit_param(self, authed_client: tuple[TestClient, str], data_dir: Path) -> None:
        client, token = authed_client
        get_daemon_state().wallet_service.wallet_fingerprint = "deadbeef"
        self._append(data_dir, txid="11" * 32, timestamp="2024-01-01T10:00:00")
        self._append(data_dir, txid="22" * 32, timestamp="2024-02-01T10:00:00")

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/history?limit=1",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        history = resp.json()["history"]
        assert len(history) == 1
        # Most-recent first -> the February row.
        assert history[0]["txid"] == "22" * 32

    def test_requires_auth(self, authed_client: tuple[TestClient, str]) -> None:
        client, _ = authed_client
        resp = client.get("/api/v1/wallet/test_wallet.jmdat/history")
        assert resp.status_code == 401

    def test_rejects_wrong_wallet_name(self, authed_client: tuple[TestClient, str]) -> None:
        # IDOR guard: the path walletname must match the loaded wallet.
        client, token = authed_client
        resp = client.get("/api/v1/wallet/other_wallet.jmdat/history", headers=_auth_headers(token))
        assert resp.status_code in (401, 404)

    def test_deposit_and_send_history_omits_coinjoin_fields(
        self, authed_client: tuple[TestClient, str], data_dir: Path
    ) -> None:
        """Regression test for deposit/send history rows must surface neutral
        transfer `amount` and omit CoinJoin fields (`cj_amount`, `source_mixdepth`) for deposit.
        """
        client, token = authed_client
        get_daemon_state().wallet_service.wallet_fingerprint = "deadbeef"
        from jmwallet.history import TransactionHistoryEntry, append_history_entry

        deposit = TransactionHistoryEntry(
            timestamp="2026-07-29T00:09:13",
            completed_at="2026-07-29T00:09:13",
            confirmed_at="2026-07-29T00:09:13",
            role="deposit",
            success=True,
            confirmations=310,
            txid="9a74a1b0a651ed48fb92e0f31323191f1c46b235eb2d706750335be2e2d63691",
            amount=5_000_000_000,
            cj_amount=0,
            source_mixdepth=0,
            destination_address="bcrt1qt8nd5dwmagnyppf3u5n9tah5xe9phqrxl5cs8x",
            wallet_fingerprint="deadbeef",
            source="onchain",
        )
        send = TransactionHistoryEntry(
            timestamp="2026-07-29T01:00:00",
            completed_at="2026-07-29T01:00:00",
            role="send",
            success=True,
            txid="11223344556677889900aabbccddeeff11223344556677889900aabbccddeeff",
            amount=500_000,
            cj_amount=0,
            source_mixdepth=1,
            destination_address="bcrt1qexternaldest",
            wallet_fingerprint="deadbeef",
            source="protocol",
        )
        append_history_entry(deposit, data_dir=data_dir)
        append_history_entry(send, data_dir=data_dir)

        resp = client.get("/api/v1/wallet/test_wallet.jmdat/history", headers=_auth_headers(token))
        assert resp.status_code == 200
        history = {h["role"]: h for h in resp.json()["history"]}

        dep_entry = history["deposit"]
        assert dep_entry["amount"] == 5_000_000_000
        assert dep_entry["cj_amount"] is None
        assert dep_entry["source_mixdepth"] is None
        assert dep_entry["peer_count"] is None
        assert dep_entry["counterparty_nicks"] == ""

        snd_entry = history["send"]
        assert snd_entry["amount"] == 500_000
        assert snd_entry["cj_amount"] is None
        assert snd_entry["source_mixdepth"] == 1
        assert snd_entry["peer_count"] is None
        assert snd_entry["counterparty_nicks"] == ""
