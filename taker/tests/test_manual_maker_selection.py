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

    def test_describe_unavailable_makers_names_the_bondless_fee_rule(self, tmp_path: Path) -> None:
        # maker3 has no bond and charges a fee, so bondless_require_zero_fee
        # drops it before selection. The reason must name that rule.
        manager = OrderbookManager(MaxCjFee(abs_fee=50_000, rel_fee="0.1"), data_dir=tmp_path)
        manager.update_offers(_orderbook())

        orders, _ = manager.select_makers(cj_amount=1_000_000, n=2, only_nicks={"maker1", "maker3"})
        assert set(orders) == {"maker1"}

        reasons = manager.describe_unavailable_makers({"maker3", "bigonly"})

        assert "bondless_require_zero_fee" in reasons["maker3"]
        assert "bondless_require_zero_fee" not in reasons["bigonly"]

    def test_bondless_fee_rule_is_named_only_when_enabled(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)  # bondless_require_zero_fee=False

        reasons = manager.describe_unavailable_makers({"maker3"})

        assert reasons["maker3"].startswith("has no eligible offer")
        assert "fidelity bond and charges" not in reasons["maker3"]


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


def _invoke_coinjoin(
    args: list[str], configured_count: int | None = None, minimum_makers: int = 1
) -> tuple[Result, MagicMock, AsyncMock]:
    settings = MagicMock()
    settings.taker.counterparty_count = configured_count
    settings.taker.minimum_makers = minimum_makers
    config = MagicMock()
    config.network.value = "regtest"
    config.backend_type = "descriptor_wallet"
    resolved = MagicMock(mnemonic="test mnemonic", bip39_passphrase="", creation_height=None)
    with (
        patch("taker.cli.setup_cli", return_value=settings),
        patch("taker.cli.ensure_config_file"),
        patch("taker.cli.resolve_mnemonic", return_value=resolved),
        patch("taker.cli.build_taker_config", return_value=config) as build_config,
        patch("taker.cli._run_coinjoin", new_callable=AsyncMock) as run,
    ):
        result = runner.invoke(app, ["coinjoin", "--amount", "100000", *args])
    return result, build_config, run


def _maker_args(*nicks: str) -> list[str]:
    return [arg for nick in nicks for arg in ("--maker", nick)]


def test_cli_maker_matches_configured_count_and_forwards_nicks() -> None:
    result, build_config, run = _invoke_coinjoin(_maker_args("J5a", "J5b"), configured_count=2)

    assert result.exit_code == 0, result.output
    # The count is not overridden, so minimum_makers is not lowered to it.
    assert build_config.call_args.kwargs["counterparties"] is None
    assert run.await_args is not None
    assert run.await_args.kwargs["chosen_makers"] == {"J5a", "J5b"}


def test_cli_maker_with_explicit_counterparties() -> None:
    result, build_config, _ = _invoke_coinjoin(
        [*_maker_args("J5a"), "--counterparties", "1"], configured_count=8
    )

    assert result.exit_code == 0, result.output
    assert build_config.call_args.kwargs["counterparties"] == 1


def test_cli_maker_accepts_default_range_when_count_is_unset() -> None:
    nicks = [f"J5m{i}" for i in range(8)]
    result, build_config, _ = _invoke_coinjoin(_maker_args(*nicks), configured_count=None)

    assert result.exit_code == 0, result.output
    assert build_config.call_args.kwargs["counterparties"] is None


@pytest.mark.parametrize(
    ("nicks", "configured_count"),
    [
        (["J5a"], 8),
        (["J5a", "J5b"], 3),
        (["J5a"], None),
        ([f"J5m{i}" for i in range(11)], None),
    ],
)
def test_cli_rejects_maker_count_that_does_not_match(
    nicks: list[str], configured_count: int | None
) -> None:
    result, build_config, run = _invoke_coinjoin(
        _maker_args(*nicks), configured_count=configured_count
    )

    assert result.exit_code == 1
    build_config.assert_not_called()
    run.assert_not_awaited()


@pytest.mark.parametrize(
    ("args", "configured_count"),
    [
        (["--maker", "J5a", "--counterparties", "1"], 8),
        (["--maker", "J5a", "--maker", "J5b"], 2),
    ],
)
def test_cli_rejects_fewer_makers_than_minimum(
    args: list[str], configured_count: int | None
) -> None:
    # Building the config would lower minimum_makers to the maker count.
    result, build_config, run = _invoke_coinjoin(
        args, configured_count=configured_count, minimum_makers=4
    )

    assert result.exit_code == 1
    build_config.assert_not_called()
    run.assert_not_awaited()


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


