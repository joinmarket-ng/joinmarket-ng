"""
Tests for UTXO selection algorithms in WalletService.

Tests cover:
- Basic select_utxos() - minimum UTXOs needed
- get_all_utxos() - all UTXOs from a mixdepth (for sweep)
- select_utxos_with_merge() - maker merge algorithms
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from jmwallet.wallet.models import UTXOInfo
from jmwallet.wallet.service import WalletService


@pytest.fixture
def mock_backend():
    """Create a mock blockchain backend."""
    backend = MagicMock()
    backend.get_utxos = AsyncMock(return_value=[])
    backend.ensure_addresses_scanned = AsyncMock()
    backend.close = AsyncMock()
    return backend


@pytest.fixture
def wallet_service(test_mnemonic: str, mock_backend) -> WalletService:
    """Create a WalletService with mock backend and pre-populated UTXO cache."""
    ws = WalletService(
        mnemonic=test_mnemonic,
        backend=mock_backend,
        network="regtest",
        mixdepth_count=5,
        gap_limit=20,
    )

    # Pre-populate UTXO cache for testing
    ws.utxo_cache = {
        0: [
            UTXOInfo(
                txid="a" * 64,
                vout=0,
                value=100_000,
                address="bcrt1test1",
                confirmations=10,
                scriptpubkey="0014" + "aa" * 20,
                path="m/84'/0'/0'/0/0",
                mixdepth=0,
            ),
            UTXOInfo(
                txid="b" * 64,
                vout=0,
                value=50_000,
                address="bcrt1test2",
                confirmations=5,
                scriptpubkey="0014" + "bb" * 20,
                path="m/84'/0'/0'/0/1",
                mixdepth=0,
            ),
            UTXOInfo(
                txid="c" * 64,
                vout=0,
                value=30_000,
                address="bcrt1test3",
                confirmations=3,
                scriptpubkey="0014" + "cc" * 20,
                path="m/84'/0'/0'/0/2",
                mixdepth=0,
            ),
        ],
        1: [
            UTXOInfo(
                txid="f" * 64,
                vout=0,
                value=100_000,
                address="bcrt1test1_md1",
                confirmations=10,
                scriptpubkey="0014" + "ff" * 20,
                path="m/84'/0'/1'/0/0",
                mixdepth=1,
            ),
            UTXOInfo(
                txid="g" * 64,
                vout=0,
                value=50_000,
                address="bcrt1test2_md1",
                confirmations=5,
                scriptpubkey="0014" + "gg" * 20,
                path="m/84'/0'/1'/0/1",
                mixdepth=1,
            ),
            UTXOInfo(
                txid="h" * 64,
                vout=0,
                value=30_000,
                address="bcrt1test3_md1",
                confirmations=3,
                scriptpubkey="0014" + "hh" * 20,
                path="m/84'/0'/1'/0/2",
                mixdepth=1,
            ),
            UTXOInfo(
                txid="i" * 64,
                vout=0,
                value=20_000,
                address="bcrt1test4_md1",
                confirmations=2,
                scriptpubkey="0014" + "ii" * 20,
                path="m/84'/0'/1'/0/3",
                mixdepth=1,
            ),
            UTXOInfo(
                txid="j" * 64,
                vout=0,
                value=10_000,
                address="bcrt1test5_md1",
                confirmations=1,
                scriptpubkey="0014" + "jj" * 20,
                path="m/84'/0'/1'/0/4",
                mixdepth=1,
            ),
        ],
    }

    return ws


class TestSelectUtxos:
    """Tests for basic select_utxos() - minimum UTXOs needed."""

    def test_select_single_utxo_sufficient(self, wallet_service: WalletService):
        """When one UTXO is enough, select only one."""
        selected = wallet_service.select_utxos(0, 80_000, min_confirmations=1)
        assert len(selected) == 1
        assert selected[0].value == 100_000  # Largest UTXO

    def test_select_multiple_utxos_needed(self, wallet_service: WalletService):
        """When multiple UTXOs needed, select minimum count (non-md0)."""
        selected = wallet_service.select_utxos(1, 140_000, min_confirmations=1)
        assert len(selected) == 2
        assert sum(u.value for u in selected) >= 140_000

    def test_select_respects_confirmations(self, wallet_service: WalletService):
        """UTXOs below min confirmations are excluded."""
        selected = wallet_service.select_utxos(0, 80_000, min_confirmations=6)
        # Only 100k UTXO has 10 confirms
        assert len(selected) == 1
        assert all(u.confirmations >= 6 for u in selected)

    def test_select_admits_zero_conf_utxos_when_min_conf_is_zero(
        self, test_mnemonic: str, mock_backend
    ):
        """With ``min_confirmations=0`` an unconfirmed UTXO is selectable.

        The generic wallet selector supports zero-confirmation policy for
        callers that explicitly need it. Base-protocol makers require at least
        one confirmation.
        """
        ws = WalletService(
            mnemonic=test_mnemonic,
            backend=mock_backend,
            network="regtest",
            mixdepth_count=5,
            gap_limit=20,
        )
        zero_conf = UTXOInfo(
            txid="0" * 64,
            vout=0,
            value=120_000,
            address="bcrt1zeroconf",
            confirmations=0,
            scriptpubkey="0014" + "00" * 20,
            path="m/84'/0'/1'/0/9",
            mixdepth=1,
        )
        ws.utxo_cache = {1: [zero_conf]}

        # Default min_confirmations (>=1): unconfirmed parents are filtered out.
        with pytest.raises(ValueError):
            ws.select_utxos(1, 100_000, min_confirmations=1)

        # min_confirmations=0: the unconfirmed UTXO is admitted.
        selected = ws.select_utxos(1, 100_000, min_confirmations=0)
        assert selected == [zero_conf]

    def test_select_min_conf_zero_still_picks_confirmed_first(self, wallet_service: WalletService):
        """``min_confirmations=0`` widens the eligible pool but does not
        reorder it -- selection is value-driven, so a 100k confirmed UTXO
        still wins over smaller unconfirmed ones."""
        ws = wallet_service
        unconfirmed = UTXOInfo(
            txid="u" * 64,
            vout=0,
            value=40_000,
            address="bcrt1unconf",
            confirmations=0,
            scriptpubkey="0014" + "ab" * 20,
            path="m/84'/0'/1'/0/9",
            mixdepth=1,
        )
        ws.utxo_cache[1].append(unconfirmed)

        selected = ws.select_utxos(1, 80_000, min_confirmations=0)
        # The 100k confirmed UTXO covers it on its own; unconfirmed is unused.
        assert len(selected) == 1
        assert selected[0].value == 100_000

    def test_select_insufficient_funds_raises(self, wallet_service: WalletService):
        """Raises ValueError when insufficient funds."""
        with pytest.raises(ValueError, match="Insufficient funds"):
            wallet_service.select_utxos(0, 500_000, min_confirmations=1)

    def test_select_insufficient_confirmed_funds_mentions_unconfirmed(
        self, wallet_service: WalletService
    ):
        """When confirmed balance is 0 but unconfirmed funds exist, error explains it."""
        # min_confirmations=100 means none of the UTXOs qualify (all have <100 confirms)
        with pytest.raises(ValueError, match="unconfirmed") as exc_info:
            wallet_service.select_utxos(0, 80_000, min_confirmations=100)
        assert "confirmed" in str(exc_info.value)
        assert "confirmation" in str(exc_info.value)

    def test_select_with_include_utxos(self, wallet_service: WalletService):
        """Mandatory UTXOs are always included (non-md0)."""
        mandatory = [wallet_service.utxo_cache[1][2]]  # 30k UTXO from md1
        selected = wallet_service.select_utxos(
            1, 50_000, min_confirmations=1, include_utxos=mandatory
        )

        # Mandatory UTXO should be included
        assert mandatory[0] in selected
        assert sum(u.value for u in selected) >= 50_000

    def test_select_utxos_md0_returns_single_utxo(self, wallet_service: WalletService):
        """select_utxos() for md0 only returns the single largest UTXO."""
        selected = wallet_service.select_utxos(0, 80_000, min_confirmations=1)
        assert len(selected) == 1
        assert selected[0].value == 100_000

    def test_select_utxos_md0_refuses_merge(self, wallet_service: WalletService):
        """select_utxos() for md0 raises if no single UTXO covers the target."""
        # md0 has 100k + 50k + 30k, but no single UTXO covers 140k
        with pytest.raises(ValueError, match="Cannot merge non-CJ md0 UTXOs for privacy reasons"):
            wallet_service.select_utxos(0, 140_000, min_confirmations=1)

    def test_select_utxos_md0_with_include_utxos(self, wallet_service: WalletService):
        """select_utxos() for md0 honours mandatory UTXOs but adds at most 1 more."""
        mandatory = [wallet_service.utxo_cache[0][2]]  # 30k UTXO
        selected = wallet_service.select_utxos(
            0, 50_000, min_confirmations=1, include_utxos=mandatory
        )
        # 30k mandatory + 100k largest eligible = 2 UTXOs
        assert len(selected) == 2
        assert mandatory[0] in selected
        assert sum(u.value for u in selected) >= 50_000

    def test_select_utxos_md0_include_utxos_sufficient_alone(self, wallet_service: WalletService):
        """select_utxos() for md0 returns only mandatory UTXO if it covers target."""
        mandatory = [wallet_service.utxo_cache[0][0]]  # 100k UTXO
        selected = wallet_service.select_utxos(
            0, 80_000, min_confirmations=1, include_utxos=mandatory
        )
        assert len(selected) == 1
        assert selected[0].value == 100_000

    def test_select_utxos_md0_empty_raises(self, wallet_service: WalletService):
        """select_utxos() for md0 raises when no eligible UTXOs exist."""
        wallet_service.utxo_cache[0] = []
        with pytest.raises(ValueError, match="no eligible UTXOs in mixdepth 0"):
            wallet_service.select_utxos(0, 10_000, min_confirmations=1)


class TestGetAllUtxos:
    """Tests for get_all_utxos() - used for sweep operations."""

    def test_get_all_returns_all_eligible(self, wallet_service: WalletService):
        """Returns all UTXOs meeting confirmation requirement."""
        all_utxos = wallet_service.get_all_utxos(0, min_confirmations=1)
        assert len(all_utxos) == 3  # All 3 UTXOs in md0

    def test_get_all_respects_confirmations(self, wallet_service: WalletService):
        """Filters by confirmation requirement."""
        all_utxos = wallet_service.get_all_utxos(0, min_confirmations=5)
        # Only UTXOs with 5+ confirms: 100k (10), 50k (5)
        assert len(all_utxos) == 2

    def test_get_all_excludes_in_flight_outpoints(self, wallet_service: WalletService):
        """Sweeps omit explicitly excluded inputs without changing other filters."""
        excluded = {("a" * 64, 0)}

        all_utxos = wallet_service.get_all_utxos(0, min_confirmations=1, exclude=excluded)

        assert {(utxo.txid, utxo.vout) for utxo in all_utxos} == {
            ("b" * 64, 0),
            ("c" * 64, 0),
        }

    def test_get_all_empty_mixdepth(self, wallet_service: WalletService):
        """Empty mixdepth returns empty list."""
        all_utxos = wallet_service.get_all_utxos(2, min_confirmations=1)
        assert len(all_utxos) == 0


class TestServiceCoinJoinLocks:
    """WalletService-level reserve/release of CoinJoin input locks.

    Verifies the persisted lock excludes inputs from real coin selection so
    two concurrent rounds can't pick the same UTXO (the maker/taker incident
    where conflicting transactions were built and the second was rejected).
    """

    def _attach_store(self, ws, tmp_path):
        from jmwallet.wallet.utxo_metadata import UTXOMetadataStore

        ws.metadata_store = UTXOMetadataStore(path=tmp_path / "wallet_metadata.jsonl")
        ws.metadata_store.load()

    def test_reserve_then_excluded_from_selection(self, wallet_service, tmp_path):
        self._attach_store(wallet_service, tmp_path)
        # Reserve the largest md1 UTXO (f=100k).
        assert wallet_service.reserve_coinjoin_inputs({("f" * 64, 0)}) is True
        assert wallet_service.get_locked_input_outpoints() == {("f" * 64, 0)}

        locked = wallet_service.get_locked_input_outpoints()
        selected = wallet_service.select_utxos_with_merge(
            1, 90_000, min_confirmations=1, exclude=locked
        )
        assert ("f" * 64, 0) not in {(u.txid, u.vout) for u in selected}

    def test_reserve_conflict(self, wallet_service, tmp_path):
        self._attach_store(wallet_service, tmp_path)
        assert wallet_service.reserve_coinjoin_inputs({("f" * 64, 0)}) is True
        # A second reservation of the same outpoint conflicts.
        assert wallet_service.reserve_coinjoin_inputs({("f" * 64, 0)}) is False

    def test_release(self, wallet_service, tmp_path):
        self._attach_store(wallet_service, tmp_path)
        wallet_service.reserve_coinjoin_inputs({("f" * 64, 0), ("g" * 64, 0)})
        wallet_service.release_coinjoin_inputs({("f" * 64, 0)})
        assert wallet_service.get_locked_input_outpoints() == {("g" * 64, 0)}

    def test_owned_reserve_renew_and_compare_release(self, wallet_service, tmp_path):
        self._attach_store(wallet_service, tmp_path)
        outpoint = ("f" * 64, 0)
        assert wallet_service.reserve_coinjoin_inputs({outpoint}, owner="session-a") is True
        assert wallet_service.renew_coinjoin_inputs({outpoint}, owner="session-a") is True

        wallet_service.release_coinjoin_inputs({outpoint}, owner="session-b")
        assert wallet_service.get_locked_input_outpoints() == {outpoint}

        wallet_service.release_coinjoin_inputs({outpoint}, owner="session-a")
        assert wallet_service.get_locked_input_outpoints() == set()

    def test_no_store_is_noop(self, wallet_service):
        # No metadata store (no data dir): locking is best-effort, returns True.
        wallet_service.metadata_store = None
        assert wallet_service.reserve_coinjoin_inputs({("f" * 64, 0)}) is True
        assert (
            wallet_service.reserve_coinjoin_inputs({("f" * 64, 0)}, owner="persisted-session")
            is False
        )
        assert (
            wallet_service.renew_coinjoin_inputs({("f" * 64, 0)}, owner="persisted-session")
            is False
        )
        assert wallet_service.get_locked_input_outpoints() == set()
        wallet_service.release_coinjoin_inputs({("f" * 64, 0)})  # no raise


class TestSelectUtxosExclude:
    """``exclude`` on the basic select_utxos() (taker path)."""

    def test_exclude_skips_outpoint(self, wallet_service: WalletService):
        selected = wallet_service.select_utxos(
            1, 90_000, min_confirmations=1, exclude={("f" * 64, 0)}
        )
        assert ("f" * 64, 0) not in {(u.txid, u.vout) for u in selected}
        assert sum(u.value for u in selected) >= 90_000


class TestSelectUtxosWithMergeExclude:
    """Tests for the ``exclude`` parameter of select_utxos_with_merge().

    Makers pass UTXOs that are already committed to another in-flight CoinJoin
    session so the same input is never signed into two concurrent transactions
    (which would double-spend each other; the one broadcast second is rejected
    with "insufficient fee, rejecting replacement"). See the maker incident
    where rounds 2215 and 2216 shared five inputs.
    """

    def test_exclude_skips_committed_utxo(self, wallet_service: WalletService):
        """An excluded outpoint is never selected, even though it would fit."""
        # md1: f=100k (largest). Exclude it; 90k must then come from g/h/i.
        excluded = {("f" * 64, 0)}
        selected = wallet_service.select_utxos_with_merge(
            1, 90_000, min_confirmations=1, exclude=excluded
        )
        outpoints = {(u.txid, u.vout) for u in selected}
        assert ("f" * 64, 0) not in outpoints
        assert sum(u.value for u in selected) >= 90_000

    def test_exclude_none_selects_normally(self, wallet_service: WalletService):
        """Without exclusions the largest UTXO is selected as before."""
        selected = wallet_service.select_utxos_with_merge(1, 90_000, min_confirmations=1)
        assert ("f" * 64, 0) in {(u.txid, u.vout) for u in selected}

    def test_exclude_can_make_selection_insufficient(self, wallet_service: WalletService):
        """If all but small UTXOs are committed elsewhere, selection fails cleanly.

        Failing (rather than reusing a committed UTXO) is the desired behaviour:
        the maker declines the second concurrent fill instead of double-spending.
        """
        # md1 total = 210k. Commit everything except j=10k, then ask for 50k.
        excluded = {(c * 64, 0) for c in ("f", "g", "h", "i")}
        with pytest.raises(ValueError):
            wallet_service.select_utxos_with_merge(1, 50_000, min_confirmations=1, exclude=excluded)


# ---------------------------------------------------------------------------
# Mixdepth 0 CoinJoin output exemption tests
# ---------------------------------------------------------------------------


@pytest.fixture
def wallet_with_cj_labels(test_mnemonic: str, mock_backend) -> WalletService:
    """WalletService with md0 UTXOs that have exact CJ provenance."""
    ws = WalletService(
        mnemonic=test_mnemonic,
        backend=mock_backend,
        network="regtest",
        mixdepth_count=5,
        gap_limit=20,
    )

    ws.utxo_cache = {
        0: [
            # CJ output - can be merged
            UTXOInfo(
                txid="a" * 64,
                vout=0,
                value=60_000,
                address="bcrt1cjout1",
                confirmations=10,
                scriptpubkey="0014" + "aa" * 20,
                path="m/84'/0'/0'/0/0",
                mixdepth=0,
                label="cj-out",
                coinjoin_output=True,
            ),
            # CJ output - can be merged
            UTXOInfo(
                txid="b" * 64,
                vout=0,
                value=40_000,
                address="bcrt1cjout2",
                confirmations=8,
                scriptpubkey="0014" + "bb" * 20,
                path="m/84'/0'/0'/0/1",
                mixdepth=0,
                label="cj-out",
                coinjoin_output=True,
            ),
            # CJ change - restricted (same as deposit)
            UTXOInfo(
                txid="c" * 64,
                vout=0,
                value=70_000,
                address="bcrt1cjchange",
                confirmations=5,
                scriptpubkey="0014" + "cc" * 20,
                path="m/84'/0'/0'/0/2",
                mixdepth=0,
                label="cj-change",
            ),
            # Deposit - restricted
            UTXOInfo(
                txid="d" * 64,
                vout=0,
                value=50_000,
                address="bcrt1deposit",
                confirmations=3,
                scriptpubkey="0014" + "dd" * 20,
                path="m/84'/0'/0'/0/3",
                mixdepth=0,
                label="deposit",
            ),
            # No label - restricted
            UTXOInfo(
                txid="e" * 64,
                vout=0,
                value=30_000,
                address="bcrt1nolabel",
                confirmations=2,
                scriptpubkey="0014" + "ee" * 20,
                path="m/84'/0'/0'/0/4",
                mixdepth=0,
            ),
        ],
        1: [
            UTXOInfo(
                txid="f" * 64,
                vout=0,
                value=100_000,
                address="bcrt1md1",
                confirmations=10,
                scriptpubkey="0014" + "ff" * 20,
                path="m/84'/0'/1'/0/0",
                mixdepth=1,
            ),
        ],
    }

    return ws


class TestMd0CjOutputExemption:
    """Tests that exact CJ outputs are exempt from the md0 merge restriction."""

    def test_select_utxos_md0_cj_outputs_can_merge(self, wallet_with_cj_labels: WalletService):
        """select_utxos() for md0 can merge multiple cj-out UTXOs."""
        # CJ pool: 60k + 40k = 100k, target is 90k -- needs both CJ outs
        selected = wallet_with_cj_labels.select_utxos(0, 90_000, min_confirmations=1)
        assert len(selected) == 2
        assert all(u.label == "cj-out" for u in selected)
        assert sum(u.value for u in selected) == 100_000

    def test_select_utxos_md0_single_cj_out_sufficient(self, wallet_with_cj_labels: WalletService):
        """When one cj-out is enough, select only that one."""
        selected = wallet_with_cj_labels.select_utxos(0, 55_000, min_confirmations=1)
        assert len(selected) == 1
        assert selected[0].value == 60_000
        assert selected[0].label == "cj-out"

    def test_user_cj_out_labels_do_not_allow_md0_merges(self, wallet_with_cj_labels: WalletService):
        """A user cannot grant merge eligibility by labeling deposits ``cj-out``."""
        for utxo in wallet_with_cj_labels.utxo_cache[0]:
            utxo.coinjoin_output = False
            utxo.label = "cj-out"

        with pytest.raises(ValueError, match="Cannot merge non-CJ md0 UTXOs"):
            wallet_with_cj_labels.select_utxos(0, 90_000, min_confirmations=1)
        with pytest.raises(ValueError, match="Cannot merge non-CJ md0 UTXOs"):
            wallet_with_cj_labels.select_utxos_with_merge(
                0, 90_000, min_confirmations=1, merge_algorithm="greedy"
            )

    def test_select_utxos_md0_falls_back_to_largest_non_cj(
        self, wallet_with_cj_labels: WalletService
    ):
        """When CJ pool < target but a single non-CJ covers it, use that."""
        # CJ pool = 100k < 65k target, but cj-change 70k covers it
        # Actually CJ pool 100k >= 65k, so it prefers CJ pool
        # Try a target where CJ pool can't cover but single non-CJ can
        # Remove one CJ output to make pool smaller
        wallet_with_cj_labels.utxo_cache[0] = [
            u for u in wallet_with_cj_labels.utxo_cache[0] if u.txid != "b" * 64
        ]
        # Now CJ pool = 60k, non-CJ: cj-change=70k, deposit=50k, nolabel=30k
        selected = wallet_with_cj_labels.select_utxos(0, 65_000, min_confirmations=1)
        assert len(selected) == 1
        assert selected[0].value == 70_000  # cj-change (largest non-CJ)

    def test_select_utxos_md0_cj_change_not_merged(self, wallet_with_cj_labels: WalletService):
        """cj-change is NOT exempt from md0 restriction."""
        # Remove CJ outputs so only non-CJ UTXOs remain
        wallet_with_cj_labels.utxo_cache[0] = [
            u for u in wallet_with_cj_labels.utxo_cache[0] if not u.coinjoin_output
        ]
        # Non-CJ: cj-change=70k, deposit=50k, nolabel=30k
        # Cannot merge, largest is 70k
        with pytest.raises(ValueError, match="Cannot merge non-CJ md0 UTXOs"):
            wallet_with_cj_labels.select_utxos(0, 100_000, min_confirmations=1)

    def test_select_utxos_md0_restrict_false_allows_merge(
        self, wallet_with_cj_labels: WalletService
    ):
        """restrict_md0=False allows merging all md0 UTXOs."""
        selected = wallet_with_cj_labels.select_utxos(
            0, 200_000, min_confirmations=1, restrict_md0=False
        )
        assert sum(u.value for u in selected) >= 200_000
        assert len(selected) > 1

    def test_select_utxos_with_merge_md0_cj_outputs_merge(
        self, wallet_with_cj_labels: WalletService
    ):
        """select_utxos_with_merge() md0 can merge cj-out UTXOs with merge algo."""
        selected = wallet_with_cj_labels.select_utxos_with_merge(
            0, 55_000, min_confirmations=1, merge_algorithm="greedy"
        )
        # Reference greedy prunes the unnecessary 40k CJ input.
        assert all(u.label == "cj-out" for u in selected)
        assert [u.value for u in selected] == [60_000]

    def test_select_utxos_with_merge_md0_gradual_cj(self, wallet_with_cj_labels: WalletService):
        """Gradual falls back to a sufficient CJ coin when smaller coins cannot fund."""
        selected = wallet_with_cj_labels.select_utxos_with_merge(
            0, 55_000, min_confirmations=1, merge_algorithm="gradual"
        )
        assert [u.value for u in selected] == [60_000]
        assert all(u.label == "cj-out" for u in selected)

    def test_select_utxos_with_merge_md0_non_cj_single_only(
        self, wallet_with_cj_labels: WalletService
    ):
        """Non-CJ UTXOs in md0 still restricted to single UTXO even with greedy merge."""
        # Remove CJ outputs
        wallet_with_cj_labels.utxo_cache[0] = [
            u for u in wallet_with_cj_labels.utxo_cache[0] if not u.coinjoin_output
        ]
        # Choose the smallest sufficient non-CJ coin without merging deposits.
        selected = wallet_with_cj_labels.select_utxos_with_merge(
            0, 50_000, min_confirmations=1, merge_algorithm="greedy"
        )
        assert len(selected) == 1
        assert selected[0].value == 50_000

    def test_select_utxos_with_merge_md0_restrict_false(self, wallet_with_cj_labels: WalletService):
        """restrict_md0=False allows value-based selection across all md0 coins."""
        selected = wallet_with_cj_labels.select_utxos_with_merge(
            0, 50_000, min_confirmations=1, merge_algorithm="greedy", restrict_md0=False
        )
        assert [u.value for u in selected] == [40_000, 30_000]

    def test_rotation_lineage_can_merge_equal_output_and_clean_change(
        self, wallet_with_cj_labels: WalletService
    ) -> None:
        """Maker rotation may combine an equal output and proven clean change."""
        equal_output = wallet_with_cj_labels.utxo_cache[0][0]
        clean_change = next(
            utxo for utxo in wallet_with_cj_labels.utxo_cache[0] if utxo.label == "cj-change"
        )

        selected = wallet_with_cj_labels.select_utxos_with_merge(
            0,
            120_000,
            min_confirmations=1,
            md0_mergeable_outpoints={equal_output.outpoint, clean_change.outpoint},
        )

        assert {utxo.outpoint for utxo in selected} == {
            equal_output.outpoint,
            clean_change.outpoint,
        }

    def test_rotation_lineage_does_not_admit_deposit_derived_change(
        self, wallet_with_cj_labels: WalletService
    ) -> None:
        """Change outside the proven rotation set remains single-UTXO only."""
        equal_output = wallet_with_cj_labels.utxo_cache[0][0]

        with pytest.raises(ValueError, match="Cannot merge non-CJ md0 UTXOs"):
            wallet_with_cj_labels.select_utxos_with_merge(
                0,
                120_000,
                min_confirmations=1,
                md0_mergeable_outpoints={equal_output.outpoint},
            )


class TestGetBalanceForOffersCjExemption:
    """Tests for get_balance_for_offers() with CJ output exemption."""

    @pytest.mark.asyncio
    async def test_md0_cj_pool_larger_than_single(self, wallet_with_cj_labels: WalletService):
        """When CJ pool > largest non-CJ, effective balance is CJ pool."""
        # CJ pool: 60k + 40k = 100k, largest non-CJ: 70k (cj-change)
        balance = await wallet_with_cj_labels.get_balance_for_offers(0, min_confirmations=1)
        assert balance == 100_000  # max(100k, 70k) = 100k

    @pytest.mark.asyncio
    async def test_md0_single_non_cj_larger_than_pool(self, wallet_with_cj_labels: WalletService):
        """When largest non-CJ > CJ pool, effective balance is largest non-CJ."""
        # Make CJ pool smaller by removing one CJ output
        wallet_with_cj_labels.utxo_cache[0] = [
            u for u in wallet_with_cj_labels.utxo_cache[0] if u.txid != "a" * 64
        ]
        # CJ pool: 40k, largest non-CJ: 70k
        balance = await wallet_with_cj_labels.get_balance_for_offers(0, min_confirmations=1)
        assert balance == 70_000  # max(40k, 70k) = 70k

    @pytest.mark.asyncio
    async def test_md0_restrict_false_returns_total(self, wallet_with_cj_labels: WalletService):
        """restrict_md0=False returns total balance like non-md0."""
        balance = await wallet_with_cj_labels.get_balance_for_offers(
            0, min_confirmations=1, restrict_md0=False
        )
        # Total: 60k + 40k + 70k + 50k + 30k = 250k
        assert balance == 250_000

    @pytest.mark.asyncio
    async def test_md0_only_cj_outputs(self, wallet_with_cj_labels: WalletService):
        """When md0 has only cj-out UTXOs, pool sum is the balance."""
        wallet_with_cj_labels.utxo_cache[0] = [
            u for u in wallet_with_cj_labels.utxo_cache[0] if u.coinjoin_output
        ]
        balance = await wallet_with_cj_labels.get_balance_for_offers(0, min_confirmations=1)
        assert balance == 100_000  # max(100k, 0) = 100k

    @pytest.mark.asyncio
    async def test_md0_no_cj_outputs(self, wallet_with_cj_labels: WalletService):
        """When md0 has no cj-out UTXOs, balance is largest single UTXO."""
        wallet_with_cj_labels.utxo_cache[0] = [
            u for u in wallet_with_cj_labels.utxo_cache[0] if not u.coinjoin_output
        ]
        balance = await wallet_with_cj_labels.get_balance_for_offers(0, min_confirmations=1)
        # Largest non-CJ: cj-change=70k
        assert balance == 70_000

    @pytest.mark.asyncio
    async def test_md0_rotation_lineage_capacity_includes_clean_change(
        self, wallet_with_cj_labels: WalletService
    ) -> None:
        equal_output = wallet_with_cj_labels.utxo_cache[0][0]
        clean_change = next(
            utxo for utxo in wallet_with_cj_labels.utxo_cache[0] if utxo.label == "cj-change"
        )

        balance = await wallet_with_cj_labels.get_balance_for_offers(
            0,
            min_confirmations=1,
            md0_mergeable_outpoints={equal_output.outpoint, clean_change.outpoint},
        )

        assert balance == equal_output.value + clean_change.value

    @pytest.mark.asyncio
    async def test_user_cj_out_labels_do_not_inflate_offer_balance(
        self, wallet_with_cj_labels: WalletService
    ):
        """Offer liquidity trusts exact provenance, not a user-provided label."""
        for utxo in wallet_with_cj_labels.utxo_cache[0]:
            utxo.coinjoin_output = False
            utxo.label = "cj-out"

        assert await wallet_with_cj_labels.get_balance_for_offers(0, min_confirmations=1) == 70_000


class TestMakerRotationLineageService:
    """Tests for combining persisted roots with strict protocol history."""

    @pytest.mark.asyncio
    async def test_without_data_dir_fails_closed(
        self, wallet_with_cj_labels: WalletService
    ) -> None:
        wallet_with_cj_labels.data_dir = None

        assert await wallet_with_cj_labels.get_maker_rotation_lineage_outpoints() == set()

    @pytest.mark.asyncio
    async def test_history_lineage_uses_strict_authoritative_result(
        self, wallet_with_cj_labels: WalletService, tmp_path: Path
    ) -> None:
        wallet_with_cj_labels.data_dir = tmp_path
        strict_change = next(
            utxo for utxo in wallet_with_cj_labels.utxo_cache[0] if utxo.label == "cj-change"
        )

        with patch(
            "jmwallet.history.get_maker_rotation_lineage_outpoints",
            return_value={strict_change.outpoint},
        ) as get_lineage:
            lineage = await wallet_with_cj_labels.get_maker_rotation_lineage_outpoints()

        assert lineage == {strict_change.outpoint}
        get_lineage.assert_called_once_with(
            wallet_with_cj_labels.utxo_cache[0],
            network=wallet_with_cj_labels.network,
            data_dir=tmp_path,
            wallet_fingerprint=wallet_with_cj_labels.wallet_fingerprint,
        )

    @pytest.mark.asyncio
    async def test_hydrates_md0_before_computing_lineage(
        self, wallet_with_cj_labels: WalletService, tmp_path: Path
    ) -> None:
        md0_utxos = wallet_with_cj_labels.utxo_cache.pop(0)
        wallet_with_cj_labels.data_dir = tmp_path

        async def sync_md0(mixdepth: int) -> list[UTXOInfo]:
            assert mixdepth == 0
            wallet_with_cj_labels.utxo_cache[0] = md0_utxos
            return md0_utxos

        with (
            patch.object(wallet_with_cj_labels, "sync_mixdepth", side_effect=sync_md0),
            patch(
                "jmwallet.history.get_maker_rotation_lineage_outpoints",
                return_value={md0_utxos[0].outpoint},
            ) as get_lineage,
        ):
            lineage = await wallet_with_cj_labels.get_maker_rotation_lineage_outpoints()

        assert lineage == {md0_utxos[0].outpoint}
        get_lineage.assert_called_once_with(
            md0_utxos,
            network=wallet_with_cj_labels.network,
            data_dir=tmp_path,
            wallet_fingerprint=wallet_with_cj_labels.wallet_fingerprint,
        )


class TestGetBalanceForOffersMd0:
    """Tests that get_balance_for_offers() respects the md0 single-UTXO constraint."""

    @pytest.mark.asyncio
    async def test_md0_returns_largest_single_utxo(self, wallet_service: WalletService):
        """For md0, effective balance is the largest single UTXO, not the sum."""
        balance = await wallet_service.get_balance_for_offers(0, min_confirmations=1)
        # md0 has 100k + 50k + 30k, but only the largest single UTXO counts
        assert balance == 100_000

    @pytest.mark.asyncio
    async def test_md1_returns_total_sum(self, wallet_service: WalletService):
        """For non-md0, effective balance is the sum of all eligible UTXOs."""
        balance = await wallet_service.get_balance_for_offers(1, min_confirmations=1)
        # md1 has 100k + 50k + 30k + 20k + 10k = 210k
        assert balance == 210_000

    @pytest.mark.asyncio
    async def test_md0_empty_returns_zero(self, wallet_service: WalletService):
        """For md0 with no eligible UTXOs, returns 0."""
        wallet_service.utxo_cache[0] = []
        balance = await wallet_service.get_balance_for_offers(0, min_confirmations=1)
        assert balance == 0

    @pytest.mark.asyncio
    async def test_md0_respects_confirmations(self, wallet_service: WalletService):
        """For md0, confirmation filter applies before selecting largest."""
        # Only 100k has 10 confirms, 50k has 5 confirms
        balance = await wallet_service.get_balance_for_offers(0, min_confirmations=6)
        assert balance == 100_000

        # With min_confirmations=11, no UTXO qualifies
        balance = await wallet_service.get_balance_for_offers(0, min_confirmations=11)
        assert balance == 0


class TestSelectUtxosWithMerge:
    """Tests for select_utxos_with_merge() - maker merge algorithms."""

    def test_default_algorithm_minimum_utxos(self, wallet_service: WalletService):
        """Default algorithm selects minimum UTXOs needed."""
        selected = wallet_service.select_utxos_with_merge(
            0, 80_000, min_confirmations=1, merge_algorithm="default"
        )
        # Should select just 1 UTXO (100k is enough)
        assert len(selected) == 1
        assert selected[0].value == 100_000

    def test_gradual_algorithm_prunes_subtarget_prefix(self, wallet_service: WalletService):
        """Gradual prunes leading small coins from the first sufficient subtarget prefix."""
        selected = wallet_service.select_utxos_with_merge(
            1, 80_000, min_confirmations=1, merge_algorithm="gradual"
        )
        assert [u.value for u in selected] == [30_000, 50_000]

    def test_greedy_algorithm_prunes_unnecessary_inputs(self, wallet_service: WalletService):
        """Greedy favors small coins without spending the entire pool."""
        selected = wallet_service.select_utxos_with_merge(
            1, 80_000, min_confirmations=1, merge_algorithm="greedy"
        )
        assert [u.value for u in selected] == [50_000, 20_000, 10_000]

    def test_random_algorithm_prunes_unnecessary_inputs(self, wallet_service: WalletService):
        """Random selects sufficient, inclusion-minimal inputs rather than count-only extras."""
        with patch(
            "jmwallet.wallet.coin_selection.secure_random.shuffle", side_effect=lambda _: None
        ):
            selected = wallet_service.select_utxos_with_merge(
                1, 80_000, min_confirmations=1, merge_algorithm="random"
            )
        assert [u.value for u in selected] == [100_000]

    def test_greedy_respects_confirmations(self, wallet_service: WalletService):
        """Greedy algorithm still respects confirmation requirement."""
        selected = wallet_service.select_utxos_with_merge(
            1, 50_000, min_confirmations=5, merge_algorithm="greedy"
        )
        assert [u.value for u in selected] == [50_000]
        assert all(u.confirmations >= 5 for u in selected)

    def test_merge_insufficient_funds_raises(self, wallet_service: WalletService):
        """Raises ValueError when insufficient funds."""
        with pytest.raises(ValueError, match="Insufficient funds"):
            wallet_service.select_utxos_with_merge(
                0, 500_000, min_confirmations=1, merge_algorithm="greedy"
            )

    def test_gradual_prunes_even_when_target_is_near_total(self, wallet_service: WalletService):
        """Reference pruning drops the unnecessary leading 10k coin."""
        selected = wallet_service.select_utxos_with_merge(
            1, 200_000, min_confirmations=1, merge_algorithm="gradual"
        )
        assert [u.value for u in selected] == [20_000, 30_000, 50_000, 100_000]
        assert sum(u.value for u in selected) == 200_000

    def test_mixdepth_0_returns_single_large_utxo(self, wallet_service: WalletService):
        """mixdepth 0 should strictly return 1 UTXO without merging."""
        selected = wallet_service.select_utxos_with_merge(
            0, 80_000, min_confirmations=1, merge_algorithm="greedy"
        )
        assert len(selected) == 1
        assert selected[0].value == 100_000

    def test_mixdepth_0_insufficient_single_utxo_raises(self, wallet_service: WalletService):
        """mixdepth 0 should raise ValueError if no SINGLE UTXO is large enough."""
        with pytest.raises(ValueError, match="Cannot merge non-CJ md0 UTXOs for privacy reasons"):
            wallet_service.select_utxos_with_merge(
                0, 140_000, min_confirmations=1, merge_algorithm="greedy"
            )

    def test_mixdepth_1_merges_utxos(self, wallet_service: WalletService):
        """Other mixdepths should still merge UTXOs as requested."""
        wallet_service.utxo_cache[1] = [
            UTXOInfo(
                txid="f" * 64,
                vout=0,
                value=100_000,
                address="md1_1",
                confirmations=10,
                scriptpubkey="",
                path="",
                mixdepth=1,
            ),
            UTXOInfo(
                txid="g" * 64,
                vout=0,
                value=50_000,
                address="md1_2",
                confirmations=10,
                scriptpubkey="",
                path="",
                mixdepth=1,
            ),
        ]
        selected = wallet_service.select_utxos_with_merge(
            1, 140_000, min_confirmations=1, merge_algorithm="greedy"
        )
        assert len(selected) == 2
        assert sum(u.value for u in selected) == 150_000


class TestFindUTXOByAddress:
    """Tests for find_utxo_by_address method."""

    def test_find_utxo_by_address_found(self, wallet_service: WalletService):
        """Test finding a UTXO by address."""
        # Use an address from the pre-populated cache
        utxo = wallet_service.find_utxo_by_address("bcrt1test1")

        assert utxo is not None
        assert utxo.address == "bcrt1test1"
        assert utxo.txid == "a" * 64
        assert utxo.vout == 0
        assert utxo.value == 100_000

    def test_find_utxo_by_address_not_found(self, wallet_service: WalletService):
        """Test finding a UTXO by address that doesn't exist."""
        utxo = wallet_service.find_utxo_by_address("bc1qnonexistent123456")

        assert utxo is None

    def test_find_utxo_by_address_across_mixdepths(self, wallet_service: WalletService):
        """Test that find_utxo_by_address searches all mixdepths."""
        # Add a UTXO in mixdepth 2 to test cross-mixdepth search
        wallet_service.utxo_cache[2] = [
            UTXOInfo(
                txid="f" * 64,
                vout=0,
                value=200_000,
                address="bcrt1test_md2",
                confirmations=5,
                scriptpubkey="0014" + "ff" * 20,
                path="m/84'/0'/2'/0/0",
                mixdepth=2,
            )
        ]

        # Find address from mixdepth 2
        utxo = wallet_service.find_utxo_by_address("bcrt1test_md2")

        assert utxo is not None
        assert utxo.address == "bcrt1test_md2"
        assert utxo.value == 200_000
        assert utxo.mixdepth == 2

    def test_find_utxo_by_address_returns_first_match(self, wallet_service: WalletService):
        """Test that find_utxo_by_address returns the first match if duplicates exist."""
        # Add a duplicate address to a different mixdepth (edge case)
        duplicate_utxo = UTXOInfo(
            txid="z" * 64,
            vout=5,
            value=999_999,
            address="bcrt1test1",  # Same address as mixdepth 0
            confirmations=20,
            scriptpubkey="0014" + "zz" * 20,
            path="m/84'/0'/3'/0/0",
            mixdepth=3,
        )
        wallet_service.utxo_cache[3] = [duplicate_utxo]

        # Should find the first one (from mixdepth 0)
        utxo = wallet_service.find_utxo_by_address("bcrt1test1")

        assert utxo is not None
        assert utxo.address == "bcrt1test1"
        # Should be the first match from mixdepth 0
        assert utxo.value == 100_000
        assert utxo.txid == "a" * 64
        assert utxo.mixdepth == 0


