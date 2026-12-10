"""Tests for manual maker selection (``coinjoin --maker``)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from _taker_test_helpers import initialize_test_commitment_history, make_taker_config, make_utxo
from jmcore.models import Offer, OfferType
from loguru import logger
from typer.testing import CliRunner, Result

from taker.cli import app
from taker.orderbook import MaxCjFee, OrderbookManager
from taker.taker import Taker, TakerState

runner = CliRunner()


def _offer(nick: str, *, minsize: int = 10_000, bond_value: int = 100_000) -> Offer:
    return Offer(
        counterparty=nick,
        oid=0,
        ordertype=OfferType.SW0_ABSOLUTE,
        minsize=minsize,
        maxsize=100_000_000,
        txfee=0,
        cjfee=100,
        fidelity_bond_value=bond_value,
    )


def _orderbook() -> list[Offer]:
    return [
        _offer("maker1"),
        _offer("maker2"),
        _offer("maker3", bond_value=0),
        _offer("maker4"),
        _offer("bigonly", minsize=50_000_000),
    ]


def _manager(tmp_path: Path, **kwargs: object) -> OrderbookManager:
    manager = OrderbookManager(
        MaxCjFee(abs_fee=50_000, rel_fee="0.1"),
        bondless_require_zero_fee=False,
        data_dir=tmp_path,
        **kwargs,  # type: ignore[arg-type]
    )
    manager.update_offers(_orderbook())
    return manager


class TestOrderbookOnlyNicks:
    def test_selects_exactly_the_chosen_makers(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        chosen = {"maker2", "maker3"}

        for _ in range(30):
            orders, fee = manager.select_makers(cj_amount=1_000_000, n=2, only_nicks=chosen)
            assert set(orders) == chosen
            assert fee == 200

    def test_chosen_maker_overrides_soft_ignore_list(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        manager.add_ignored_maker("maker2")

        orders, _ = manager.select_makers(cj_amount=1_000_000, n=2, only_nicks={"maker1", "maker2"})

        assert set(orders) == {"maker1", "maker2"}

    def test_never_falls_back_to_other_makers(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)

        orders, _ = manager.select_makers(
            cj_amount=1_000_000, n=2, only_nicks={"maker1", "bigonly"}
        )

        assert set(orders) == {"maker1"}

    def test_own_wallet_nick_stays_excluded(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path, own_wallet_nicks={"maker4"})

        orders, _ = manager.select_makers(cj_amount=1_000_000, n=2, only_nicks={"maker1", "maker4"})

        assert set(orders) == {"maker1"}

    def test_sweep_selects_exactly_the_chosen_makers(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        chosen = {"maker1", "maker4"}

        orders, cj_amount, fee = manager.select_makers_for_sweep(
            total_input_value=10_000_000, my_txfee=1_000, n=2, only_nicks=chosen
        )

        assert set(orders) == chosen
        assert cj_amount + fee + 1_000 == 10_000_000

    def test_describe_unavailable_makers(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path, own_wallet_nicks={"maker4"})

        reasons = manager.describe_unavailable_makers({"ghost", "bigonly", "maker4"})

        assert reasons["ghost"] == "has no offer in the current orderbook"
        assert reasons["bigonly"].startswith("has no eligible offer")
        assert reasons["maker4"] == "is one of this wallet's own nicks"


UTXO = make_utxo(value=25_000_000, confirmations=10)
EXPLICIT_INPUT = [f"{UTXO.txid}:{UTXO.vout}"]


def _wallet() -> AsyncMock:
    utxos = [UTXO]
    wallet = AsyncMock()
    wallet.mixdepth_count = 5
    wallet.wallet_fingerprint = "deadbeef"
    wallet.utxo_cache = {0: utxos}
    wallet.get_utxos = AsyncMock(return_value=utxos)
    wallet.get_locked_input_outpoints = Mock(return_value=set())
    wallet.get_new_internal_address = Mock(return_value="bcrt1qinternaldest")
    wallet.reserve_coinjoin_inputs = Mock(return_value=True)
    wallet.release_coinjoin_inputs = Mock()
    wallet.select_utxos = Mock(return_value=utxos)
    wallet.get_all_utxos = Mock(return_value=utxos)
    wallet.get_key_for_address = Mock(return_value=None)
    return wallet


def _backend() -> AsyncMock:
    backend = AsyncMock()
    backend.can_provide_neutrino_metadata = Mock(return_value=False)
    backend.requires_neutrino_metadata = Mock(return_value=False)
    backend.get_mempool_min_fee = AsyncMock(return_value=None)
    backend.get_block_height = AsyncMock(return_value=840_000)
    return backend


def _taker(tmp_path: Path, minimum_makers: int = 1) -> Taker:
    initialize_test_commitment_history(tmp_path)
    config = make_taker_config(
        select_utxos=False,
        taker_utxo_age=5,
        counterparty_count=5,
        minimum_makers=minimum_makers,
        max_maker_replacement_attempts=3,
        fee_rate=1.0,
        data_dir=tmp_path,
    )
    taker = Taker(_wallet(), _backend(), config)
    taker.directory_client.fetch_orderbook = AsyncMock(return_value=_orderbook())
    taker._update_offers_with_bond_values = AsyncMock()  # type: ignore[method-assign]
    commitment = Mock()
    commitment.commitment.commitment = bytes.fromhex("ab" * 32)
    taker.podle_manager.generate_fresh_commitment = Mock(  # type: ignore[method-assign]
        return_value=commitment
    )
    taker._run_fill_with_replacements = AsyncMock(return_value=False)  # type: ignore[method-assign]
    return taker


@pytest.mark.asyncio
async def test_coinjoin_uses_only_chosen_makers_without_replacement(tmp_path: Path) -> None:
    taker = _taker(tmp_path)

    result = await taker.do_coinjoin(
        amount=1_000_000,
        destination="INTERNAL",
        mixdepth=0,
        input_utxos=EXPLICIT_INPUT,
        chosen_makers={"maker1", "maker2"},
    )

    assert result is None
    taker._run_fill_with_replacements.assert_awaited_once()
    kwargs = taker._run_fill_with_replacements.await_args.kwargs
    assert set(kwargs["selected_offers"]) == {"maker1", "maker2"}
    assert kwargs["max_replacement_attempts"] == 0


@pytest.mark.asyncio
async def test_coinjoin_fails_when_a_chosen_maker_is_unavailable(tmp_path: Path) -> None:
    taker = _taker(tmp_path)

    result = await taker.do_coinjoin(
        amount=1_000_000,
        destination="INTERNAL",
        mixdepth=0,
        chosen_makers={"maker1", "ghost"},
    )

    assert result is None
    assert taker.state == TakerState.FAILED
    assert taker.last_failure_reason == "1 chosen maker(s) cannot be used"
    taker._run_fill_with_replacements.assert_not_awaited()


def _capture_errors() -> tuple[list[str], int]:
    records: list[str] = []
    handler_id = logger.add(lambda m: records.append(m.record["message"]), level="ERROR")
    return records, handler_id


@pytest.mark.asyncio
async def test_coinjoin_names_missing_chosen_maker_in_sparse_orderbook(tmp_path: Path) -> None:
    taker = _taker(tmp_path)
    taker.directory_client.fetch_orderbook = AsyncMock(return_value=[_offer("maker1")])

    records, handler_id = _capture_errors()
    try:
        result = await taker.do_coinjoin(
            amount=1_000_000,
            destination="INTERNAL",
            mixdepth=0,
            chosen_makers={"maker1", "ghost"},
        )
    finally:
        logger.remove(handler_id)

    assert result is None
    assert taker.last_failure_reason == "1 chosen maker(s) cannot be used"
    assert "Chosen maker ghost has no offer in the current orderbook" in records
    taker._update_offers_with_bond_values.assert_not_awaited()


@pytest.mark.asyncio
async def test_coinjoin_names_chosen_maker_without_neutrino_compat(tmp_path: Path) -> None:
    taker = _taker(tmp_path)
    taker.backend.requires_neutrino_metadata = Mock(return_value=True)
    legacy = _offer("maker2").model_copy(update={"features": {"peerlist_features": True}})
    taker.directory_client.fetch_orderbook = AsyncMock(return_value=[_offer("maker1"), legacy])

    records, handler_id = _capture_errors()
    try:
        result = await taker.do_coinjoin(
            amount=1_000_000,
            destination="INTERNAL",
            mixdepth=0,
            chosen_makers={"maker1", "maker2"},
        )
    finally:
        logger.remove(handler_id)

    assert result is None
    assert taker.last_failure_reason == "1 chosen maker(s) cannot be used"
    assert (
        "Chosen maker maker2 does not support neutrino_compat, which this backend requires"
        in records
    )
    taker._update_offers_with_bond_values.assert_not_awaited()


@pytest.mark.asyncio
async def test_coinjoin_rejects_fewer_chosen_makers_than_minimum(tmp_path: Path) -> None:
    taker = _taker(tmp_path, minimum_makers=3)

    result = await taker.do_coinjoin(
        amount=1_000_000,
        destination="INTERNAL",
        mixdepth=0,
        chosen_makers={"maker1", "maker2"},
    )

    assert result is None
    assert taker.last_failure_reason == (
        "Chose 2 maker(s), but at least 3 are required (minimum_makers)"
    )
    taker.directory_client.fetch_orderbook.assert_not_awaited()


def _invoke_coinjoin(args: list[str]) -> tuple[Result, MagicMock, AsyncMock]:
    config = MagicMock()
    config.network.value = "regtest"
    config.backend_type = "descriptor_wallet"
    resolved = MagicMock(mnemonic="test mnemonic", bip39_passphrase="", creation_height=None)
    with (
        patch("taker.cli.setup_cli", return_value=MagicMock()),
        patch("taker.cli.ensure_config_file"),
        patch("taker.cli.resolve_mnemonic", return_value=resolved),
        patch("taker.cli.build_taker_config", return_value=config) as build_config,
        patch("taker.cli._run_coinjoin", new_callable=AsyncMock) as run,
    ):
        result = runner.invoke(app, ["coinjoin", "--amount", "100000", *args])
    return result, build_config, run


def test_cli_maker_sets_counterparties_and_forwards_nicks() -> None:
    result, build_config, run = _invoke_coinjoin(["--maker", "J5a", "--maker", "J5b"])

    assert result.exit_code == 0, result.output
    assert build_config.call_args.kwargs["counterparties"] == 2
    assert run.await_args is not None
    assert run.await_args.kwargs["chosen_makers"] == {"J5a", "J5b"}


@pytest.mark.parametrize(
    "args",
    [
        ["--maker", "J5a", "--maker", "J5a"],
        ["--maker", "J5a", "--maker", "J5b", "--counterparties", "3"],
    ],
)
def test_cli_rejects_inconsistent_maker_lists(args: list[str]) -> None:
    result, build_config, run = _invoke_coinjoin(args)

    assert result.exit_code == 1
    build_config.assert_not_called()
    run.assert_not_awaited()
