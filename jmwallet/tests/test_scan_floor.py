"""Tests for the explicit Neutrino history rescan and its persisted scan floor."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from jmwallet.backends.neutrino import NeutrinoBackend
from jmwallet.backends.offline import OfflineBackend
from jmwallet.history_state import (
    load_wallet_scan_floor,
    lower_wallet_scan_floor,
    record_reconstruction_address_coverage,
)
from jmwallet.wallet.deletion import local_wallet_artifact_paths
from jmwallet.wallet.service import WalletService

MNEMONIC = "abandon " * 11 + "about"
FINGERPRINT = "deadbeef"
ADDR_A = "bc1qscanfloora00000000000000000000000000000"
ADDR_B = "bc1qscanfloorb00000000000000000000000000000"


# -- history_state ---------------------------------------------------------


def _floor_path(data_dir: Path) -> Path:
    return data_dir / "state" / f"scan_floor_{FINGERPRINT}.json"


def test_scan_floor_absent_is_none(tmp_path: Path) -> None:
    assert (
        load_wallet_scan_floor(tmp_path, wallet_fingerprint=FINGERPRINT, network="mainnet") is None
    )


def test_scan_floor_only_widens(tmp_path: Path) -> None:
    kwargs: dict[str, Any] = {"wallet_fingerprint": FINGERPRINT, "network": "mainnet"}
    assert lower_wallet_scan_floor(tmp_path, height=700000, **kwargs) == 700000
    assert lower_wallet_scan_floor(tmp_path, height=800000, **kwargs) == 700000
    assert lower_wallet_scan_floor(tmp_path, height=600000, **kwargs) == 600000
    assert load_wallet_scan_floor(tmp_path, **kwargs) == 600000


def test_scan_floor_invalid_file_ignored_not_deleted_then_overwritten(tmp_path: Path) -> None:
    kwargs: dict[str, Any] = {"wallet_fingerprint": FINGERPRINT, "network": "mainnet"}
    path = _floor_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text("not json")

    assert load_wallet_scan_floor(tmp_path, **kwargs) is None
    assert path.exists()

    assert lower_wallet_scan_floor(tmp_path, height=650000, **kwargs) == 650000
    assert load_wallet_scan_floor(tmp_path, **kwargs) == 650000


def test_scan_floor_network_mismatch_ignored_and_overwritten(tmp_path: Path) -> None:
    lower_wallet_scan_floor(tmp_path, wallet_fingerprint=FINGERPRINT, network="signet", height=100)
    kwargs: dict[str, Any] = {"wallet_fingerprint": FINGERPRINT, "network": "mainnet"}

    assert load_wallet_scan_floor(tmp_path, **kwargs) is None
    assert _floor_path(tmp_path).exists()
    assert lower_wallet_scan_floor(tmp_path, height=700000, **kwargs) == 700000
    assert load_wallet_scan_floor(tmp_path, **kwargs) == 700000


def test_scan_floor_unknown_version_ignored(tmp_path: Path) -> None:
    path = _floor_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(
        '{"version": 2, "wallet_fingerprint": "deadbeef", "network": "mainnet", "height": 5}'
    )
    assert (
        load_wallet_scan_floor(tmp_path, wallet_fingerprint=FINGERPRINT, network="mainnet") is None
    )


def test_scan_floor_is_removed_with_wallet_artifacts(tmp_path: Path) -> None:
    paths = local_wallet_artifact_paths(tmp_path, tmp_path / "w.mnemonic", FINGERPRINT)
    assert _floor_path(tmp_path) in paths


# -- _resolve_scan_start_height with a floor ---------------------------------


def _neutrino(network: str = "mainnet", **kwargs: Any) -> NeutrinoBackend:
    return NeutrinoBackend(neutrino_url="http://localhost:8334", network=network, **kwargs)


@pytest.mark.asyncio
async def test_resolve_without_floor_is_unchanged() -> None:
    backend = _neutrino(scan_lookback_blocks=52560)
    assert await backend._resolve_scan_start_height(900000) == 847440
    assert await backend._resolve_scan_start_height(500000) == 481824
    await backend.close()


@pytest.mark.asyncio
async def test_resolve_lookback_uses_lower_of_default_and_floor() -> None:
    backend = _neutrino(scan_lookback_blocks=52560)
    backend.set_wallet_scan_floor(769000)
    assert await backend._resolve_scan_start_height(900000) == 769000
    backend.set_wallet_scan_floor(870000)  # above the default: never narrows
    assert await backend._resolve_scan_start_height(900000) == 847440
    backend.set_wallet_scan_floor(None)
    assert await backend._resolve_scan_start_height(900000) == 847440
    await backend.close()


@pytest.mark.asyncio
async def test_resolve_bond_recovery_never_narrower_with_floor() -> None:
    backend = _neutrino(scan_lookback_blocks=52560)
    baseline = await backend._resolve_scan_start_height(900000, bond_recovery=True)
    for floor in (None, 481824, 600000, 700000, 870000, 899999):
        backend.set_wallet_scan_floor(floor)
        assert await backend._resolve_scan_start_height(900000, bond_recovery=True) <= baseline
    await backend.close()


@pytest.mark.asyncio
async def test_resolve_explicit_uses_min_with_floor() -> None:
    backend = _neutrino(scan_start_height=750000)
    backend.set_wallet_scan_floor(700000)
    assert await backend._resolve_scan_start_height(900000) == 700000
    backend.set_wallet_scan_floor(800000)
    assert await backend._resolve_scan_start_height(900000) == 750000
    await backend.close()


@pytest.mark.asyncio
async def test_resolve_creation_height_ignores_floor() -> None:
    backend = _neutrino()
    backend.set_wallet_creation_height(800000)
    backend.set_wallet_scan_floor(600000)
    assert await backend._resolve_scan_start_height(900000) == 800000
    await backend.close()


def test_set_scan_floor_clamps_up_to_min_valid_and_rejects_bad_values() -> None:
    backend = _neutrino()
    backend.set_wallet_scan_floor(100)
    assert backend._wallet_scan_floor == 481824
    backend.set_wallet_scan_floor(-1)
    backend.set_wallet_scan_floor(True)  # type: ignore[arg-type]
    assert backend._wallet_scan_floor == 481824
    backend.set_wallet_scan_floor(None)
    assert backend._wallet_scan_floor is None


# -- rescan_watched_history --------------------------------------------------


def _httpx_409() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://localhost:8334/v1/rescan")
    return httpx.HTTPStatusError(
        "busy", request=request, response=httpx.Response(409, request=request)
    )


def _rescan_backend(
    *,
    network: str = "mainnet",
    tip: int = 930000,
    coverage: tuple[int, int] = (0, 0),
    force: bool = False,
    **kwargs: Any,
) -> NeutrinoBackend:
    backend = _neutrino(network, scan_lookback_blocks=52560, **kwargs)
    caps = backend._server_capabilities
    caps.detected = True
    caps.has_rescan_status = True
    caps.has_persistent_rescan_state = True
    caps.has_force_rescan = force
    backend._EXPLICIT_RESCAN_POLL_SECONDS = 0.0
    backend.get_block_height = AsyncMock(return_value=tip)  # type: ignore[method-assign]
    backend._get_rescan_coverage = AsyncMock(return_value=coverage)  # type: ignore[method-assign]
    backend._watched_addresses = {ADDR_A, ADDR_B}
    return backend


def _posts(backend: NeutrinoBackend) -> list[dict[str, Any]]:
    return [
        c.kwargs["data"]
        for c in backend._api_call.call_args_list  # type: ignore[attr-defined]
        if c.args[:2] == ("POST", "v1/rescan")
    ]


@pytest.mark.asyncio
async def test_rescan_requires_watched_addresses() -> None:
    backend = _rescan_backend()
    backend._watched_addresses = set()
    with pytest.raises(RuntimeError, match="No watched addresses"):
        await backend.rescan_watched_history(769000)
    await backend.close()


@pytest.mark.asyncio
async def test_rescan_no_coverage_posts_unforced_from_effective_height() -> None:
    """Height 769000 with tip 930000 is not rejected (no depth guard)."""
    backend = _rescan_backend(coverage=(0, 0), force=True)
    backend._api_call = AsyncMock(return_value={})  # type: ignore[method-assign]
    # Post-scan coverage confirms the requested range.
    backend._get_rescan_coverage = AsyncMock(side_effect=[(0, 0), (769000, 930000)])  # type: ignore[method-assign]

    assert await backend.rescan_watched_history(769000) == (769000, True)

    [post] = _posts(backend)
    assert post["start_height"] == 769000
    assert "force" not in post
    assert set(post["addresses"]) == {ADDR_A, ADDR_B}
    assert backend._just_rescanned is True
    assert backend._initial_rescan_done is False
    assert backend._last_rescan_height == 930000
    await backend.close()


@pytest.mark.asyncio
async def test_rescan_unconfirmed_coverage_raises() -> None:
    backend = _rescan_backend(coverage=(0, 0))
    backend._api_call = AsyncMock(return_value={})  # type: ignore[method-assign]
    backend._get_rescan_coverage = AsyncMock(side_effect=[(0, 0), (800000, 930000)])  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="not confirmed"):
        await backend.rescan_watched_history(769000)
    assert backend._just_rescanned is False
    await backend.close()


@pytest.mark.asyncio
async def test_rescan_floor_is_set_in_memory_before_post() -> None:
    backend = _rescan_backend(coverage=(0, 0))
    seen_floor: list[int | None] = []

    async def api_call(method: str, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        if method == "POST":
            seen_floor.append(backend._wallet_scan_floor)
        return {}

    backend._api_call = AsyncMock(side_effect=api_call)  # type: ignore[method-assign]
    backend._get_rescan_coverage = AsyncMock(side_effect=[(0, 0), (769000, 930000)])  # type: ignore[method-assign]

    await backend.rescan_watched_history(769000)
    assert seen_floor == [769000]
    await backend.close()


@pytest.mark.asyncio
async def test_rescan_clamps_to_segwit_activation_on_mainnet() -> None:
    backend = _rescan_backend(coverage=(0, 0))
    backend._api_call = AsyncMock(return_value={})  # type: ignore[method-assign]
    backend._get_rescan_coverage = AsyncMock(side_effect=[(0, 0), (481824, 930000)])  # type: ignore[method-assign]

    effective, widened = await backend.rescan_watched_history(0)

    assert (effective, widened) == (481824, True)
    assert _posts(backend)[0]["start_height"] == 481824
    await backend.close()


@pytest.mark.asyncio
async def test_rescan_clamps_to_creation_height_and_is_not_widened() -> None:
    backend = _rescan_backend(coverage=(0, 0))
    backend.set_wallet_creation_height(800000)
    backend._api_call = AsyncMock(return_value={})  # type: ignore[method-assign]
    backend._get_rescan_coverage = AsyncMock(side_effect=[(0, 0), (800000, 930000)])  # type: ignore[method-assign]

    effective, widened = await backend.rescan_watched_history(769000)

    assert (effective, widened) == (800000, False)
    assert backend._wallet_scan_floor is None
    await backend.close()


@pytest.mark.asyncio
async def test_rescan_above_default_start_is_not_widened() -> None:
    backend = _rescan_backend(coverage=(0, 0))
    backend._api_call = AsyncMock(return_value={})  # type: ignore[method-assign]
    backend._get_rescan_coverage = AsyncMock(side_effect=[(0, 0), (900000, 930000)])  # type: ignore[method-assign]

    assert await backend.rescan_watched_history(900000) == (900000, False)
    assert backend._wallet_scan_floor is None
    await backend.close()


@pytest.mark.asyncio
async def test_rescan_rejects_height_in_the_future() -> None:
    backend = _rescan_backend(tip=930000)
    with pytest.raises(ValueError, match="future"):
        await backend.rescan_watched_history(930001)
    await backend.close()


def _force_api(
    statuses: list[Any],
) -> AsyncMock:
    """POST succeeds; each status GET pops the next item (exception or dict)."""
    remaining = list(statuses)

    async def api_call(method: str, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        if method == "GET" and endpoint == "v1/rescan/status":
            item = remaining.pop(0)
            if isinstance(item, Exception):
                raise item
            return item  # type: ignore[no-any-return]
        return {}

    return AsyncMock(side_effect=api_call)


@pytest.mark.asyncio
async def test_unforced_rescan_tolerates_poll_errors_when_coverage_confirms() -> None:
    """Persisted coverage proves completion, so a transient poll failure is not fatal."""
    backend = _rescan_backend(coverage=(0, 0))
    backend._api_call = _force_api(  # type: ignore[method-assign]
        [
            {"in_progress": True},
            httpx.ConnectError("blip"),
            {"in_progress": False},
        ]
    )
    backend._get_rescan_coverage = AsyncMock(side_effect=[(0, 0), (769000, 930000)])  # type: ignore[method-assign]

    assert await backend.rescan_watched_history(769000) == (769000, True)
    assert backend._just_rescanned is True
    await backend.close()


@pytest.mark.asyncio
async def test_rescan_inside_coverage_forces_and_confirms_via_last_finished() -> None:
    backend = _rescan_backend(coverage=(700000, 930000), force=True)
    backend._api_call = _force_api(  # type: ignore[method-assign]
        [
            {"last_started": 10, "in_progress": True},
            {"in_progress": True, "last_started": 10, "last_finished": 5},
            {"in_progress": False, "last_started": 10, "last_finished": 11, "last_error": ""},
        ]
    )

    assert await backend.rescan_watched_history(769000) == (769000, True)

    [post] = _posts(backend)
    assert post["start_height"] == 769000
    assert post["force"] is True
    assert set(post["addresses"]) == {ADDR_A, ADDR_B}
    assert backend._just_rescanned is True
    await backend.close()


@pytest.mark.asyncio
async def test_forced_rescan_fails_closed_when_a_poll_raises() -> None:
    backend = _rescan_backend(coverage=(700000, 930000), force=True)
    backend._api_call = _force_api(  # type: ignore[method-assign]
        [
            {"last_started": 10, "in_progress": True},
            httpx.ConnectError("down"),
            {"in_progress": False, "last_started": 10, "last_finished": 11, "last_error": ""},
        ]
    )

    with pytest.raises(RuntimeError, match="could not be confirmed"):
        await backend.rescan_watched_history(769000)
    assert backend._just_rescanned is False
    await backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("idle_status", "message"),
    [
        ({"in_progress": False, "last_started": 12, "last_finished": 9}, "did not finish"),
        (
            {"in_progress": False, "last_started": 10, "last_finished": 11, "last_error": "boom"},
            "boom",
        ),
    ],
)
async def test_forced_rescan_rejects_unfinished_or_errored_run(
    idle_status: dict[str, Any], message: str
) -> None:
    backend = _rescan_backend(coverage=(700000, 930000), force=True)
    backend._api_call = _force_api(  # type: ignore[method-assign]
        [{"last_started": 10, "in_progress": True}, idle_status]
    )

    with pytest.raises(RuntimeError, match=message):
        await backend.rescan_watched_history(769000)
    await backend.close()


@pytest.mark.asyncio
async def test_forced_rescan_requires_reported_start() -> None:
    backend = _rescan_backend(coverage=(700000, 930000), force=True)
    backend._api_call = _force_api([{"in_progress": True}])  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="cannot confirm"):
        await backend.rescan_watched_history(769000)
    await backend.close()


@pytest.mark.asyncio
async def test_rescan_inside_coverage_without_force_starts_below_persisted_start() -> None:
    backend = _rescan_backend(coverage=(700000, 930000), force=False)
    backend._api_call = AsyncMock(return_value={})  # type: ignore[method-assign]
    backend._get_rescan_coverage = AsyncMock(  # type: ignore[method-assign]
        side_effect=[(700000, 930000), (699999, 930000)]
    )

    await backend.rescan_watched_history(769000)

    [post] = _posts(backend)
    assert post["start_height"] == 699999
    assert "force" not in post
    await backend.close()


@pytest.mark.asyncio
async def test_rescan_retries_busy_slot() -> None:
    backend = _rescan_backend(coverage=(0, 0))
    attempts = 0

    async def api_call(method: str, endpoint: str, **kwargs: Any) -> dict[str, Any]:
        nonlocal attempts
        if method == "POST":
            attempts += 1
            if attempts == 1:
                raise _httpx_409()
        return {}

    backend._api_call = AsyncMock(side_effect=api_call)  # type: ignore[method-assign]
    backend._wait_for_rescan = AsyncMock(return_value=True)  # type: ignore[method-assign]
    backend._get_rescan_coverage = AsyncMock(side_effect=[(0, 0), (769000, 930000)])  # type: ignore[method-assign]

    await backend.rescan_watched_history(769000)
    assert attempts == 2
    await backend.close()


# -- WalletService wiring ----------------------------------------------------


class _LightBackend(OfflineBackend):
    supports_watch_address = True

    def __init__(self) -> None:
        super().__init__()
        self.floors: list[int | None] = []
        self.watched: list[str] = []
        self.events: list[str] = []
        self.rescan = AsyncMock(return_value=(769000, True))

    def set_wallet_scan_floor(self, height: int | None) -> None:
        self.floors.append(height)

    async def add_watch_address(self, address: str) -> None:
        self.watched.append(address)

    async def rescan_watched_history(self, start_height: int) -> tuple[int, bool]:
        self.events.append("rescan")
        return await self.rescan(start_height)  # type: ignore[no-any-return]


def _wallet(backend: _LightBackend, data_dir: Path) -> WalletService:
    return WalletService(
        MNEMONIC,
        backend,
        network="regtest",
        mixdepth_count=1,
        gap_limit=3,
        scan_range=10,
        data_dir=data_dir,
    )


def test_wallet_service_applies_persisted_floor(tmp_path: Path) -> None:
    backend = _LightBackend()
    wallet = _wallet(backend, tmp_path)
    assert backend.floors == [None]

    lower_wallet_scan_floor(
        tmp_path, wallet_fingerprint=wallet.wallet_fingerprint, network="regtest", height=123
    )
    backend2 = _LightBackend()
    _wallet(backend2, tmp_path)
    assert backend2.floors == [123]


def test_wallet_service_skips_floor_for_non_light_backend(tmp_path: Path) -> None:
    backend = OfflineBackend()
    backend.set_wallet_scan_floor = AsyncMock()  # type: ignore[method-assign]
    WalletService(MNEMONIC, backend, network="regtest", data_dir=tmp_path)
    backend.set_wallet_scan_floor.assert_not_called()


@pytest.mark.asyncio
async def test_rescan_light_client_history_registers_then_persists_after_success(
    tmp_path: Path,
) -> None:
    backend = _LightBackend()
    wallet = _wallet(backend, tmp_path)
    discover = AsyncMock(return_value=[])
    wallet.discover_fidelity_bonds = discover  # type: ignore[method-assign]
    ensure = AsyncMock()
    wallet.backend.ensure_bond_addresses_scanned = ensure  # type: ignore[method-assign]
    floor_kwargs: dict[str, Any] = {
        "wallet_fingerprint": wallet.wallet_fingerprint,
        "network": "regtest",
    }

    async def rescan(start_height: int) -> tuple[int, bool]:
        # Everything is registered, nothing persisted yet.
        assert wallet.get_address(0, 0, 0) in backend.watched
        assert wallet.get_address(0, 1, 9) in backend.watched
        assert len(backend.watched) >= 960
        assert load_wallet_scan_floor(tmp_path, **floor_kwargs) is None
        return 769000, True

    backend.rescan = AsyncMock(side_effect=rescan)

    assert await wallet.rescan_light_client_history(769000) == []

    backend.rescan.assert_awaited_once_with(769000)
    assert load_wallet_scan_floor(tmp_path, **floor_kwargs) == 769000
    discover.assert_awaited_once_with(history_scanned=True)
    ensure.assert_not_awaited()


@pytest.mark.asyncio
async def test_rescan_light_client_history_rescans_recorded_branch_ends(tmp_path: Path) -> None:
    """Addresses already marked covered beyond the initial range are rescanned too."""
    backend = _LightBackend()
    wallet = _wallet(backend, tmp_path)
    wallet.discover_fidelity_bonds = AsyncMock(return_value=[])  # type: ignore[method-assign]
    record_reconstruction_address_coverage(
        tmp_path,
        wallet_fingerprint=wallet.wallet_fingerprint,
        network="regtest",
        backend=backend,
        branch_ends={"0:0": 24},
    )
    beyond_initial = wallet.get_address(0, 0, 24)

    async def rescan(start_height: int) -> tuple[int, bool]:
        assert beyond_initial in backend.watched
        assert wallet.get_address(0, 0, 25) not in backend.watched
        return 769000, True

    backend.rescan = AsyncMock(side_effect=rescan)
    await wallet.rescan_light_client_history(769000)
    backend.rescan.assert_awaited_once()


@pytest.mark.asyncio
async def test_rescan_light_client_history_does_not_persist_when_not_widened_or_failed(
    tmp_path: Path,
) -> None:
    backend = _LightBackend()
    wallet = _wallet(backend, tmp_path)
    wallet.discover_fidelity_bonds = AsyncMock(return_value=[])  # type: ignore[method-assign]
    floor_kwargs: dict[str, Any] = {
        "wallet_fingerprint": wallet.wallet_fingerprint,
        "network": "regtest",
    }

    backend.rescan = AsyncMock(return_value=(900000, False))
    await wallet.rescan_light_client_history(900000)
    assert load_wallet_scan_floor(tmp_path, **floor_kwargs) is None

    backend.rescan = AsyncMock(side_effect=RuntimeError("not confirmed"))
    with pytest.raises(RuntimeError, match="not confirmed"):
        await wallet.rescan_light_client_history(769000)
    assert load_wallet_scan_floor(tmp_path, **floor_kwargs) is None
    wallet.discover_fidelity_bonds.assert_awaited_once()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_rescan_light_client_history_requires_watch_support(tmp_path: Path) -> None:
    wallet = WalletService(MNEMONIC, OfflineBackend(), network="regtest", data_dir=tmp_path)
    with pytest.raises(RuntimeError, match="light-client"):
        await wallet.rescan_light_client_history(100)