@pytest.fixture
def wallet_with_timelocked(test_mnemonic: str, mock_backend) -> WalletService:
    """Create a WalletService with timelocked (fidelity bond) UTXOs."""
    ws = WalletService(
        mnemonic=test_mnemonic,
        backend=mock_backend,
        network="regtest",
        mixdepth_count=5,
        gap_limit=20,
    )

    # Pre-populate UTXO cache with a mix of regular and timelocked UTXOs
    ws.utxo_cache = {
        0: [
            # Regular UTXO (P2WPKH)
            UTXOInfo(
                txid="a" * 64,
                vout=0,
                value=100_000,
                address="bcrt1test1",
                confirmations=10,
                scriptpubkey="0014" + "aa" * 20,  # P2WPKH
                path="m/84'/0'/0'/0/0",
                mixdepth=0,
            ),
            # Timelocked fidelity bond UTXO (P2WSH with locktime)
            UTXOInfo(
                txid="b" * 64,
                vout=0,
                value=500_000,  # Large timelocked bond
                address="bcrt1timelocked",
                confirmations=100,
                scriptpubkey="0020" + "bb" * 32,  # P2WSH
                path="m/84'/0'/0'/2/0:1893456000",  # Branch 2 with locktime
                mixdepth=0,
                locktime=1893456000,  # Future locktime
            ),
            # Regular UTXO (P2WPKH)
            UTXOInfo(
                txid="c" * 64,
                vout=0,
                value=50_000,
                address="bcrt1test3",
                confirmations=5,
                scriptpubkey="0014" + "cc" * 20,  # P2WPKH
                path="m/84'/0'/0'/0/2",
                mixdepth=0,
            ),
        ],
        1: [
            # Regular UTXO in mixdepth 1
            UTXOInfo(
                txid="d" * 64,
                vout=0,
                value=200_000,
                address="bcrt1test4",
                confirmations=10,
                scriptpubkey="0014" + "dd" * 20,  # P2WPKH
                path="m/84'/0'/1'/0/0",
                mixdepth=1,
            ),
            UTXOInfo(
                txid="e" * 64,
                vout=0,
                value=500_000,
                address="bcrt1timelocked_md1",
                confirmations=100,
                scriptpubkey="0020" + "ff" * 32,
                path="m/84'/0'/1'/2/0:1893456000",
                mixdepth=1,
                locktime=1893456000,
            ),
            UTXOInfo(
                txid="f" * 64,
                vout=0,
                value=50_000,
                address="bcrt1test5",
                confirmations=5,
                scriptpubkey="0014" + "ee" * 20,
                path="m/84'/0'/1'/0/1",
                mixdepth=1,
            ),
        ],
    }

    return ws


