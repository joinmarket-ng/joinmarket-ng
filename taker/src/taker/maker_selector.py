"""
Interactive maker picker TUI.

Lists the makers that can join a CoinJoin, one row per maker with its
cheapest eligible offer, sorted by fidelity bond value (highest first) and
then by fee for the CoinJoin amount (lowest first). The user selects exactly
the counterparty count; the picked nicks are then used like ``--maker``.
Makers on the ignored makers list stay selectable but are flagged with ``!``.

Two makers that claim the same fidelity bond cannot both be selected: the
automatic selection would drop one of them as a sybil, so the round would
fail later.
"""

from __future__ import annotations

import curses
import sys
from collections.abc import Callable, Collection

from jmcore.models import OfferType
from jmwallet.utxo_tui import adjust_scroll, draw_resize_prompt

from taker.orderbook import MakerChoice

FeeTotal = Callable[[list[MakerChoice]], int]

_CONTROLS_HINT = (
    "Space/Tab: toggle | j/k: navigate | d: deselect all | Enter: confirm | q/Esc: cancel"
)

# Rows above the list: title, amount line, ignored-maker legend (or blank), column titles.
_HEADER_ROWS = 4
_IGNORED_LEGEND = "! = on the ignored makers list (it failed an earlier CoinJoin)"
# Rows below the list: blank, selection count / notice, controls hint.
_FOOTER_ROWS = 3
_MIN_WIDTH = 60

_COLUMN_TITLES = ("Nick", "Bond value", "Fee (sats)", "Offer", "Size range (sats)")


def format_fee_policy(choice: MakerChoice) -> str:
    """Return the advertised fee policy, e.g. ``rel 0.0002`` or ``abs 500``."""
    offer = choice.offer
    if offer.ordertype in (OfferType.SW0_ABSOLUTE, OfferType.SWA_ABSOLUTE):
        return f"abs {int(offer.cjfee):,}"
    return f"rel {offer.cjfee}"


def maker_row_cells(choice: MakerChoice) -> tuple[str, ...]:
    """Return the text of each column for one maker row."""
    bond = choice.offer.fidelity_bond_value
    return (
        choice.nick,
        f"{bond:,}" if bond > 0 else "-",
        f"{choice.fee:,}",
        format_fee_policy(choice),
        f"{choice.offer.minsize:,} - {choice.offer.maxsize:,}",
    )


def column_widths(choices: list[MakerChoice]) -> list[int]:
    """Return the width of each column, wide enough for its title and cells."""
    widths = [len(title) for title in _COLUMN_TITLES]
    for choice in choices:
        for i, cell in enumerate(maker_row_cells(choice)):
            widths[i] = max(widths[i], len(cell))
    return widths


def format_row(cells: tuple[str, ...], widths: list[int]) -> str:
    """Join cells into one line; numbers are right-aligned."""
    parts = []
    for i, (cell, width) in enumerate(zip(cells, widths, strict=True)):
        parts.append(cell.rjust(width) if i in (1, 2) else cell.ljust(width))
    return "  ".join(parts)


def toggle_blocked_reason(
    choices: list[MakerChoice], selected: set[int], index: int, required: int
) -> str | None:
    """Return why the maker at ``index`` cannot be selected now, or ``None``."""
    if index in selected:
        return None
    if len(selected) >= required:
        return f"Already {required} makers selected - deselect one first"
    bond_key = choices[index].bond_key
    if bond_key is not None:
        for other in selected:
            if choices[other].bond_key == bond_key:
                return (
                    f"{choices[index].nick} shares a fidelity bond with "
                    f"{choices[other].nick}, which is already selected"
                )
    return None


def _draw(
    stdscr: curses.window,
    choices: list[MakerChoice],
    selected: set[int],
    cursor_pos: int,
    scroll_offset: int,
    required: int,
    amount_line: str,
    notice: str,
    fee_total: FeeTotal | None,
) -> int:
    """Draw one frame and return the scroll offset that keeps the cursor visible."""
    height, width = stdscr.getmaxyx()
    usable = width - 1
    list_height = height - _HEADER_ROWS - _FOOTER_ROWS
    scroll_offset = adjust_scroll(cursor_pos, scroll_offset, list_height, len(choices))
    widths = column_widths(choices)

    stdscr.addnstr(
        0, 0, f"Select exactly {required} makers", usable, curses.color_pair(3) | curses.A_BOLD
    )
    stdscr.addnstr(1, 0, amount_line, usable)
    if any(choice.ignored for choice in choices):
        stdscr.addnstr(2, 0, _IGNORED_LEGEND, usable)
    stdscr.addnstr(3, 0, "     " + format_row(_COLUMN_TITLES, widths), usable, curses.A_BOLD)

    for row in range(list_height):
        index = scroll_offset + row
        if index >= len(choices):
            break
        mark = "[x]" if index in selected else "[ ]"
        flag = "!" if choices[index].ignored else " "
        line = f"{mark}{flag} {format_row(maker_row_cells(choices[index]), widths)}"
        attr = curses.A_NORMAL
        if index == cursor_pos:
            attr = curses.color_pair(2) | curses.A_REVERSE
        elif index in selected:
            attr = curses.color_pair(1)
        stdscr.addnstr(_HEADER_ROWS + row, 0, line, usable, attr)

    status = notice
    if not status:
        picked = [choices[i] for i in sorted(selected)]
        fees = f", maker fees: {fee_total(picked):,} sats" if fee_total else ""
        status = f"Selected {len(selected)} / {required}{fees}"
    status_attr = curses.color_pair(4) if notice else curses.A_NORMAL
    stdscr.addnstr(height - 2, 0, status, usable, status_attr)
    stdscr.addnstr(height - 1, 0, _CONTROLS_HINT, usable)
    return scroll_offset


