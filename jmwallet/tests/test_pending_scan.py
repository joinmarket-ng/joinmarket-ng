"""An interrupted Bitcoin Core history scan is resumed on a later sync."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend, RescanInProgressError
from jmwallet.history_state import load_pending_scan
from jmwallet.wallet.service import WalletService

MNEMONIC = (
    "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about"
)
CORE_START = 1_000.0


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    now = [5_000.0]
    monkeypatch.setattr("jmwallet.wallet.sync.time.time", lambda: now[0])
    return now


def _open_wallet(
    data_dir: Path, *, core_start: float = CORE_START, scanning: bool = False
) -> tuple[WalletService, DescriptorWalletBackend]:
    backend = DescriptorWalletBackend(wallet_name="jm_test")
    backend._wallet_loaded = True
    backend.setup_wallet = AsyncMock(return_value=True)  # type: ignore[method-assign]
    backend.start_background_rescan = AsyncMock(return_value=False)  # type: ignore[method-assign]
    backend.get_rescan_status = AsyncMock(  # type: ignore[method-assign]
        return_value={"in_progress": scanning}
    )
    backend.get_node_start_time = AsyncMock(return_value=core_start)  # type: ignore[method-assign]
    backend.get_smart_scan_height = AsyncMock(return_value=700)  # type: ignore[method-assign]
    wallet = WalletService(MNEMONIC, backend, network="regtest", data_dir=data_dir)
    return wallet, backend


def _is_pending(wallet: WalletService) -> bool:
    assert wallet.data_dir is not None
    return (
        load_pending_scan(
            wallet.data_dir,
            wallet_fingerprint=wallet.wallet_fingerprint,
            network=wallet.network,
            backend=wallet.backend,
        )
        is not None
    )


@pytest.mark.asyncio
async def test_scan_interrupted_by_core_restart_is_resumed(
    tmp_path: Path, clock: list[float]
) -> None:
    wallet, _ = _open_wallet(tmp_path)
    await wallet.setup_descriptor_wallet(rescan=True, check_existing=False)

    clock[0] = 9_000.0
    reopened, backend = _open_wallet(tmp_path, core_start=8_000.0)
    await reopened._settle_pending_scan()

    backend.start_background_rescan.assert_awaited_once_with(0, track_existing=False)
    assert _is_pending(reopened)

    finished, backend = _open_wallet(tmp_path, core_start=8_000.0)
    await finished._settle_pending_scan()
    backend.start_background_rescan.assert_not_awaited()
    assert not _is_pending(finished)


@pytest.mark.asyncio
async def test_running_scan_is_left_alone(tmp_path: Path, clock: list[float]) -> None:
    wallet, _ = _open_wallet(tmp_path)
    await wallet.setup_descriptor_wallet(rescan=True, check_existing=False)

    reopened, backend = _open_wallet(tmp_path, core_start=8_000.0, scanning=True)
    await reopened._settle_pending_scan()

    backend.start_background_rescan.assert_not_awaited()
    assert _is_pending(reopened)


@pytest.mark.asyncio
async def test_scan_that_never_started_is_started_later(tmp_path: Path, clock: list[float]) -> None:
    wallet, backend = _open_wallet(tmp_path)
    backend.setup_wallet.side_effect = RuntimeError("failed to start the full-history rescan")
    with pytest.raises(RuntimeError):
        await wallet.setup_descriptor_wallet(rescan=True, check_existing=False)

    reopened, backend = _open_wallet(tmp_path)
    await reopened._settle_pending_scan()

    backend.start_background_rescan.assert_awaited_once_with(0, track_existing=False)


@pytest.mark.asyncio
async def test_wallet_without_a_record_is_never_scanned(tmp_path: Path, clock: list[float]) -> None:
    wallet, backend = _open_wallet(tmp_path, core_start=8_000.0)
    await wallet._settle_pending_scan()
    backend.start_background_rescan.assert_not_awaited()

    await wallet.setup_descriptor_wallet(rescan=False, check_existing=False)
    await wallet._settle_pending_scan()
    backend.start_background_rescan.assert_not_awaited()


@pytest.mark.asyncio
async def test_resume_respects_disabled_full_rescan(tmp_path: Path, clock: list[float]) -> None:
    wallet, _ = _open_wallet(tmp_path)
    await wallet.setup_descriptor_wallet(
        rescan=True, check_existing=False, background_full_rescan=False
    )

    reopened, backend = _open_wallet(tmp_path, core_start=8_000.0)
    backend.get_smart_scan_height.return_value = 900  # type: ignore[attr-defined]
    await reopened._settle_pending_scan()

    # The height requested originally, not one recomputed from a later tip.
    backend.start_background_rescan.assert_awaited_once_with(700, track_existing=False)


@pytest.mark.asyncio
async def test_failed_resume_does_not_block_opening_or_repeat(
    tmp_path: Path, clock: list[float]
) -> None:
    wallet, _ = _open_wallet(tmp_path)
    await wallet.setup_descriptor_wallet(rescan=True, check_existing=False)

    reopened, backend = _open_wallet(tmp_path, core_start=8_000.0)
    backend.start_background_rescan.side_effect = ValueError("pruned")
    await reopened._settle_pending_scan()
    await reopened._settle_pending_scan()

    backend.start_background_rescan.assert_awaited_once()
    assert _is_pending(reopened)


@pytest.mark.asyncio
async def test_resumes_are_limited(tmp_path: Path, clock: list[float]) -> None:
    wallet, _ = _open_wallet(tmp_path)
    await wallet.setup_descriptor_wallet(rescan=True, check_existing=False)

    scans = 0
    for _ in range(6):
        clock[0] += 1_000.0
        reopened, backend = _open_wallet(tmp_path, core_start=clock[0] - 1.0)
        await reopened._settle_pending_scan()
        scans += backend.start_background_rescan.await_count

    assert scans == 3


def _record_file(data_dir: Path) -> Path:
    (path,) = (data_dir / "state").glob("pending_scan_*.json")
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"version": None},
        {"started_at": None},
        {"resumes": None},
        {"start_height": None},
        {"version": 2},
        {"resumes": -1},
        {"network": "mainnet"},
        {"backend_id": "other"},
    ],
)
async def test_incomplete_or_foreign_record_never_scans(
    tmp_path: Path, clock: list[float], change: dict[str, Any]
) -> None:
    """None removes the field."""
    wallet, _ = _open_wallet(tmp_path)
    await wallet.setup_descriptor_wallet(rescan=True, check_existing=False)
    path = _record_file(tmp_path)
    record = json.loads(path.read_text()) | change
    path.write_text(
        json.dumps({k: v for k, v in record.items() if not (k in change and v is None)})
    )

    reopened, backend = _open_wallet(tmp_path, core_start=8_000.0)
    await reopened._settle_pending_scan()

    backend.start_background_rescan.assert_not_awaited()


@pytest.mark.asyncio
async def test_another_running_scan_does_not_count(tmp_path: Path, clock: list[float]) -> None:
    wallet, _ = _open_wallet(tmp_path)
    await wallet.setup_descriptor_wallet(rescan=True, check_existing=False)

    for _ in range(5):
        busy, backend = _open_wallet(tmp_path, core_start=8_000.0)
        backend.start_background_rescan.side_effect = RescanInProgressError("rescanning")
        await busy._settle_pending_scan()
        assert _is_pending(busy)

    clock[0] = 9_000.0
    later, backend = _open_wallet(tmp_path, core_start=8_000.0)
    await later._settle_pending_scan()
    backend.start_background_rescan.assert_awaited_once_with(0, track_existing=False)


@pytest.mark.asyncio
async def test_finished_scan_does_not_remove_a_newer_record(
    tmp_path: Path, clock: list[float]
) -> None:
    wallet, _ = _open_wallet(tmp_path)
    await wallet.setup_descriptor_wallet(rescan=True, check_existing=False)
    first, backend = _open_wallet(tmp_path)

    async def meanwhile() -> float:
        wallet._record_pending_scan(0)
        return CORE_START

    backend.get_node_start_time.side_effect = meanwhile  # type: ignore[attr-defined]
    await first._settle_pending_scan()

    assert _is_pending(first)


@pytest.mark.asyncio
async def test_unwritable_state_does_not_block_setup(
    tmp_path: Path, clock: list[float], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("read-only")

    monkeypatch.setattr("jmwallet.history_state.atomic_write_private", refuse)
    wallet, backend = _open_wallet(tmp_path)

    assert await wallet.setup_descriptor_wallet(rescan=True, check_existing=False)
    backend.setup_wallet.assert_awaited_once()  # type: ignore[attr-defined]
    assert not _is_pending(wallet)


@pytest.mark.asyncio
async def test_failed_height_lookup_does_not_block_setup(
    tmp_path: Path, clock: list[float]
) -> None:
    wallet, backend = _open_wallet(tmp_path)
    backend.get_smart_scan_height.side_effect = RuntimeError("busy")  # type: ignore[attr-defined]

    assert await wallet.setup_descriptor_wallet(
        rescan=True, check_existing=False, background_full_rescan=False
    )
    backend.setup_wallet.assert_awaited_once()  # type: ignore[attr-defined]
    assert not _is_pending(wallet)


@pytest.mark.asyncio
async def test_interrupted_requested_rescan_is_awaited_until_it_finished(
    tmp_path: Path, clock: list[float]
) -> None:
    """Core going idle after a restart must not look like a finished rescan."""
    wallet, backend = _open_wallet(tmp_path)
    assert not await wallet.start_history_rescan(300)

    waits = 0

    async def core_goes_idle(**_kwargs: Any) -> bool:
        nonlocal waits
        waits += 1
        if waits == 1:
            clock[0] = 9_000.0
            backend.get_node_start_time.return_value = 8_000.0  # type: ignore[attr-defined]
        return True

    backend.wait_for_rescan_complete = core_goes_idle  # type: ignore[method-assign]
    await wallet.wait_for_history_scan()

    assert waits == 2
    heights = [c.args[0] for c in backend.start_background_rescan.await_args_list]  # type: ignore[attr-defined]
    assert heights == [300, 300]
    assert not _is_pending(wallet)


@pytest.mark.asyncio
async def test_interrupted_requested_rescan_is_resumed_after_reopening(
    tmp_path: Path, clock: list[float]
) -> None:
    wallet, _ = _open_wallet(tmp_path)
    await wallet.start_history_rescan(300)

    reopened, backend = _open_wallet(tmp_path, core_start=8_000.0)
    await reopened._settle_pending_scan()

    backend.start_background_rescan.assert_awaited_once_with(300, track_existing=False)


@pytest.mark.asyncio
async def test_rescan_that_cannot_be_resumed_is_reported(
    tmp_path: Path, clock: list[float]
) -> None:
    wallet, backend = _open_wallet(tmp_path)
    await wallet.start_history_rescan(300)
    backend.wait_for_rescan_complete = AsyncMock(return_value=True)  # type: ignore[method-assign]
    backend.get_node_start_time.return_value = 8_000.0  # type: ignore[attr-defined]
    backend.start_background_rescan.side_effect = ValueError("pruned")  # type: ignore[attr-defined]

    with pytest.raises(RuntimeError, match="stopped before the rescan finished"):
        await wallet.wait_for_history_scan()


@pytest.mark.asyncio
async def test_requested_rescan_keeps_an_unfinished_earlier_start(
    tmp_path: Path, clock: list[float]
) -> None:
    wallet, _ = _open_wallet(tmp_path)
    await wallet.setup_descriptor_wallet(rescan=True, check_existing=False)

    reopened, backend = _open_wallet(tmp_path, core_start=8_000.0)
    await reopened.start_history_rescan(300)

    backend.start_background_rescan.assert_awaited_once_with(0, track_existing=False)


@pytest.mark.asyncio
async def test_rescan_waits_for_another_scan_that_core_started(
    tmp_path: Path, clock: list[float]
) -> None:
    """A scan started elsewhere delays the requested one, it does not fail it."""
    wallet, backend = _open_wallet(tmp_path)
    await wallet.start_history_rescan(300)
    backend.wait_for_rescan_complete = AsyncMock(return_value=True)  # type: ignore[method-assign]
    backend.get_rescan_status = AsyncMock(  # type: ignore[method-assign]
        side_effect=[{"in_progress": True}, {"in_progress": False}]
    )

    await wallet.wait_for_history_scan()

    assert backend.wait_for_rescan_complete.await_count == 2
    assert not _is_pending(wallet)


@pytest.mark.asyncio
async def test_refused_rescan_does_not_block_later_ones(tmp_path: Path, clock: list[float]) -> None:
    """A pruned node refuses old heights, which must not affect newer ones."""
    wallet, backend = _open_wallet(tmp_path)

    async def pruned_below_200(start_height: int, *, track_existing: bool) -> bool:
        if start_height < 200:
            raise ValueError("Can't rescan beyond pruned data")
        return False

    backend.start_background_rescan = AsyncMock(  # type: ignore[method-assign]
        side_effect=pruned_below_200
    )
    with pytest.raises(ValueError, match="pruned"):
        await wallet.start_history_rescan(0)
    assert not _is_pending(wallet)

    backend.setup_wallet.side_effect = RuntimeError("pruned")  # type: ignore[attr-defined]
    with pytest.raises(RuntimeError):
        await wallet.setup_descriptor_wallet(rescan=True, check_existing=False)
    assert _is_pending(wallet)

    assert not await wallet.start_history_rescan(300)
    backend.wait_for_rescan_complete = AsyncMock(return_value=True)  # type: ignore[method-assign]
    await wallet.wait_for_history_scan()
    assert not _is_pending(wallet)