class TestFidelityBondUTXOFiltering:
    """Tests for fidelity bond UTXO filtering in balance and selection."""

    @pytest.mark.asyncio
    async def test_get_balance_includes_fidelity_bonds_by_default(
        self, wallet_with_timelocked: WalletService
    ):
        """get_balance() includes fidelity bond UTXOs by default."""
        balance = await wallet_with_timelocked.get_balance(0)
        # Should include all: 100k + 500k + 50k = 650k
        assert balance == 650_000

    @pytest.mark.asyncio
    async def test_get_balance_exclude_fidelity_bonds(self, wallet_with_timelocked: WalletService):
        """get_balance(include_fidelity_bonds=False) excludes fidelity bond UTXOs."""
        balance = await wallet_with_timelocked.get_balance(0, include_fidelity_bonds=False)
        # Should exclude 500k fidelity bond: 100k + 50k = 150k
        assert balance == 150_000

    @pytest.mark.asyncio
    async def test_get_balance_for_offers_excludes_fidelity_bonds(
        self, wallet_with_timelocked: WalletService
    ):
        """get_balance_for_offers() excludes fidelity bond UTXOs.

        For md0 it also returns only the largest single UTXO value
        because merging md0 UTXOs is forbidden for privacy reasons.
        """
        balance = await wallet_with_timelocked.get_balance_for_offers(0)
        # md0 has 100k + 50k regular UTXOs, but only largest single UTXO counts
        assert balance == 100_000

    @pytest.mark.asyncio
    async def test_get_fidelity_bond_balance(self, wallet_with_timelocked: WalletService):
        """get_fidelity_bond_balance() returns only fidelity bond UTXOs."""
        balance = await wallet_with_timelocked.get_fidelity_bond_balance(0)
        # Should only include the 500k fidelity bond UTXO
        assert balance == 500_000

    @pytest.mark.asyncio
    async def test_get_fidelity_bond_balance_empty_mixdepth(
        self, wallet_with_timelocked: WalletService
    ):
        """get_fidelity_bond_balance() returns 0 for mixdepth without fidelity bonds."""
        balance = await wallet_with_timelocked.get_fidelity_bond_balance(2)
        # Mixdepth 2 has no fidelity bond UTXOs
        assert balance == 0

    @pytest.mark.asyncio
    async def test_get_total_balance_includes_fidelity_bonds_by_default(
        self, wallet_with_timelocked: WalletService
    ):
        """get_total_balance() includes fidelity bonds by default."""
        balance = await wallet_with_timelocked.get_total_balance()
        # MD0: 650k, MD1: 750k = 1.4m
        assert balance == 1_400_000

    @pytest.mark.asyncio
    async def test_get_total_balance_exclude_fidelity_bonds(
        self, wallet_with_timelocked: WalletService
    ):
        """get_total_balance(include_fidelity_bonds=False) excludes fidelity bonds."""
        balance = await wallet_with_timelocked.get_total_balance(include_fidelity_bonds=False)
        # MD0: 150k, MD1: 250k = 400k
        assert balance == 400_000

    def test_select_utxos_excludes_fidelity_bonds_by_default(
        self, wallet_with_timelocked: WalletService
    ):
        """select_utxos() excludes fidelity bond UTXOs by default."""
        selected = wallet_with_timelocked.select_utxos(0, 100_000, min_confirmations=1)
        # Should select 100k UTXO, not the 500k fidelity bond
        assert len(selected) == 1
        assert selected[0].value == 100_000
        assert not selected[0].is_fidelity_bond

    def test_select_utxos_cannot_reach_fidelity_bond_amount(
        self, wallet_with_timelocked: WalletService
    ):
        """select_utxos() fails when needing fidelity bond funds to reach target.

        In md0 this is a privacy-driven error because merging is forbidden.
        """
        # Request 200k - more than non-FB 150k, largest single UTXO is 100k
        with pytest.raises(ValueError, match="Cannot merge non-CJ md0 UTXOs for privacy reasons"):
            wallet_with_timelocked.select_utxos(0, 200_000, min_confirmations=1)

    def test_get_all_utxos_excludes_fidelity_bonds_by_default(
        self, wallet_with_timelocked: WalletService
    ):
        """get_all_utxos() excludes fidelity bond UTXOs by default."""
        all_utxos = wallet_with_timelocked.get_all_utxos(0, min_confirmations=1)
        # Should only include 2 regular UTXOs, not the fidelity bond
        assert len(all_utxos) == 2
        assert all(not u.is_fidelity_bond for u in all_utxos)

    def test_get_all_utxos_include_fidelity_bonds(self, wallet_with_timelocked: WalletService):
        """get_all_utxos(include_fidelity_bonds=True) includes fidelity bond UTXOs."""
        all_utxos = wallet_with_timelocked.get_all_utxos(
            0, min_confirmations=1, include_fidelity_bonds=True
        )
        # Should include all 3 UTXOs
        assert len(all_utxos) == 3
        assert any(u.is_fidelity_bond for u in all_utxos)

    def test_select_utxos_with_merge_excludes_fidelity_bonds_by_default(
        self, wallet_with_timelocked: WalletService
    ):
        """select_utxos_with_merge() excludes fidelity bond UTXOs by default."""
        selected = wallet_with_timelocked.select_utxos_with_merge(
            1, 250_000, min_confirmations=1, merge_algorithm="greedy"
        )
        # Should only include 2 regular UTXOs in md1
        assert len(selected) == 2
        assert all(not u.is_fidelity_bond for u in selected)
        assert sum(u.value for u in selected) == 250_000
        with pytest.raises(ValueError, match="Insufficient funds"):
            wallet_with_timelocked.select_utxos_with_merge(
                1, 300_000, min_confirmations=1, merge_algorithm="greedy"
            )

    def test_select_utxos_with_merge_include_fidelity_bonds(
        self, wallet_with_timelocked: WalletService
    ):
        """select_utxos_with_merge(include_fidelity_bonds=True) includes fidelity bonds."""
        selected = wallet_with_timelocked.select_utxos_with_merge(
            1, 550_000, min_confirmations=1, merge_algorithm="greedy", include_fidelity_bonds=True
        )
        # Funding requires the explicitly enabled bond; greedy prunes the 200k coin.
        assert len(selected) == 2
        assert any(u.is_fidelity_bond for u in selected)
        assert sum(u.value for u in selected) == 550_000


