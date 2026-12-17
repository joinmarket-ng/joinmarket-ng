"""Tests for interactive maker selection (``coinjoin --select-makers``)."""

from __future__ import annotations

import curses
import sys
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
from jmcore.models import Offer, OfferType
from test_manual_maker_selection import (
    EXPLICIT_INPUT,
    _invoke_coinjoin,
    _maker_args,
    _manager,
    _offer,
    _taker,
)

import taker.maker_selector as maker_selector
from taker.maker_selector import (
    format_fee_policy,
    maker_row_cells,
    select_makers_interactive,
    toggle_blocked_reason,
)
from taker.orderbook import MakerChoice, MaxCjFee, OrderbookManager
from taker.taker import TakerState

CJ_AMOUNT = 1_000_000


def _bonded(nick: str, bond_value: int, txid_char: str, *, cjfee: int = 100) -> Offer:
    return Offer(
        counterparty=nick,
        oid=0,
        ordertype=OfferType.SW0_ABSOLUTE,
        minsize=10_000,
        maxsize=100_000_000,
        txfee=0,
        cjfee=cjfee,
        fidelity_bond_value=bond_value,
        fidelity_bond_data={"utxo_txid": txid_char * 64, "utxo_vout": 0},
    )


def _choices(*offers: Offer) -> list[MakerChoice]:
    manager = OrderbookManager(
        MaxCjFee(abs_fee=50_000, rel_fee="0.1"),
        bondless_require_zero_fee=False,
    )
    manager.update_offers(list(offers))
    return manager.selectable_makers(CJ_AMOUNT)


