"""Silent makers are excluded in-process but only attributable failures are persisted.

A configured directory can drop relayed messages, so a maker that never answers
cannot be told apart from a maker the relay silenced. Persisting such makers to
``ignored_makers.txt`` would let a relay ban honest makers permanently.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from jmcore.models import Offer, OfferType

from taker.models import PhaseResult
from taker.orderbook import OrderbookManager
from taker.taker import MakerSession, Taker


def _offer(nick: str) -> Offer:
    return Offer(
        counterparty=nick,
        oid=0,
        ordertype=OfferType.SW0_RELATIVE,
        minsize=10_000,
        maxsize=100_000_000,
        txfee=500,
        cjfee="0.001",
    )


def _manager(tmp_path: Path) -> OrderbookManager:
    return OrderbookManager(max_cj_fee=MagicMock(), data_dir=tmp_path)


def _persisted(tmp_path: Path) -> set[str]:
    path = tmp_path / "ignored_makers.txt"
    if not path.exists():
        return set()
    return {line.strip() for line in path.read_text().splitlines() if line.strip()}


class TestOrderbookSoftIgnore:
    def test_soft_ignore_excludes_in_process_without_writing(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)

        manager.add_ignored_maker("J5silent", persist=False)

        assert "J5silent" in manager.ignored_makers
        assert not (tmp_path / "ignored_makers.txt").exists()

    def test_soft_entry_is_not_written_by_later_persisted_add(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)

        manager.add_ignored_maker("J5silent", persist=False)
        manager.add_ignored_maker("J5bad")

        assert _persisted(tmp_path) == {"J5bad"}
        assert manager.ignored_makers == {"J5silent", "J5bad"}

    def test_persisted_add_after_soft_add_persists(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)

        manager.add_ignored_maker("J5maker", persist=False)
        manager.add_ignored_maker("J5maker")

        assert _persisted(tmp_path) == {"J5maker"}

    def test_soft_add_does_not_demote_persisted_entry(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        manager.add_ignored_maker("J5maker")

        manager.add_ignored_maker("J5maker", persist=False)
        manager.add_ignored_maker("J5other")

        assert _persisted(tmp_path) == {"J5maker", "J5other"}

    def test_existing_file_entries_still_load(self, tmp_path: Path) -> None:
        (tmp_path / "ignored_makers.txt").write_text("J5old\n")

        manager = _manager(tmp_path)
        manager.add_ignored_maker("J5silent", persist=False)
        manager.add_ignored_maker("J5bad")

        assert _persisted(tmp_path) == {"J5old", "J5bad"}
        assert manager.ignored_makers == {"J5old", "J5silent", "J5bad"}

    def test_clear_removes_soft_and_persisted(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        manager.add_ignored_maker("J5silent", persist=False)
        manager.add_ignored_maker("J5bad")

        manager.clear_ignored_makers()
        manager.add_ignored_maker("J5new")

        assert manager.ignored_makers == {"J5new"}
        assert _persisted(tmp_path) == {"J5new"}

    def test_soft_entry_stays_excluded_from_selection(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        manager.add_ignored_maker("J5silent", persist=False)

        with patch("taker.orderbook.filter_offers") as filter_offers:
            filter_offers.return_value = []
            manager.update_offers([_offer("J5silent"), _offer("J5other")])
            manager.select_makers(cj_amount=1_000_000, n=1)

        ignored_args = [call.kwargs.get("ignored_makers") for call in filter_offers.call_args_list]
        assert any(args and "J5silent" in args for args in ignored_args)


def _taker(tmp_path: Path, minimum_makers: int = 2) -> Taker:
    from taker.coinjoin_session import CoinJoinSession

    with patch.object(Taker, "__init__", lambda self, *args, **kwargs: None):
        taker = Taker.__new__(Taker)
    taker._session = CoinJoinSession()
    taker._session.attach(taker)
    taker._session.cj_amount = 1_000_000
    taker._session.maker_target_count = minimum_makers
    taker.config = MagicMock()
    taker.config.minimum_makers = minimum_makers
    taker.config.taker_utxo_retries = 3
    taker.directory_client = MagicMock()
    taker.directory_client.clients = {}
    taker.directory_client.prefer_direct_connections = False
    taker.orderbook_manager = _manager(tmp_path)
    return taker


class TestCallSiteClassification:
    @pytest.mark.asyncio
    async def test_fill_timeout_is_soft_and_rejection_is_persisted(self, tmp_path: Path) -> None:
        taker = _taker(tmp_path)
        taker._session._phase_fill = AsyncMock(
            return_value=PhaseResult(
                success=False,
                failed_makers=["J5silent", "J5rejected"],
                silent_makers=["J5silent"],
            )
        )
        notifier = MagicMock()
        notifier.notify_coinjoin_start = AsyncMock()

        with patch("taker.taker.get_notifier", return_value=notifier):
            ok = await taker._run_fill_with_replacements(
                destination="bcrt1qdest",
                selected_offers={},
                required_features=None,
                mixdepth=0,
                get_private_key=MagicMock(),
                max_replacement_attempts=0,
            )

        assert ok is False
        assert {"J5silent", "J5rejected"} <= taker.orderbook_manager.ignored_makers
        assert _persisted(tmp_path) == {"J5rejected"}

    @pytest.mark.asyncio
    async def test_fill_minority_blacklist_promoted_silent_maker_stays_soft(
        self, tmp_path: Path
    ) -> None:
        taker = _taker(tmp_path)
        taker._session.maker_sessions = {
            f"J5maker{i}": MakerSession(nick=f"J5maker{i}", offer=_offer(f"J5maker{i}"))
            for i in range(5)
        }
        taker._session._phase_fill = AsyncMock(
            return_value=PhaseResult(
                success=False,
                failed_makers=["J5explicit", "J5silent"],
                silent_makers=["J5silent"],
                blacklist_error=True,
                blacklist_makers=["J5explicit", "J5silent"],
            )
        )
        notifier = MagicMock()
        notifier.notify_coinjoin_start = AsyncMock()

        with patch("taker.taker.get_notifier", return_value=notifier):
            await taker._run_fill_with_replacements(
                destination="bcrt1qdest",
                selected_offers={},
                required_features=None,
                mixdepth=0,
                get_private_key=MagicMock(),
                max_replacement_attempts=0,
            )

        assert _persisted(tmp_path) == {"J5explicit"}
        assert "J5silent" in taker.orderbook_manager.ignored_makers

    @pytest.mark.asyncio
    async def test_auth_timeout_is_soft_and_invalid_response_is_persisted(
        self, tmp_path: Path
    ) -> None:
        taker = _taker(tmp_path)
        taker._session._phase_auth = AsyncMock(
            return_value=PhaseResult(
                success=False,
                failed_makers=["J5silent", "J5invalid"],
                silent_makers=["J5silent"],
            )
        )

        ok = await taker._run_auth_with_replacements(
            required_features=None,
            get_private_key=MagicMock(),
            max_replacement_attempts=0,
        )

        assert ok is False
        assert {"J5silent", "J5invalid"} <= taker.orderbook_manager.ignored_makers
        assert _persisted(tmp_path) == {"J5invalid"}

    @pytest.mark.asyncio
    async def test_replacement_fill_timeout_is_soft_and_signed_error_is_persisted(
        self, tmp_path: Path
    ) -> None:
        taker = _taker(tmp_path)
        taker._session.podle_commitment = MagicMock()
        taker._session.podle_commitment.to_commitment_str = MagicMock(return_value="ab" * 32)
        taker._session.crypto_session = MagicMock()
        taker._session.send_fill = AsyncMock()
        binding = MagicMock()
        binding.channel_id = "directory:host:5222"
        binding.is_direct = False
        taker.directory_client.bind_session = MagicMock(return_value=binding)
        taker.directory_client.wait_for_responses = AsyncMock(
            return_value={"J5rejected": {"error": True, "data": "no"}}
        )

        failed: set[str] = set()
        await taker._fill_replacement_makers(
            {"J5silent": _offer("J5silent"), "J5rejected": _offer("J5rejected")}, failed
        )

        assert failed == {"J5silent", "J5rejected"}
        assert _persisted(tmp_path) == {"J5rejected"}
        assert "J5silent" in taker.orderbook_manager.ignored_makers


class TestPhaseSilenceAttribution:
    @pytest.mark.asyncio
    async def test_auth_phase_reports_only_unanswered_makers_as_silent(
        self, tmp_path: Path
    ) -> None:
        taker = _taker(tmp_path, minimum_makers=1)
        session = taker._session
        session.podle_commitment = MagicMock()
        session.podle_commitment.has_neutrino_metadata.return_value = False
        session.podle_commitment.to_revelation.return_value = {
            "utxo": "a" * 64 + ":0",
            "P": "p",
            "P2": "p2",
            "sig": "s",
            "e": "e",
        }
        taker.backend = MagicMock()
        taker.backend.requires_neutrino_metadata.return_value = False
        taker.config.max_maker_utxos = 0
        for nick in ("J5silent", "J5error"):
            maker = MakerSession(nick=nick, offer=_offer(nick))
            maker.crypto = MagicMock()
            maker.crypto.encrypt.return_value = "enc"
            session.maker_sessions[nick] = maker
        maker_ok = MakerSession(nick="J5ok", offer=_offer("J5ok"), responded_auth=True)
        session.maker_sessions["J5ok"] = maker_ok
        taker.directory_client.upgrade_channel_prefer_direct = MagicMock(
            side_effect=lambda nick, channel: channel
        )
        taker.directory_client.wait_for_responses = AsyncMock(
            return_value={"J5error": {"error": True, "data": "Failed to select UTXOs"}}
        )

        with (
            patch.object(session, "_route_bare_pubkey_sessions", AsyncMock(return_value=[])),
            patch.object(session, "_send_auth", AsyncMock(return_value=True)),
        ):
            result = await session._phase_auth()

        assert set(result.failed_makers) == {"J5silent", "J5error"}
        assert result.silent_makers == ["J5silent"]