class TestSyncFidelityBondDeduplication:
    """Tests that sync_fidelity_bonds does not duplicate outpoints in cache."""

    @pytest.mark.asyncio
    async def test_repeat_sync_does_not_duplicate_cached_bond(
        self, wallet_with_timelocked: WalletService
    ):
        locktime = 1893456000
        address = wallet_with_timelocked.get_fidelity_bond_address(0, locktime)
        wallet_with_timelocked.backend.get_utxos = AsyncMock(
            return_value=[
                UTXOInfo(
                    txid="d" * 64,
                    vout=0,
                    value=500_000,
                    address=address,
                    confirmations=100,
                    scriptpubkey="0020" + "ee" * 32,
                    path="",
                    mixdepth=0,
                    locktime=locktime,
                )
            ]
        )

        await wallet_with_timelocked.sync_fidelity_bonds([locktime])
        await wallet_with_timelocked.sync_fidelity_bonds([locktime])

        outpoints = [
            (u.txid, u.vout)
            for u in wallet_with_timelocked.utxo_cache.get(0, [])
            if u.address == address
        ]
        assert outpoints.count(("d" * 64, 0)) == 1


class TestSyncFidelityBondAddressCache:
    """sync_fidelity_bonds with explicit bond_addresses must register the
    addresses in the wallet caches.

    Regression test: on light-client backends (Neutrino) the maker syncs
    bonds via sync_all -> sync_fidelity_bonds(bond_addresses=...). Before
    the fix, this path never populated address_cache, so
    get_key_for_address() returned None for the bond address and the maker
    failed every bond proof with "Bond missing pubkey".
    """

    @pytest.mark.asyncio
    async def test_explicit_bond_addresses_populate_caches(self, test_mnemonic: str, mock_backend):
        from jmcore.timenumber import timestamp_to_timenumber

        from jmwallet.wallet.address import script_to_p2wsh_address

        ws = WalletService(
            mnemonic=test_mnemonic,
            backend=mock_backend,
            network="regtest",
            mixdepth_count=5,
            gap_limit=20,
        )

        locktime = 1893456000
        timenumber = timestamp_to_timenumber(locktime)
        # Derive the canonical bond address without the caching side effects
        # of get_fidelity_bond_address() so the cache starts empty.
        script = ws.get_fidelity_bond_script(timenumber, locktime)
        address = script_to_p2wsh_address(script, ws.network)
        assert address.lower() not in ws.address_cache

        mock_backend.get_utxos = AsyncMock(
            return_value=[
                UTXOInfo(
                    txid="e" * 64,
                    vout=0,
                    value=1_000_000,
                    address=address,
                    confirmations=100,
                    scriptpubkey="0020" + "ff" * 32,
                    path="",
                    mixdepth=0,
                    locktime=locktime,
                )
            ]
        )

        await ws.sync_fidelity_bonds([], bond_addresses=[(address, locktime, timenumber)])

        addr_lower = address.lower()
        assert ws.address_cache[addr_lower] == (0, 2, timenumber)
        assert ws.fidelity_bond_locktime_cache[addr_lower] == locktime

        # The maker derives the bond key through get_key_for_address()
        key = ws.get_key_for_address(address)
        assert key is not None
        expected = ws.get_fidelity_bond_key(timenumber, locktime)
        assert key.get_public_key_bytes(compressed=True) == expected.get_public_key_bytes(
            compressed=True
        )

    @pytest.mark.asyncio
    async def test_external_bond_address_only_caches_locktime(
        self, test_mnemonic: str, mock_backend
    ):
        """External bonds (index=-1) have no derivable key: only the locktime
        is cached, so get_key_for_address() must not derive a bogus key."""
        ws = WalletService(
            mnemonic=test_mnemonic,
            backend=mock_backend,
            network="regtest",
            mixdepth_count=5,
            gap_limit=20,
        )

        locktime = 1893456000
        address = "bcrt1q" + "external" * 5

        await ws.sync_fidelity_bonds([], bond_addresses=[(address, locktime, -1)])

        assert address.lower() not in ws.address_cache
        assert ws.fidelity_bond_locktime_cache[address.lower()] == locktime
        assert ws.get_key_for_address(address) is None