def _run_maker_selector(
    stdscr: curses.window,
    choices: list[MakerChoice],
    required: int,
    amount_line: str,
    preselected: Collection[str] = (),
    notice: str = "",
    fee_total: FeeTotal | None = None,
) -> list[str]:
    """Run the curses maker picker and return the selected nicks (empty if cancelled)."""
    curses.curs_set(0)
    curses.use_default_colors()
    curses.init_pair(1, curses.COLOR_GREEN, -1)  # Selected makers
    curses.init_pair(2, curses.COLOR_YELLOW, -1)  # Cursor row
    curses.init_pair(3, curses.COLOR_CYAN, -1)  # Title
    curses.init_pair(4, curses.COLOR_RED, -1)  # Notices

    selected = {i for i, choice in enumerate(choices) if choice.nick in preselected}
    cursor_pos = 0
    scroll_offset = 0
    last = len(choices) - 1

    while True:
        stdscr.clear()
        height, width = stdscr.getmaxyx()
        list_height = height - _HEADER_ROWS - _FOOTER_ROWS
        if width < _MIN_WIDTH or list_height < 1:
            draw_resize_prompt(stdscr, width, "width" if width < _MIN_WIDTH else "height")
            stdscr.refresh()
            if stdscr.getch() in (ord("q"), 27):
                return []
            continue
        try:
            scroll_offset = _draw(
                stdscr,
                choices,
                selected,
                cursor_pos,
                scroll_offset,
                required,
                amount_line,
                notice,
                fee_total,
            )
        except curses.error:
            draw_resize_prompt(stdscr, width)
            if stdscr.getch() in (ord("q"), 27):
                return []
            continue
        stdscr.refresh()

        key = stdscr.getch()
        notice = ""

        if key in (ord("q"), 27):  # q or Escape
            return []

        if key in (ord("\n"), curses.KEY_ENTER):
            if len(selected) == required:
                return [choices[i].nick for i in sorted(selected)]
            notice = f"Select exactly {required} makers ({len(selected)} selected)"

        elif key in (ord(" "), ord("\t")):
            if cursor_pos in selected:
                selected.discard(cursor_pos)
            else:
                reason = toggle_blocked_reason(choices, selected, cursor_pos, required)
                if reason is None:
                    selected.add(cursor_pos)
                else:
                    notice = reason
            cursor_pos = min(last, cursor_pos + 1)

        elif key in (curses.KEY_UP, ord("k")):
            cursor_pos = max(0, cursor_pos - 1)

        elif key in (curses.KEY_DOWN, ord("j")):
            cursor_pos = min(last, cursor_pos + 1)

        elif key == curses.KEY_PPAGE:
            cursor_pos = max(0, cursor_pos - list_height)

        elif key == curses.KEY_NPAGE:
            cursor_pos = min(last, cursor_pos + list_height)

        elif key == ord("g"):
            cursor_pos = 0

        elif key == ord("G"):
            cursor_pos = last

        elif key == ord("d"):
            selected = set()


def select_makers_interactive(
    choices: list[MakerChoice],
    required: int,
    cj_amount: int,
    *,
    is_sweep: bool = False,
    selected: Collection[str] = (),
    notice: str = "",
    fee_total: FeeTotal | None = None,
) -> list[str]:
    """Let the user pick exactly ``required`` makers from ``choices``.

    Keys:
    - Up/Down or j/k: Navigate
    - PgUp/PgDn, g/G: Page up/down, go to top/bottom
    - Space/Tab: Toggle selection
    - d: Deselect all
    - Enter: Confirm (only with exactly ``required`` makers selected)
    - q/Escape: Cancel

    Args:
        choices: Makers to show, in display order (see
            ``OrderbookManager.selectable_makers``)
        required: Number of makers that must be selected
        cj_amount: CoinJoin amount the fees are shown for
        is_sweep: The amount is an upper bound: a sweep's exact amount
            depends on the fees of the makers picked
        selected: Nicks to start with selected, e.g. a pick being corrected
        notice: Message shown until the first key press, e.g. why the
            previous pick cannot be used
        fee_total: Total maker fee for the selected makers, shown with
            the selection count (it knows rounding and equalization)

    Returns:
        The selected nicks, or an empty list if cancelled

    Raises:
        RuntimeError: If not running in a terminal
    """
    if not choices or required < 1 or len(choices) < required:
        return []
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError("Interactive maker selection requires a terminal")

    amount_line = (
        f"Sweep of up to {cj_amount:,} sats (fees shown for that amount)"
        if is_sweep
        else f"CoinJoin amount: {cj_amount:,} sats"
    )
    return curses.wrapper(
        _run_maker_selector, choices, required, amount_line, selected, notice, fee_total
    )