@pytest.mark.asyncio
async def test_podle_retry_keeps_chosen_maker_that_was_on_the_ignore_list() -> None:
    from taker.coinjoin_session import CoinJoinSession
    from taker.models import MakerSession, PhaseResult

    chosen = {nick: _offer(nick) for nick in ("maker1", "maker2", "maker3")}
    with patch.object(Taker, "__init__", lambda self, *args, **kwargs: None):
        taker = Taker.__new__(Taker)
    taker._session = CoinJoinSession()
    taker._session.attach(taker)
    taker._session.cj_amount = 1_000_000
    taker._session.maker_target_count = len(chosen)
    taker._session.preselected_utxos = [make_utxo(value=25_000_000)]
    taker._session._fee_rate = taker._session._randomized_fee_rate = 1.0
    taker._session.maker_sessions = {
        nick: MakerSession(nick=nick, offer=offer) for nick, offer in chosen.items()
    }
    taker._session.podle_commitment = MagicMock()
    taker._session.podle_commitment.commitment.commitment = bytes.fromhex("ab" * 32)
    taker._session.verify_own_inputs = AsyncMock(return_value=True)  # type: ignore[method-assign]
    taker.config = MagicMock()
    taker.config.minimum_makers = 1
    taker.config.taker_utxo_retries = 3
    taker.directory_client = MagicMock()
    taker.directory_client.clients = {}
    taker.directory_client.prefer_direct_connections = False
    taker.orderbook_manager = MagicMock()
    # maker3 was ignored by an earlier round; --maker let it back in on purpose.
    taker.orderbook_manager.ignored_makers = {"maker3"}
    taker.podle_manager = MagicMock()
    taker._preflight_fee_headroom = Mock(return_value=True)  # type: ignore[method-assign]
    taker._activate_coinjoin_log_context = Mock()  # type: ignore[method-assign]

    retried_with: list[set[str]] = []

    async def phase_fill() -> PhaseResult:
        if not retried_with:
            retried_with.append(set())
            return PhaseResult(
                success=False, blacklist_error=True, blacklist_makers=["maker1", "maker2"]
            )
        retried_with.append(set(taker._session.maker_sessions))
        return PhaseResult(success=True)

    taker._session._phase_fill = phase_fill  # type: ignore[method-assign]
    notifier = MagicMock()
    notifier.notify_coinjoin_start = AsyncMock()
    with (
        patch("taker.taker.get_notifier", return_value=notifier),
        patch("jmcore.commitment_blacklist.add_commitment"),
    ):
        ok = await taker._run_fill_with_replacements(
            destination="bcrt1qdest",
            selected_offers=chosen,
            required_features=None,
            mixdepth=0,
            get_private_key=MagicMock(),
            max_replacement_attempts=0,
        )

    assert ok is True
    assert retried_with[1] == {"maker1", "maker2", "maker3"}


def test_sweep_keeps_chosen_maker_whose_offer_fits_the_final_amount(tmp_path: Path) -> None:
    # The usual sweep estimate assumes 0.1% per maker (about 9,980,000 sats here).
    # With the real fees the final amount is about 9,910,000, which fits tight's
    # maxsize of 9,950,000, so the estimate must not rule tight out.
    expensive = _offer("expensive").model_copy(update={"cjfee": 50_000})
    tight = _offer("tight").model_copy(
        update={"ordertype": OfferType.SW0_RELATIVE, "cjfee": "0.004", "maxsize": 9_950_000}
    )
    manager = OrderbookManager(
        MaxCjFee(abs_fee=100_000, rel_fee="0.01"),
        bondless_require_zero_fee=False,
        data_dir=tmp_path,
    )
    manager.update_offers([expensive, tight])

    selected, cj_amount, _ = manager.select_makers_for_sweep(
        total_input_value=10_000_000,
        my_txfee=0,
        n=2,
        only_nicks={"expensive", "tight"},
    )

    assert set(selected) == {"expensive", "tight"}
    assert cj_amount <= tight.maxsize


def test_sweep_estimate_ignores_cheap_offer_out_of_range(tmp_path: Path) -> None:
    # Pricing split's free offer would put the sweep at about 9,950,000 sats,
    # but that offer only goes up to 1,000,000. Its relative offer fits the
    # real amount (about 9,910,000) and must not be ruled out by the estimate.
    free_small = _offer("split").model_copy(update={"cjfee": 0, "maxsize": 1_000_000})
    relative = _offer("split").model_copy(
        update={
            "oid": 1,
            "ordertype": OfferType.SW0_RELATIVE,
            "cjfee": "0.004",
            "maxsize": 9_920_000,
        }
    )
    expensive = _offer("expensive").model_copy(update={"cjfee": 50_000})
    manager = OrderbookManager(
        MaxCjFee(abs_fee=100_000, rel_fee="0.01"),
        bondless_require_zero_fee=False,
        data_dir=tmp_path,
    )
    manager.update_offers([free_small, relative, expensive])

    selected, cj_amount, _ = manager.select_makers_for_sweep(
        total_input_value=10_000_000,
        my_txfee=0,
        n=2,
        only_nicks={"split", "expensive"},
    )

    assert set(selected) == {"split", "expensive"}
    assert selected["split"].oid == 1
    assert cj_amount <= relative.maxsize