class TestFreezeToggleAndUnfreezeAll:
    """Tests for freeze toggling and the bulk unfreeze path.

    Every UTXO is toggleable in the freeze manager, fidelity bonds included:
    a frozen still-locked bond stays out of the sweep fallback and coin
    control once its timelock expires.
    """

    def _utxos(self) -> list[UTXOInfo]:
        import time

        future = int(time.time()) + 10 * 365 * 24 * 3600  # ~10 years out
        return [
            # Frozen regular UTXO -> unfreeze.
            UTXOInfo(
                txid="e" * 64,
                vout=0,
                value=100_000,
                address="bc1qnormal",
                confirmations=10,
                scriptpubkey="0014" + "11" * 20,
                path="m/84'/0'/0'/0/0",
                mixdepth=0,
                frozen=True,
            ),
            # Frozen LOCKED fidelity bond (locktime far in the future) -> skip.
            UTXOInfo(
                txid="f" * 64,
                vout=1,
                value=500_000,
                address="bc1qlockedbond",
                confirmations=100,
                scriptpubkey="0020" + "22" * 32,
                path="m/84'/0'/0'/2/0",
                mixdepth=0,
                locktime=future,
                frozen=True,
            ),
            # Frozen EXPIRED fidelity bond (locktime in the past) -> unfreeze.
            UTXOInfo(
                txid="b" * 64,
                vout=0,
                value=300_000,
                address="bc1qexpiredbond",
                confirmations=100,
                scriptpubkey="0020" + "44" * 32,
                path="m/84'/0'/0'/2/1",
                mixdepth=0,
                locktime=1,  # 1970, expired
                frozen=True,
            ),
            # Unfrozen regular UTXO -> ignored.
            UTXOInfo(
                txid="a" * 64,
                vout=2,
                value=50_000,
                address="bc1qunfrozen",
                confirmations=3,
                scriptpubkey="0014" + "33" * 20,
                path="m/84'/0'/0'/0/1",
                mixdepth=0,
                frozen=False,
            ),
        ]

    def test_unfreeze_all_unfreezes_bonds_too(self) -> None:
        from jmwallet.cli.freeze import _unfreeze_utxos

        wallet = MagicMock()
        utxos = self._utxos()

        unfrozen_count = _unfreeze_utxos(wallet, utxos)

        # Every frozen UTXO is unfrozen, including the still-locked bond: its
        # frozen flag is deliberate (it keeps the bond out of the sweep
        # fallback and coin control once the timelock expires), but "unfreeze
        # all" clears all flags alike.
        assert unfrozen_count == 3
        unfrozen_outpoints = {call.args[0] for call in wallet.toggle_freeze_utxo.call_args_list}
        assert unfrozen_outpoints == {utxo.outpoint for utxo in utxos[:3]}

    def test_toggle_expired_bond_calls_wallet_toggle(self) -> None:
        from jmwallet.cli.freeze import _FreezeTUIState, _toggle_selected_utxo

        wallet = MagicMock()
        expired_bond = self._utxos()[2]
        state = _FreezeTUIState(cursor_pos=0)

        _toggle_selected_utxo(state, [expired_bond], wallet)

        wallet.toggle_freeze_utxo.assert_called_once_with(expired_bond.outpoint)
        assert state.error_message is None

    def test_toggle_locked_bond_calls_wallet_toggle(self) -> None:
        from jmwallet.cli.freeze import _FreezeTUIState, _toggle_selected_utxo

        wallet = MagicMock()
        locked_bond = self._utxos()[1]
        state = _FreezeTUIState(cursor_pos=0)

        _toggle_selected_utxo(state, [locked_bond], wallet)

        # Still-locked bonds toggle like any other UTXO: a frozen locked bond
        # stays out of the sweep fallback and coin control once its timelock
        # expires.
        wallet.toggle_freeze_utxo.assert_called_once_with(locked_bond.outpoint)
        assert state.error_message is None