class TestSelectableMakers:
    def test_lists_eligible_makers_sorted_by_bond_then_fee(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        manager.update_offers(
            [
                _offer("small_bond", bond_value=10),
                _offer("big_bond", bond_value=1_000),
                _offer("no_bond", bond_value=0),
                _offer("bigonly", minsize=50_000_000),
            ]
            + [
                Offer(
                    counterparty="big_bond_cheap",
                    oid=0,
                    ordertype=OfferType.SW0_ABSOLUTE,
                    minsize=10_000,
                    maxsize=100_000_000,
                    txfee=0,
                    cjfee=50,
                    fidelity_bond_value=1_000,
                )
            ]
        )

        choices = manager.selectable_makers(CJ_AMOUNT)

        # bigonly's minimum is above the amount, so it cannot join.
        assert [c.nick for c in choices] == ["big_bond_cheap", "big_bond", "small_bond", "no_bond"]
        assert [c.fee for c in choices] == [50, 100, 100, 100]

    def test_keeps_each_makers_cheapest_offer(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path)
        expensive = _offer("maker1")
        cheap = expensive.model_copy(update={"oid": 1, "cjfee": 10})
        manager.update_offers([expensive, cheap])

        choices = manager.selectable_makers(CJ_AMOUNT)

        assert len(choices) == 1
        assert choices[0].offer.oid == 1
        assert choices[0].fee == 10

    def test_skips_own_nicks_and_flags_ignored_makers(self, tmp_path: Path) -> None:
        manager = _manager(tmp_path, own_wallet_nicks={"maker4"})
        manager.add_ignored_maker("maker2")

        ignored = {c.nick: c.ignored for c in manager.selectable_makers(CJ_AMOUNT)}

        assert "maker4" not in ignored
        assert ignored == {"maker1": False, "maker2": True, "maker3": False}

    def test_applies_the_bondless_fee_rule(self, tmp_path: Path) -> None:
        strict = OrderbookManager(MaxCjFee(abs_fee=50_000, rel_fee="0.1"), data_dir=tmp_path)
        strict.update_offers([_offer("maker1"), _offer("maker3", bond_value=0)])
        relaxed = _manager(tmp_path)  # bondless_require_zero_fee=False

        assert {c.nick for c in strict.selectable_makers(CJ_AMOUNT)} == {"maker1"}
        assert "maker3" in {c.nick for c in relaxed.selectable_makers(CJ_AMOUNT)}


@pytest.mark.parametrize(("equalize", "expected"), [(False, 400), (True, 600)])
def test_selection_fee_follows_the_fee_plan(tmp_path: Path, equalize: bool, expected: int) -> None:
    manager = OrderbookManager(
        MaxCjFee(abs_fee=50_000, rel_fee="0.1"), data_dir=tmp_path, equalize_cj_fees=equalize
    )
    manager.update_offers([_offer("cheap"), _offer("dear").model_copy(update={"cjfee": 300})])

    assert manager.selection_fee(manager.selectable_makers(CJ_AMOUNT), CJ_AMOUNT) == expected


SWEEP_MAX = 10_000_000


def _sweep_manager(tmp_path: Path, *offers: Offer) -> OrderbookManager:
    manager = OrderbookManager(
        MaxCjFee(abs_fee=50_000, rel_fee="0.1"), bondless_require_zero_fee=False, data_dir=tmp_path
    )
    manager.update_offers(list(offers))
    return manager


class TestSweepSelectionProblem:
    def test_names_the_maker_whose_range_misses_the_sweep_amount(self, tmp_path: Path) -> None:
        # Two fees of 100 sats put the sweep at 9,999,800, below b's minimum,
        # although b is listed for the 10,000,000 upper bound.
        manager = _sweep_manager(tmp_path, _offer("a"), _offer("b", minsize=9_999_900), _offer("c"))
        by_nick = {c.nick: c for c in manager.selectable_makers(SWEEP_MAX)}

        problem = manager.sweep_selection_problem([by_nick["a"], by_nick["b"]], SWEEP_MAX)

        assert problem == "These makers sweep 9,999,800 sats, outside the size range of b"
        assert manager.sweep_selection_problem([by_nick["a"], by_nick["c"]], SWEEP_MAX) is None

    def test_accepts_a_pick_that_sweeps_with_another_offer(self, tmp_path: Path) -> None:
        # b's cheapest offer is the listed one but misses the sweep amount;
        # its other offer fits, so the sweep selection can still use b.
        listed = _offer("b", minsize=9_999_900).model_copy(update={"cjfee": 50})
        other = _offer("b").model_copy(update={"oid": 1})
        manager = _sweep_manager(tmp_path, _offer("a"), listed, other)
        choices = manager.selectable_makers(SWEEP_MAX)
        assert {c.nick: c.offer.oid for c in choices} == {"a": 0, "b": 0}

        assert manager.sweep_selection_problem(choices, SWEEP_MAX) is None


class TestRowHelpers:
    def test_formats_fee_policies(self) -> None:
        relative = _offer("rel").model_copy(
            update={"ordertype": OfferType.SW0_RELATIVE, "cjfee": "0.0002"}
        )
        choices = _choices(_offer("abs"), relative)
        by_nick = {c.nick: c for c in choices}

        assert format_fee_policy(by_nick["abs"]) == "abs 100"
        assert format_fee_policy(by_nick["rel"]) == "rel 0.0002"

    def test_bondless_maker_shows_no_bond_value(self) -> None:
        (choice,) = _choices(_offer("no_bond", bond_value=0))

        assert maker_row_cells(choice)[1] == "-"

    def test_blocks_selection_beyond_the_required_count(self) -> None:
        choices = _choices(_offer("a"), _offer("b"), _offer("c"))

        reason = toggle_blocked_reason(choices, {0, 1}, 2, required=2)

        assert reason == "Already 2 makers selected - deselect one first"
        assert toggle_blocked_reason(choices, {0, 1}, 1, required=2) is None

    def test_blocks_second_maker_with_the_same_bond(self) -> None:
        choices = _choices(_bonded("alice", 500, "a"), _bonded("sybil", 400, "a"))

        reason = toggle_blocked_reason(choices, {0}, 1, required=2)

        assert reason == "sybil shares a fidelity bond with alice, which is already selected"


class FakeScreen:
    """Minimal curses window double fed with scripted key presses."""

    def __init__(self, keys: list[int], height: int = 20, width: int = 100) -> None:
        self._keys = deque(keys)
        self._height = height
        self._width = width
        self._rows: list[list[str]] = []
        self.frames: list[str] = []
        self.clear()

    def getmaxyx(self) -> tuple[int, int]:
        return self._height, self._width

    def clear(self) -> None:
        self._rows = [[" "] * self._width for _ in range(self._height)]

    def addstr(self, y: int, x: int, text: str, _attr: int = 0) -> None:
        assert 0 <= y < self._height and x + len(text) <= self._width, "off-screen write"
        self._rows[y][x : x + len(text)] = text

    def addnstr(self, y: int, x: int, text: str, count: int, attr: int = 0) -> None:
        self.addstr(y, x, text[:count], attr)

    def refresh(self) -> None:
        self.frames.append("\n".join("".join(row) for row in self._rows))

    def getch(self) -> int:
        assert self._keys, "picker asked for input after the scripted keys ran out"
        return self._keys.popleft()


@pytest.fixture
def no_curses_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_op(*_args: object, **_kwargs: object) -> None:
        pass

    monkeypatch.setattr(maker_selector.curses, "curs_set", no_op)
    monkeypatch.setattr(maker_selector.curses, "use_default_colors", no_op)
    monkeypatch.setattr(maker_selector.curses, "init_pair", no_op)
    monkeypatch.setattr(maker_selector.curses, "color_pair", lambda _n: 0)


def _run(
    screen: FakeScreen, choices: list[MakerChoice], required: int, **kwargs: object
) -> list[str]:
    result = maker_selector._run_maker_selector(
        cast(curses.window, screen),
        choices,
        required,
        "CoinJoin amount: 1,000,000 sats",
        **kwargs,  # type: ignore[arg-type]
    )
    assert not screen._keys, "picker returned before using every scripted key"
    return result


SPACE, ENTER, DOWN = ord(" "), ord("\n"), ord("j")


@pytest.mark.usefixtures("no_curses_setup")
class TestPicker:
    def test_returns_the_selected_nicks(self) -> None:
        choices = _choices(
            _offer("a", bond_value=3), _offer("b", bond_value=2), _offer("c", bond_value=1)
        )
        # Select a (cursor moves to b), skip b, select c, confirm.
        screen = FakeScreen([SPACE, DOWN, SPACE, ENTER])

        assert _run(screen, choices, required=2) == ["a", "c"]
        assert "Select exactly 2 makers" in screen.frames[0]
        assert "Selected 2 / 2" in screen.frames[-1]

    def test_confirm_needs_exactly_the_required_count(self) -> None:
        choices = _choices(_offer("a"), _offer("b"))
        screen = FakeScreen([SPACE, ENTER, SPACE, ENTER])

        assert _run(screen, choices, required=2) == ["a", "b"]
        assert any("Select exactly 2 makers (1 selected)" in f for f in screen.frames)

    def test_shows_why_a_bond_sibling_cannot_be_selected(self) -> None:
        choices = _choices(
            _bonded("alice", 500, "a"), _bonded("sybil", 400, "a"), _bonded("bob", 300, "b")
        )
        screen = FakeScreen([SPACE, SPACE, SPACE, ENTER])

        assert _run(screen, choices, required=2) == ["alice", "bob"]
        assert any("sybil shares a fidelity bond with alice" in f for f in screen.frames)

    def test_starts_with_the_given_selection_and_notice(self) -> None:
        choices = _choices(_offer("a"), _offer("b"), _offer("c"))
        screen = FakeScreen([ENTER])

        result = _run(screen, choices, 2, preselected=["a", "c"], notice="b cannot join")

        assert result == ["a", "c"]
        assert "b cannot join" in screen.frames[0]

    def test_shows_the_maker_fees_of_the_selection(self) -> None:
        choices = _choices(_offer("a"), _offer("b").model_copy(update={"cjfee": 300}))
        screen = FakeScreen([SPACE, SPACE, ord("q")])

        _run(screen, choices, 2, fee_total=lambda picked: sum(c.fee for c in picked))

        assert "Selected 0 / 2, maker fees: 0 sats" in screen.frames[0]
        assert "Selected 2 / 2, maker fees: 400 sats" in screen.frames[-1]

    def test_quit_cancels(self) -> None:
        choices = _choices(_offer("a"), _offer("b"))

        assert _run(FakeScreen([SPACE, ord("q")]), choices, required=1) == []

    def test_lists_makers_in_the_given_order(self) -> None:
        choices = _choices(_offer("low", bond_value=1), _offer("high", bond_value=9))
        frame = FakeScreen([ord("q")])
        _run(frame, choices, required=1)

        text = frame.frames[0]
        assert text.index("high") < text.index("low")
        assert "ignored makers list" not in text

    def test_flags_ignored_makers(self) -> None:
        choices = [
            replace(c, ignored=c.nick == "failed")
            for c in _choices(_offer("failed", bond_value=9), _offer("fresh", bond_value=1))
        ]
        screen = FakeScreen([ord("q")])
        _run(screen, choices, required=1)

        lines = screen.frames[0].splitlines()
        assert "! = on the ignored makers list" in lines[2]
        assert any(line.startswith("[ ]! failed") for line in lines)
        assert any(line.startswith("[ ]  fresh") for line in lines)


def test_picker_requires_a_terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    choices = _choices(_offer("a"), _offer("b"))

    with pytest.raises(RuntimeError, match="requires a terminal"):
        select_makers_interactive(choices, 1, CJ_AMOUNT)


def test_picker_returns_nothing_without_enough_makers() -> None:
    assert select_makers_interactive(_choices(_offer("a")), 2, CJ_AMOUNT) == []


def _picking_taker(tmp_path: Path) -> object:
    taker = _taker(tmp_path)
    taker.config.select_makers = True
    return taker


@pytest.mark.asyncio
async def test_coinjoin_uses_the_picked_makers_without_replacement(tmp_path: Path) -> None:
    taker = _picking_taker(tmp_path)

    with patch(
        "taker.maker_selector.select_makers_interactive", return_value=["maker2", "maker4"]
    ) as picker:
        result = await taker.do_coinjoin(  # type: ignore[attr-defined]
            amount=CJ_AMOUNT,
            destination="INTERNAL",
            mixdepth=0,
            counterparty_count=2,
            input_utxos=EXPLICIT_INPUT,
        )

    assert result is None
    choices, required, cj_amount = picker.call_args.args
    assert required == 2
    assert cj_amount == CJ_AMOUNT
    assert picker.call_args.kwargs["is_sweep"] is False
    # bigonly's minimum is above the amount, so it is not offered.
    assert "bigonly" not in {c.nick for c in choices}
    kwargs = taker._run_fill_with_replacements.await_args.kwargs  # type: ignore[attr-defined]
    assert set(kwargs["selected_offers"]) == {"maker2", "maker4"}
    assert kwargs["max_replacement_attempts"] == 0


@pytest.mark.asyncio
async def test_sweep_picks_makers_for_the_sweep_amount(tmp_path: Path) -> None:
    taker = _picking_taker(tmp_path)

    with patch(
        "taker.maker_selector.select_makers_interactive", return_value=["maker1", "maker2"]
    ) as picker:
        await taker.do_coinjoin(  # type: ignore[attr-defined]
            amount=0,
            destination="INTERNAL",
            mixdepth=0,
            counterparty_count=2,
            input_utxos=EXPLICIT_INPUT,
        )

    _, required, cj_amount = picker.call_args.args
    assert required == 2
    assert picker.call_args.kwargs["is_sweep"] is True
    # Upper bound: the inputs minus the transaction fee budget.
    assert 0 < cj_amount < 25_000_000
    kwargs = taker._run_fill_with_replacements.await_args.kwargs  # type: ignore[attr-defined]
    assert set(kwargs["selected_offers"]) == {"maker1", "maker2"}
    assert kwargs["max_replacement_attempts"] == 0


def test_sweep_pick_that_cannot_sweep_reopens_the_picker(tmp_path: Path) -> None:
    taker = _picking_taker(tmp_path)
    taker.orderbook_manager.update_offers(  # type: ignore[attr-defined]
        [_offer("a", bond_value=3), _offer("b", minsize=9_999_900, bond_value=2), _offer("c")]
    )

    with patch(
        "taker.maker_selector.select_makers_interactive", side_effect=[["a", "b"], ["a", "c"]]
    ) as picker:
        picked = taker._select_makers_interactively(  # type: ignore[attr-defined]
            cj_amount=SWEEP_MAX, n=2, required_features=None, is_sweep=True
        )

    assert picked == {"a", "c"}
    first, second = picker.call_args_list
    assert first.kwargs["selected"] == [] and first.kwargs["notice"] == ""
    assert second.kwargs["selected"] == ["a", "b"]
    assert second.kwargs["notice"].endswith("outside the size range of b")


@pytest.mark.asyncio
async def test_cancelled_picker_cancels_the_round(tmp_path: Path) -> None:
    taker = _picking_taker(tmp_path)

    with patch("taker.maker_selector.select_makers_interactive", return_value=[]):
        result = await taker.do_coinjoin(  # type: ignore[attr-defined]
            amount=CJ_AMOUNT,
            destination="INTERNAL",
            mixdepth=0,
            counterparty_count=2,
            input_utxos=EXPLICIT_INPUT,
        )

    assert result is None
    assert taker.state == TakerState.CANCELLED  # type: ignore[attr-defined]
    taker._run_fill_with_replacements.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_round_fails_when_too_few_makers_can_join(tmp_path: Path) -> None:
    taker = _picking_taker(tmp_path)

    with patch("taker.maker_selector.select_makers_interactive") as picker:
        result = await taker.do_coinjoin(  # type: ignore[attr-defined]
            amount=CJ_AMOUNT,
            destination="INTERNAL",
            mixdepth=0,
            counterparty_count=5,
            input_utxos=EXPLICIT_INPUT,
        )

    assert result is None
    assert taker.state == TakerState.FAILED  # type: ignore[attr-defined]
    # bigonly's minimum is above the amount, and maker3 has no bond but charges
    # a fee (bondless_require_zero_fee is on by default).
    assert taker.last_failure_reason == (  # type: ignore[attr-defined]
        "Not enough makers to choose from: need 5, 3 can join this CoinJoin"
    )
    picker.assert_not_called()


def test_cli_forwards_select_makers() -> None:
    result, build_config, run = _invoke_coinjoin(["--select-makers"])

    assert result.exit_code == 0, result.output
    assert build_config.call_args.kwargs["select_makers"] is True
    assert run.await_args is not None
    assert run.await_args.kwargs["chosen_makers"] is None


def test_cli_rejects_select_makers_with_maker() -> None:
    result, _, run = _invoke_coinjoin(["--select-makers", *_maker_args("J5a", "J5b")])

    assert result.exit_code == 1
    run.assert_not_awaited()