def test_sweep_estimate_skips_offer_above_the_fee_grid(tmp_path: Path) -> None:
    # With fee rounding on, a fee above the largest grid value cannot be paid.
    # The maker's other offer is valid, so the sweep must still go ahead.
    above_grid = _offer("split").model_copy(update={"cjfee": 20_000})
    on_grid = _offer("split").model_copy(update={"oid": 1})
    manager = OrderbookManager(
        MaxCjFee(abs_fee=100_000, rel_fee="0.01"),
        bondless_require_zero_fee=False,
        data_dir=tmp_path,
        round_up_cj_fees=True,
    )
    manager.update_offers([above_grid, on_grid, _offer("maker1")])

    selected, _, _ = manager.select_makers_for_sweep(
        total_input_value=10_000_000,
        my_txfee=0,
        n=2,
        only_nicks={"split", "maker1"},
    )

    assert set(selected) == {"split", "maker1"}
    assert selected["split"].oid == 1


def test_sweep_keeps_the_offers_the_estimate_validated(tmp_path: Path) -> None:
    # split's cheap offer would put the sweep at 9,940,000 sats, above its
    # maxsize, so the estimate settles on the relative offer (about 9,910,000).
    # At that amount the cheap offer looks fine and is cheaper, so it must not
    # replace the relative offer and push the final amount out of its range.
    relative = _offer("split").model_copy(
        update={"ordertype": OfferType.SW0_RELATIVE, "cjfee": "0.004"}
    )
    cheap = _offer("split").model_copy(update={"oid": 1, "cjfee": 10_000, "maxsize": 9_930_000})
    expensive = _offer("expensive").model_copy(update={"cjfee": 50_000})
    manager = OrderbookManager(
        MaxCjFee(abs_fee=100_000, rel_fee="0.01"),
        bondless_require_zero_fee=False,
        data_dir=tmp_path,
    )
    manager.update_offers([relative, cheap, expensive])

    selected, cj_amount, _ = manager.select_makers_for_sweep(
        total_input_value=10_000_000,
        my_txfee=0,
        n=2,
        only_nicks={"split", "expensive"},
    )

    assert set(selected) == {"split", "expensive"}
    assert selected["split"].oid == 0
    assert cj_amount <= cheap.maxsize


def test_sweep_estimate_skips_unaffordable_combination(tmp_path: Path) -> None:
    # split's first offer charges more than the whole balance. The search must
    # move on to its other offer instead of giving up.
    unaffordable = _offer("split").model_copy(update={"cjfee": 10_000_001})
    affordable = _offer("split").model_copy(update={"oid": 1})
    manager = OrderbookManager(
        MaxCjFee(abs_fee=20_000_000, rel_fee="0.01"),
        bondless_require_zero_fee=False,
        data_dir=tmp_path,
    )
    manager.update_offers([unaffordable, affordable, _offer("maker1")])

    selected, _, _ = manager.select_makers_for_sweep(
        total_input_value=10_000_000,
        my_txfee=0,
        n=2,
        only_nicks={"split", "maker1"},
    )

    assert set(selected) == {"split", "maker1"}
    assert selected["split"].oid == 1


def test_sweep_estimate_reports_too_many_combinations(tmp_path: Path) -> None:
    nicks = [f"maker{i}" for i in range(13)]
    offers = []
    for nick in nicks:
        offers.append(_offer(nick))
        offers.append(_offer(nick).model_copy(update={"oid": 1, "cjfee": 200}))
    manager = OrderbookManager(
        MaxCjFee(abs_fee=100_000, rel_fee="0.01"),
        bondless_require_zero_fee=False,
        data_dir=tmp_path,
    )
    manager.update_offers(offers)
    records: list[str] = []
    handler_id = logger.add(lambda m: records.append(m.record["message"]), level="WARNING")
    try:
        manager.select_makers_for_sweep(
            total_input_value=10_000_000,
            my_txfee=0,
            n=len(nicks),
            only_nicks=set(nicks),
        )
    finally:
        logger.remove(handler_id)

    assert any("combinations" in message for message in records)