class TestFreezeCursorNavigation:
    """Tests for freeze-TUI cursor navigation skipping mixdepth separators."""

    def _items(self) -> list[UTXOInfo | None]:
        from jmwallet.cli.freeze import _build_display_items

        # mixdepth 0: one bond only; mixdepth 1: one regular UTXO. After sorting
        # by path the bond (branch 2) sorts after any md0 regular, but here md0
        # has *only* a bond so index 0 is a (selectable) bond.
        utxos = [
            UTXOInfo(
                txid="b" * 64,
                vout=0,
                value=500_000,
                address="bc1qbond",
                confirmations=100,
                scriptpubkey="0020" + "22" * 32,
                path="m/84'/0'/0'/2/0:1893456000",
                mixdepth=0,
                locktime=1893456000,
            ),
            UTXOInfo(
                txid="a" * 64,
                vout=0,
                value=100_000,
                address="bc1qregular",
                confirmations=10,
                scriptpubkey="0014" + "11" * 20,
                path="m/84'/0'/1'/0/0",
                mixdepth=1,
            ),
        ]
        return _build_display_items(utxos)

    def test_seek_skips_separators_only(self) -> None:
        from jmwallet.cli.freeze import _seek_selectable

        items = self._items()
        # Layout: [bond(0), None(1), regular(2)]. The bond is selectable like
        # any UTXO, so seeking forward from it stays put; starting on the
        # separator, seeking skips it in either direction.
        assert items[1] is None
        assert _seek_selectable(items, 0, 1) == 0
        assert _seek_selectable(items, 1, 1) == 2
        assert _seek_selectable(items, 1, -1) == 0

    def test_seek_falls_back_to_opposite_direction(self) -> None:
        from jmwallet.cli.freeze import _seek_selectable

        items = self._items()
        last = len(items) - 1  # the regular UTXO
        # Seeking *forward* from the last selectable item finds nothing ahead,
        # so it falls back and stays on a selectable item rather than running
        # off the end.
        assert _seek_selectable(items, last, 1) == last

    def test_seek_single_bond_is_selectable(self) -> None:
        from jmwallet.cli.freeze import _build_display_items, _seek_selectable

        only_bond = _build_display_items(
            [
                UTXOInfo(
                    txid="b" * 64,
                    vout=0,
                    value=500_000,
                    address="bc1qbond",
                    confirmations=100,
                    scriptpubkey="0020" + "22" * 32,
                    path="m/84'/0'/0'/2/0:1893456000",
                    mixdepth=0,
                    locktime=1893456000,
                )
            ]
        )
        # The single bond is selectable like any UTXO, so the cursor stays put.
        assert _seek_selectable(only_bond, 0, 1) == 0

    def test_seek_expired_bond_is_selectable(self) -> None:
        from jmwallet.cli.freeze import _build_display_items, _seek_selectable

        items = _build_display_items(
            [
                UTXOInfo(
                    txid="c" * 64,
                    vout=0,
                    value=300_000,
                    address="bc1qexpiredbond",
                    confirmations=100,
                    scriptpubkey="0020" + "44" * 32,
                    path="m/84'/0'/0'/2/1",
                    mixdepth=0,
                    locktime=1,  # 1970, expired -> selectable in the freeze manager
                ),
                UTXOInfo(
                    txid="a" * 64,
                    vout=0,
                    value=100_000,
                    address="bc1qregular",
                    confirmations=10,
                    scriptpubkey="0014" + "11" * 20,
                    path="m/84'/0'/1'/0/0",
                    mixdepth=1,
                ),
            ]
        )
        # Layout: [expired bond(0), None(1), regular(2)]. The expired bond is
        # selectable, so seeking from it stays put.
        assert _seek_selectable(items, 0, 1) == 0


class TestFreezeBranchGroupSeparators:
    """Branch-grouped freeze list renders labelled separators like the selector."""

    def _utxo(
        self,
        txid_char: str,
        *,
        mixdepth: int,
        path: str,
        address: str | None = None,
    ) -> UTXOInfo:
        return UTXOInfo(
            txid=txid_char * 64,
            vout=0,
            value=100_000,
            address=address or f"bc1q{txid_char}addr",
            confirmations=10,
            scriptpubkey="0014" + "11" * 20,
            path=path,
            mixdepth=mixdepth,
        )

    def _grouped_items(self) -> list[UTXOInfo | None]:
        from jmwallet.utxo_tui import build_display_items

        utxos = [
            self._utxo("a", mixdepth=0, path="m/84'/0'/0'/0/0"),
            self._utxo("b", mixdepth=0, path="m/84'/0'/0'/1/0"),
            self._utxo("c", mixdepth=1, path="m/84'/0'/1'/0/0"),
            self._utxo("d", mixdepth=1, path="m/84'/0'/1'/1/0"),
        ]
        return build_display_items(utxos, branch_groups=True)

    def _render(self, items: list[UTXOInfo | None]) -> dict[tuple[int, int], str]:
        from jmwallet.cli.freeze import _render_freeze_screen

        screen = MagicMock()
        # 26 rows so the grouped fixture's mixdepth-1 group is inside the
        # scroll window (list_start 7 costs two rows over the old layout).
        screen.getmaxyx.return_value = (26, 160)
        wallet = MagicMock()
        wallet.wallet_fingerprint = "abcd1234"
        with patch("curses.color_pair", return_value=0):
            _render_freeze_screen(screen, items, 2, 0, None, False, wallet, "w.mnemonic")
        return {(call.args[0], call.args[1]): call.args[2] for call in screen.addstr.call_args_list}

    def test_first_group_gets_full_title(self) -> None:
        written = self._render(self._grouped_items())
        # Layout starts [None (blank), None (separator), first UTXO, ...]:
        # the separator at row 8 introduces mixdepth 0's external branch
        # (the one-line status block sits above the table: list_start 7).
        # Framed layout: table content starts at column 1, right border at
        # the last usable column 159 (sep_width = width - 1; the 160th cell
        # is the terminal's unwritable bottom-right quirk column).
        assert written[(8, 2)] == "Mixdepth 0"
        assert written[(8, 12)] == " — "
        assert written[(8, 15)] == "external addresses "
        # The rest of the line (up to the right border) is padded with dashes.
        assert written[(8, 34)] == "-" * (159 - 34 - 1)
        assert written[(8, 159)] == "|"

    def test_branch_change_replaces_title_keeps_branch_column(self) -> None:
        written = self._render(self._grouped_items())
        # Row 10: placeholder dashes replace the title; the branch name stays
        # column-flush with the full title above (column 16).
        assert written[(10, 2)] == "-" * len("Mixdepth 0")
        assert written[(10, 12)] == " — "
        assert written[(10, 15)] == "internal addresses "
        assert written[(10, 34)] == "-" * (159 - 34 - 1)

    def test_new_mixdepth_gets_full_title_after_blank_row(self) -> None:
        written = self._render(self._grouped_items())
        # Rows 7 and 12 are blank border rows (borders only); row 13 opens
        # mixdepth 1.
        assert (7, 2) not in written
        assert written[(7, 0)] == "|" and written[(7, 159)] == "|"
        assert (12, 2) not in written
        assert written[(12, 0)] == "|" and written[(12, 159)] == "|"
        assert written[(13, 2)] == "Mixdepth 1"
        assert written[(13, 15)] == "external addresses "

    def test_trailing_separator_renders_plain_dash_line(self) -> None:
        written = self._render([None])
        # Without a following group the separator is a plain dash line inside
        # the frame (inner width = separator width minus the border columns).
        assert written[(7, 1)] == "-" * 158
        assert written[(7, 159)] == "|"

    def test_cursor_seeks_past_leading_separators(self) -> None:
        from jmwallet.cli.freeze import _seek_selectable

        items = self._grouped_items()
        assert _seek_selectable(items, 0, 1) == 2

    def test_address_shown_in_every_row(self) -> None:
        """No address dedup: consecutive rows with the same address show it."""
        from jmwallet.utxo_tui import build_display_items

        same = "bc1qsameaddress"
        items = build_display_items(
            [
                self._utxo("a", mixdepth=0, path="m/84'/0'/0'/0/0", address=same),
                self._utxo("b", mixdepth=0, path="m/84'/0'/0'/0/1", address=same),
            ],
            branch_groups=True,
        )
        written = self._render(items)
        # Layout [None (blank, row 7), None (separator, row 8), a(9), b(10)]
        # (one-line status block above the table):
        # both UTXO rows show the full address, no "..." placeholder.
        assert same in written[(9, 1)]
        assert same in written[(10, 1)]


# Heights below 7 (title rules + one-line status header) + footer (11 or 12
# rows) + table line only draw the resize prompt instead; with the taller
# bond footer the minimum test height is 21 (20 leaves no list row when
# bonds exist).
@pytest.mark.parametrize("height", [21, 24, 40])
@pytest.mark.parametrize("has_bonds", [False, True])
@pytest.mark.parametrize("cursor_pos", [0, 14, 20])
def test_freeze_viewport_keeps_selected_utxo_above_footer(
    height: int, has_bonds: bool, cursor_pos: int
) -> None:
    import curses

    from jmwallet.cli.freeze import _render_freeze_screen

    utxos: list[UTXOInfo | None] = [
        UTXOInfo(
            txid=f"{index + 1:064x}",
            vout=0,
            value=100_000,
            address=f"bcrt1qviewport{index}",
            confirmations=10,
            scriptpubkey="0014" + "11" * 20,
            path=f"m/84'/1'/0'/0/{index}",
            mixdepth=0,
        )
        for index in range(21)
    ]
    if has_bonds:
        bond = utxos[-1]
        assert bond is not None
        bond.locktime = 1
        bond.scriptpubkey = "0020" + "22" * 32
        bond.path = "m/84'/1'/0'/2/0"

    screen = MagicMock()
    screen.getmaxyx.return_value = (height, 160)
    wallet = MagicMock()
    wallet.wallet_fingerprint = "abcd1234"
    with patch("curses.color_pair", return_value=0):
        scroll_offset, list_height, _resize_reason = _render_freeze_screen(
            screen, utxos, cursor_pos, 0, None, False, wallet, "w.mnemonic"
        )

    # Footer: separator + Freeze Details + 1-2 stats lines + separator +
    # UTXO Status + 1 status line (the cursor coin is unlabeled: no
    # description line) + separator + Controls + controls line + blank
    # == 10 rows, plus one bond stats line and one bond status line when
    # bonds exist (the bonded coin's "Active Fidelity Bond" description
    # wraps as its own status line). (No note row: conditional since
    # 2026-11-15, and this wallet has no reuse and no error. No status
    # padding: max-reserve dropped 2026-11-15 -- the status block follows
    # the cursor coin, so the footer is cursor-dependent: the bonded coin's
    # description adds a status line only while the cursor stands on it.)
    cursor_on_bond = has_bonds and cursor_pos == len(utxos) - 1
    footer_rows = 10 + (1 if has_bonds else 0) + (1 if cursor_on_bond else 0)
    separator_row = height - footer_rows
    # One blank row stays below the footer box (black frame at the screen's
    # bottom edge). List rows start below the one-line status header
    # (list_start = 7: title rules 1-2, status line 3, rule 4, header 5,
    # rule 6).
    assert list_height == separator_row - 8
    assert scroll_offset <= cursor_pos < scroll_offset + list_height

    selected_rows = [
        call.args[0]
        for call in screen.addstr.call_args_list
        if len(call.args) == 4 and call.args[3] & curses.A_REVERSE
    ]
    assert selected_rows == [7 + cursor_pos - scroll_offset]
    assert 7 <= selected_rows[0] < separator_row


class TestFreezeFooterStats:
    """Tests for the freeze-TUI footer statistics lines.

    Two lines, never mixing regular UTXOs and fidelity bonds: line 1 covers
    non-bond UTXOs (Total | Frozen | Spendable), line 2 covers bonds
    (Fidelity Bonds | Frozen/Locked | Spendable) and is omitted when the
    wallet has none. On the bond line, Spendable counts expired, unfrozen
    bonds; Frozen/Locked collects bonds that are frozen or still timelocked.
    Each line's segments sum to that line's total.
    """

    def _utxos(self) -> list[UTXOInfo]:
        import time

        future = int(time.time()) + 10 * 365 * 24 * 3600  # ~10 years out
        return [
            # Frozen regular UTXO.
            UTXOInfo(
                txid="e" * 64,
                vout=0,
                value=100_000,
                address="bc1qnormal",
                confirmations=10,
                scriptpubkey="0014" + "11" * 20,
                path="m/84'/0'/0'/0/0",
                mixdepth=0,
                frozen=True,
            ),
            # Frozen LOCKED fidelity bond (locktime far in the future).
            UTXOInfo(
                txid="f" * 64,
                vout=1,
                value=500_000,
                address="bc1qlockedbond",
                confirmations=100,
                scriptpubkey="0020" + "22" * 32,
                path="m/84'/0'/0'/2/0",
                mixdepth=0,
                locktime=future,
                frozen=True,
            ),
            # Frozen EXPIRED fidelity bond (locktime in the past).
            UTXOInfo(
                txid="b" * 64,
                vout=0,
                value=300_000,
                address="bc1qexpiredbond",
                confirmations=100,
                scriptpubkey="0020" + "44" * 32,
                path="m/84'/0'/0'/2/1",
                mixdepth=0,
                locktime=1,  # 1970, expired
                frozen=True,
            ),
            # Unfrozen regular UTXO.
            UTXOInfo(
                txid="a" * 64,
                vout=2,
                value=50_000,
                address="bc1qunfrozen",
                confirmations=3,
                scriptpubkey="0014" + "33" * 20,
                path="m/84'/0'/0'/0/1",
                mixdepth=0,
                frozen=False,
            ),
            # Unfrozen EXPIRED fidelity bond (spendable like a regular UTXO,
            # but reported on the separate bond line).
            UTXOInfo(
                txid="c" * 64,
                vout=1,
                value=200_000,
                address="bc1qspendablebond",
                confirmations=100,
                scriptpubkey="0020" + "55" * 32,
                path="m/84'/0'/0'/2/2",
                mixdepth=0,
                locktime=1,  # 1970, expired
                frozen=False,
            ),
        ]

    def test_footer_two_lines_separate_bonds(self) -> None:
        from jmwallet.cli.freeze import _format_freeze_footer_stats

        footer = _format_freeze_footer_stats(self._utxos())

        assert footer == (
            " Total(w/o FBs): 150,000 sats (2 UTXOs) | "
            "Frozen: 100,000 sats (1 UTXO) | "
            "Spendable: 50,000 sats (1 UTXO)\n"
            " Fidelity Bonds: 1,000,000 sats (3 UTXOs) | "
            "Frozen/Locked: 800,000 sats (2 UTXOs) | "
            "Spendable: 200,000 sats (1 UTXO)"
        )

    def test_footer_without_bonds(self) -> None:
        from jmwallet.cli.freeze import _format_freeze_footer_stats

        footer = _format_freeze_footer_stats([self._utxos()[0], self._utxos()[3]])

        # No bonds: single line, plain "Total" label.
        assert footer == (
            " Total: 150,000 sats (2 UTXOs) | "
            "Frozen: 100,000 sats (1 UTXO) | "
            "Spendable: 50,000 sats (1 UTXO)"
        )


# ---------------------------------------------------------------------------
# Frozen UTXO filtering tests
# ---------------------------------------------------------------------------


@pytest.fixture
def wallet_with_frozen(test_mnemonic: str, mock_backend) -> WalletService:
    """Create a WalletService with some frozen UTXOs."""
    ws = WalletService(
        mnemonic=test_mnemonic,
        backend=mock_backend,
        network="regtest",
        mixdepth_count=5,
        gap_limit=20,
    )

    ws.utxo_cache = {
        0: [
            UTXOInfo(
                txid="a" * 64,
                vout=0,
                value=100_000,
                address="bcrt1test1",
                confirmations=10,
                scriptpubkey="0014" + "aa" * 20,
                path="m/84'/0'/0'/0/0",
                mixdepth=0,
                frozen=True,  # Frozen
            ),
            UTXOInfo(
                txid="b" * 64,
                vout=0,
                value=50_000,
                address="bcrt1test2",
                confirmations=5,
                scriptpubkey="0014" + "bb" * 20,
                path="m/84'/0'/0'/0/1",
                mixdepth=0,
            ),
            UTXOInfo(
                txid="c" * 64,
                vout=0,
                value=30_000,
                address="bcrt1test3",
                confirmations=3,
                scriptpubkey="0014" + "cc" * 20,
                path="m/84'/0'/0'/0/2",
                mixdepth=0,
            ),
        ],
        1: [
            UTXOInfo(
                txid="d" * 64,
                vout=0,
                value=100_000,
                address="bcrt1test4",
                confirmations=10,
                scriptpubkey="0014" + "dd" * 20,
                path="m/84'/0'/1'/0/0",
                mixdepth=1,
                frozen=True,
            ),
            UTXOInfo(
                txid="e" * 64,
                vout=0,
                value=50_000,
                address="bcrt1test5",
                confirmations=5,
                scriptpubkey="0014" + "ee" * 20,
                path="m/84'/0'/1'/0/1",
                mixdepth=1,
            ),
            UTXOInfo(
                txid="f" * 64,
                vout=0,
                value=30_000,
                address="bcrt1test6",
                confirmations=3,
                scriptpubkey="0014" + "ff" * 20,
                path="m/84'/0'/1'/0/2",
                mixdepth=1,
            ),
        ],
    }

    return ws


class TestFrozenUTXOFiltering:
    """Tests that frozen UTXOs are excluded from coin selection and balances."""

    def test_select_utxos_excludes_frozen(self, wallet_with_frozen: WalletService):
        """select_utxos() skips frozen UTXOs."""
        selected = wallet_with_frozen.select_utxos(0, 40_000, min_confirmations=1)
        # Should select the 50k UTXO (not the frozen 100k)
        assert len(selected) == 1
        assert selected[0].value == 50_000
        assert not selected[0].frozen

    def test_select_utxos_insufficient_due_to_frozen(self, wallet_with_frozen: WalletService):
        """select_utxos() raises when frozen UTXOs would be needed.

        In md0 this is a privacy-driven error: no single UTXO covers the
        target and merging is forbidden.
        """
        # Spendable md0: 50k + 30k, but only single UTXO allowed.
        # Largest eligible (50k) < 90k -> raises.
        with pytest.raises(ValueError, match="Cannot merge non-CJ md0 UTXOs for privacy reasons"):
            wallet_with_frozen.select_utxos(0, 90_000, min_confirmations=1)

    def test_get_all_utxos_excludes_frozen(self, wallet_with_frozen: WalletService):
        """get_all_utxos() does not return frozen UTXOs."""
        all_utxos = wallet_with_frozen.get_all_utxos(0, min_confirmations=1)
        assert len(all_utxos) == 2
        assert all(not u.frozen for u in all_utxos)

    def test_select_utxos_with_merge_excludes_frozen(self, wallet_with_frozen: WalletService):
        """select_utxos_with_merge() greedy mode excludes frozen UTXOs."""
        selected = wallet_with_frozen.select_utxos_with_merge(
            1, 30_000, min_confirmations=1, merge_algorithm="greedy"
        )
        assert [u.value for u in selected] == [30_000]
        assert all(not u.frozen for u in selected)
        with pytest.raises(ValueError, match="Insufficient funds"):
            wallet_with_frozen.select_utxos_with_merge(
                1, 90_000, min_confirmations=1, merge_algorithm="greedy"
            )

    @pytest.mark.asyncio
    async def test_get_balance_excludes_frozen(self, wallet_with_frozen: WalletService):
        """get_balance() excludes frozen UTXOs from the total."""
        balance = await wallet_with_frozen.get_balance(0)
        # Spendable: 50k + 30k = 80k (not 180k)
        assert balance == 80_000

    @pytest.mark.asyncio
    async def test_get_total_balance_excludes_frozen(self, wallet_with_frozen: WalletService):
        """get_total_balance() excludes frozen UTXOs across all mixdepths."""
        balance = await wallet_with_frozen.get_total_balance()
        # MD0: 80k (100k frozen out of 180k)
        # MD1: 80k (100k frozen out of 180k)
        # Total: 160k
        assert balance == 160_000


class TestFrozenUTXOWithFidelityBonds:
    """Tests for frozen UTXOs combined with fidelity bond filtering."""

    @pytest.fixture
    def wallet_frozen_and_fb(self, test_mnemonic: str, mock_backend) -> WalletService:
        """WalletService with both frozen and fidelity bond UTXOs."""
        ws = WalletService(
            mnemonic=test_mnemonic,
            backend=mock_backend,
            network="regtest",
            mixdepth_count=5,
            gap_limit=20,
        )

        ws.utxo_cache = {
            0: [
                UTXOInfo(
                    txid="a" * 64,
                    vout=0,
                    value=100_000,
                    address="bcrt1test1",
                    confirmations=10,
                    scriptpubkey="0014" + "aa" * 20,
                    path="m/84'/0'/0'/0/0",
                    mixdepth=0,
                    frozen=True,  # Frozen regular UTXO
                ),
                UTXOInfo(
                    txid="b" * 64,
                    vout=0,
                    value=500_000,
                    address="bcrt1timelocked",
                    confirmations=100,
                    scriptpubkey="0020" + "bb" * 32,
                    path="m/84'/0'/0'/2/0:1893456000",
                    mixdepth=0,
                    locktime=1893456000,  # Fidelity bond
                ),
                UTXOInfo(
                    txid="c" * 64,
                    vout=0,
                    value=50_000,
                    address="bcrt1test3",
                    confirmations=5,
                    scriptpubkey="0014" + "cc" * 20,
                    path="m/84'/0'/0'/0/2",
                    mixdepth=0,
                ),
            ],
            1: [],
        }

        return ws

    @pytest.mark.asyncio
    async def test_balance_excludes_both_frozen_and_fb(self, wallet_frozen_and_fb: WalletService):
        """Balance excluding FBs also excludes frozen UTXOs."""
        balance = await wallet_frozen_and_fb.get_balance(0, include_fidelity_bonds=False)
        # Only the 50k unfrozen, non-FB UTXO
        assert balance == 50_000

    @pytest.mark.asyncio
    async def test_balance_includes_fb_but_excludes_frozen(
        self, wallet_frozen_and_fb: WalletService
    ):
        """Balance including FBs still excludes frozen UTXOs."""
        balance = await wallet_frozen_and_fb.get_balance(0, include_fidelity_bonds=True)
        # 500k FB + 50k unfrozen = 550k (not the 100k frozen)
        assert balance == 550_000

    def test_select_excludes_both(self, wallet_frozen_and_fb: WalletService):
        """select_utxos() excludes both frozen and FB UTXOs."""
        selected = wallet_frozen_and_fb.select_utxos(0, 40_000, min_confirmations=1)
        assert len(selected) == 1
        assert selected[0].value == 50_000
        assert not selected[0].frozen
        assert not selected[0].is_fidelity_bond

    @pytest.fixture
    def wallet_frozen_bond(self, test_mnemonic: str, mock_backend) -> WalletService:
        """WalletService whose only fidelity bond UTXO is also marked frozen.

        Reproduces the real-world report where a funded, ACTIVE bond is
        persisted as frozen (e.g. via the freeze TUI/metadata store) and is
        therefore re-flagged ``frozen=True`` by ``_apply_frozen_state`` on
        every sync. The bond must still be reported by the informational
        helpers (and the basic ``jm-wallet info`` ``(+... FB)`` annotation),
        because the maker still advertises it and ``list-bonds`` still shows
        it as ACTIVE.
        """
        ws = WalletService(
            mnemonic=test_mnemonic,
            backend=mock_backend,
            network="regtest",
            mixdepth_count=5,
            gap_limit=20,
        )

        ws.utxo_cache = {
            0: [
                UTXOInfo(
                    txid="b" * 64,
                    vout=0,
                    value=500_000,
                    address="bcrt1timelocked",
                    confirmations=100,
                    scriptpubkey="0020" + "bb" * 32,
                    path="m/84'/0'/0'/2/0:1893456000",
                    mixdepth=0,
                    locktime=1893456000,  # Fidelity bond
                    frozen=True,  # Persisted frozen (the bug condition)
                ),
            ],
            1: [],
        }

        return ws

    @pytest.mark.asyncio
    async def test_fidelity_bond_balance_counts_frozen_bond(
        self, wallet_frozen_bond: WalletService
    ):
        """A frozen fidelity bond is still counted by get_fidelity_bond_balance().

        The ``frozen`` flag is orthogonal to a bond's informational value:
        the bond is already excluded from coin selection by being timelocked.
        Hiding it here previously made the bond vanish from the basic
        ``jm-wallet info`` view while remaining visible in the extended view,
        in ``list-bonds`` (ACTIVE), and in the maker orderbook.
        """
        balance = await wallet_frozen_bond.get_fidelity_bond_balance(0)
        assert balance == 500_000

    @pytest.mark.asyncio
    async def test_frozen_bond_balance_matches_extended_view(
        self, wallet_frozen_bond: WalletService
    ):
        """Basic-view FB balance equals the extended-view FB balance for a frozen bond.

        The basic view annotation is driven by ``get_fidelity_bond_balance``
        while the extended view sums ``get_fidelity_bond_addresses_info``
        balances. Both must agree so the bond does not appear in one view and
        silently disappear from the other.
        """
        # Mirror the address/locktime caches populated during a real sync so
        # the extended-view helper can resolve the bond address.
        bond_utxo = wallet_frozen_bond.utxo_cache[0][0]
        wallet_frozen_bond.address_cache[bond_utxo.address] = (0, 2, 0)
        wallet_frozen_bond.fidelity_bond_locktime_cache[bond_utxo.address] = bond_utxo.locktime

        basic_balance = await wallet_frozen_bond.get_fidelity_bond_balance(0)
        extended_balance = sum(
            info.balance for info in wallet_frozen_bond.get_fidelity_bond_addresses_info()
        )
        assert basic_balance == extended_balance == 500_000


# ---------------------------------------------------------------------------
# Hot-reload of metadata store tests
# ---------------------------------------------------------------------------


class TestApplyFrozenStateHotReload:
    """Tests that _apply_frozen_state() re-reads metadata from disk."""

    def test_apply_picks_up_external_changes(self, test_mnemonic: str, mock_backend, tmp_path):
        """_apply_frozen_state() sees changes written by another process."""
        from jmwallet.wallet.utxo_metadata import UTXOMetadataStore

        metadata_path = tmp_path / "wallet_metadata.jsonl"

        # Create wallet with metadata store
        ws = WalletService(
            mnemonic=test_mnemonic,
            backend=mock_backend,
            network="regtest",
            mixdepth_count=5,
            gap_limit=20,
        )
        ws.metadata_store = UTXOMetadataStore(path=metadata_path)
        ws.metadata_store.load()

        outpoint_a = "a" * 64 + ":0"

        # Pre-populate UTXO cache
        ws.utxo_cache = {
            0: [
                UTXOInfo(
                    txid="a" * 64,
                    vout=0,
                    value=100_000,
                    address="bcrt1test1",
                    confirmations=10,
                    scriptpubkey="0014" + "aa" * 20,
                    path="m/84'/0'/0'/0/0",
                    mixdepth=0,
                ),
            ],
        }

        # Simulate external process writing to the metadata file
        external_store = UTXOMetadataStore(path=metadata_path)
        external_store.freeze(outpoint_a)

        # Verify the UTXO is not yet frozen in our wallet's cache
        assert not ws.utxo_cache[0][0].frozen

        # Apply frozen state -- should re-read from disk
        ws._apply_frozen_state()

        # Now the UTXO should be frozen
        assert ws.utxo_cache[0][0].frozen

    def test_apply_clears_stale_frozen_state(self, test_mnemonic: str, mock_backend, tmp_path):
        """_apply_frozen_state() clears frozen state when metadata file changes."""
        from jmwallet.wallet.utxo_metadata import UTXOMetadataStore

        metadata_path = tmp_path / "wallet_metadata.jsonl"

        ws = WalletService(
            mnemonic=test_mnemonic,
            backend=mock_backend,
            network="regtest",
            mixdepth_count=5,
            gap_limit=20,
        )
        ws.metadata_store = UTXOMetadataStore(path=metadata_path)

        outpoint_a = "a" * 64 + ":0"

        ws.utxo_cache = {
            0: [
                UTXOInfo(
                    txid="a" * 64,
                    vout=0,
                    value=100_000,
                    address="bcrt1test1",
                    confirmations=10,
                    scriptpubkey="0014" + "aa" * 20,
                    path="m/84'/0'/0'/0/0",
                    mixdepth=0,
                    frozen=True,  # Currently frozen in cache
                ),
            ],
        }

        # Freeze it in the metadata store first
        ws.metadata_store.freeze(outpoint_a)
        ws._apply_frozen_state()
        assert ws.utxo_cache[0][0].frozen

        # Now simulate external process unfreezing it
        external_store = UTXOMetadataStore(path=metadata_path)
        external_store.load()
        external_store.unfreeze(outpoint_a)

        # Apply again -- should re-read and clear the frozen state
        ws._apply_frozen_state()
        assert not ws.utxo_cache[0][0].frozen

    def test_apply_no_metadata_store_is_noop(self, test_mnemonic: str, mock_backend):
        """_apply_frozen_state() is a no-op when metadata_store is None."""
        ws = WalletService(
            mnemonic=test_mnemonic,
            backend=mock_backend,
            network="regtest",
            mixdepth_count=5,
            gap_limit=20,
        )
        ws.metadata_store = None
        ws.utxo_cache = {
            0: [
                UTXOInfo(
                    txid="a" * 64,
                    vout=0,
                    value=100_000,
                    address="bcrt1test1",
                    confirmations=10,
                    scriptpubkey="0014" + "aa" * 20,
                    path="m/84'/0'/0'/0/0",
                    mixdepth=0,
                ),
            ],
        }

        # Should not raise
        ws._apply_frozen_state()
        assert not ws.utxo_cache[0][0].frozen


class TestSetUtxosFrozen:
    """WalletService.set_utxos_frozen: batched freeze/unfreeze (issue #596)."""

    def _attach_store(self, ws, tmp_path):
        from jmwallet.wallet.utxo_metadata import UTXOMetadataStore

        ws.metadata_store = UTXOMetadataStore(path=tmp_path / "wallet_metadata.jsonl")
        ws.metadata_store.load()

    def test_updates_cache_in_both_directions(self, wallet_service, tmp_path):
        self._attach_store(wallet_service, tmp_path)
        a = "a" * 64 + ":0"
        b = "b" * 64 + ":0"
        wallet_service.freeze_utxo(b)

        wallet_service.set_utxos_frozen([(a, True), (b, False)])

        by_outpoint = {u.outpoint: u for u in wallet_service.utxo_cache[0]}
        assert by_outpoint[a].frozen is True
        assert by_outpoint[b].frozen is False

    def test_updates_every_match_not_just_the_first(self, wallet_service, tmp_path):
        """The single-outpoint helpers return at the first hit; a batch cannot."""
        self._attach_store(wallet_service, tmp_path)
        cached = [u for utxos in wallet_service.utxo_cache.values() for u in utxos]
        outpoints = [u.outpoint for u in cached]
        assert len(outpoints) > 1, "fixture should cache more than one UTXO"

        wallet_service.set_utxos_frozen([(op, True) for op in outpoints])

        assert all(u.frozen for u in cached)

    def test_persists_through_the_store(self, wallet_service, tmp_path):
        from jmwallet.wallet.utxo_metadata import UTXOMetadataStore

        self._attach_store(wallet_service, tmp_path)
        a = "a" * 64 + ":0"

        wallet_service.set_utxos_frozen([(a, True)])

        reloaded = UTXOMetadataStore(path=tmp_path / "wallet_metadata.jsonl")
        reloaded.load()
        assert reloaded.is_frozen(a)

    def test_duplicate_outpoint_raises(self, wallet_service, tmp_path):
        self._attach_store(wallet_service, tmp_path)
        a = "a" * 64 + ":0"

        with pytest.raises(ValueError, match="Duplicate outpoint"):
            wallet_service.set_utxos_frozen([(a, True), (a, False)])

    def test_without_store_raises(self, wallet_service):
        wallet_service.metadata_store = None

        with pytest.raises(RuntimeError, match="without a data directory"):
            wallet_service.set_utxos_frozen([("a" * 64 + ":0", True)])
