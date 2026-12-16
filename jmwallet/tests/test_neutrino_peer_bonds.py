"""Counterparty fidelity bond lookups on the Neutrino backend.

neutrino-api only scans forward from ``start_height``, so the start chosen for
peer bonds decides which bonds a Neutrino taker can see.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from jmwallet.backends.base import BondVerificationRequest
from jmwallet.backends.neutrino import PEER_BOND_LOOKBACK_BLOCKS, NeutrinoBackend

TIP = 980_000
SPK = "0020" + "11" * 32


def _bond(txid: str = "a" * 64) -> BondVerificationRequest:
    return BondVerificationRequest(
        txid=txid,
        vout=0,
        utxo_pub=b"\x02" + b"\x01" * 32,
        locktime=1_900_000_000,
        address="bc1qbond",
        scriptpubkey=SPK,
    )


def _forward_scan_server(confirmed_at: dict[str, int]) -> AsyncMock:
    """Emulate ``GET v1/utxo``: a bond is only found when start <= its height."""

    async def api_call(method: str, endpoint: str, params: dict[str, Any], **_: Any) -> Any:
        txid = endpoint.split("/")[2]
        height = confirmed_at.get(txid)
        if height is None or height < params["start_height"]:
            request = httpx.Request(method, f"http://neutrino/{endpoint}")
            response = httpx.Response(404, request=request, text="UTXO not found")
            raise httpx.HTTPStatusError("404", request=request, response=response)
        return {"unspent": True, "value": 50_000_000, "block_height": height, "scriptpubkey": SPK}

    return AsyncMock(side_effect=api_call)


def _backend(network: str = "mainnet", tip: int = TIP, **kwargs: Any) -> NeutrinoBackend:
    backend = NeutrinoBackend(neutrino_url="http://localhost:8334", network=network, **kwargs)
    backend.get_block_height = AsyncMock(return_value=tip)  # type: ignore[method-assign]
    backend.get_block_time = AsyncMock(return_value=1_700_000_000)  # type: ignore[method-assign]
    return backend


@pytest.mark.asyncio
async def test_peer_bond_older_than_wallet_creation_height_is_found() -> None:
    backend = _backend()
    backend.set_wallet_creation_height(TIP - 10)
    backend._api_call = _forward_scan_server({"a" * 64: TIP - 50_000})  # type: ignore[method-assign]

    [result] = await backend.verify_bonds([_bond()])

    assert result.valid is True
    assert result.confirmations == 50_001
    await backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kwargs", "floor", "expected_start"),
    [
        ({}, None, TIP - PEER_BOND_LOOKBACK_BLOCKS),
        ({"scan_start_height": TIP - 1_000}, None, TIP - PEER_BOND_LOOKBACK_BLOCKS),
        ({"scan_start_height": 700_000}, None, 700_000),
        ({"scan_lookback_blocks": 1_000}, None, TIP - PEER_BOND_LOOKBACK_BLOCKS),
        ({"scan_lookback_blocks": 200_000}, None, TIP - 200_000),
        ({}, 650_000, 650_000),
        ({"scan_start_height": 0}, None, 610_000),
    ],
)
async def test_peer_bond_start_is_only_widened_by_wallet_settings(
    kwargs: dict[str, Any], floor: int | None, expected_start: int
) -> None:
    backend = _backend(**kwargs)
    backend.set_wallet_creation_height(TIP - 10)
    if floor is not None:
        backend.set_wallet_scan_floor(floor)
    wallet_scan_start = backend._scan_start_height
    backend._api_call = _forward_scan_server({})  # type: ignore[method-assign]

    await backend.verify_bonds([_bond()])

    assert backend._api_call.call_args.kwargs["params"]["start_height"] == expected_start
    assert backend._scan_start_height == wallet_scan_start
    await backend.close()


@pytest.mark.asyncio
async def test_miss_above_bond_epoch_is_not_conclusive() -> None:
    backend = _backend()
    backend._api_call = _forward_scan_server({})  # type: ignore[method-assign]

    [result] = await backend.verify_bonds([_bond()])

    assert result.valid is False
    assert result.conclusive is False
    assert str(TIP - PEER_BOND_LOOKBACK_BLOCKS) in (result.error or "")
    await backend.close()


@pytest.mark.asyncio
async def test_miss_covering_whole_bond_history_is_conclusive() -> None:
    backend = _backend(network="regtest", tip=500)
    backend._api_call = _forward_scan_server({})  # type: ignore[method-assign]

    [result] = await backend.verify_bonds([_bond()])

    assert backend._api_call.call_args.kwargs["params"]["start_height"] == 0
    assert result.valid is False
    assert result.conclusive is True
    await backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        httpx.HTTPStatusError(
            "504",
            request=httpx.Request("GET", "http://neutrino/v1/utxo"),
            response=httpx.Response(504, request=httpx.Request("GET", "http://neutrino")),
        ),
        httpx.ReadTimeout("timed out"),
    ],
)
async def test_lookup_failure_is_not_conclusive(
    error: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    backend = _backend()
    backend._api_call = AsyncMock(side_effect=error)  # type: ignore[method-assign]

    [result] = await backend.verify_bonds([_bond()])

    assert result.valid is False
    assert result.conclusive is False
    assert "a" * 64 not in caplog.text
    await backend.close()


@pytest.mark.asyncio
async def test_spent_bond_is_conclusive() -> None:
    backend = _backend()
    backend._api_call = AsyncMock(  # type: ignore[method-assign]
        return_value={"unspent": False, "spending_txid": "b" * 64}
    )

    [result] = await backend.verify_bonds([_bond()])

    assert result.valid is False
    assert result.conclusive is True
    assert result.error == "UTXO spent"
    await backend.close()


def _timeout_below(confirmed_at: dict[str, int], max_range: int) -> AsyncMock:
    """Forward-scan server that times out when the scanned range is too long."""
    forward = _forward_scan_server(confirmed_at)

    async def api_call(method: str, endpoint: str, params: dict[str, Any], **kw: Any) -> Any:
        if TIP - params["start_height"] > max_range:
            raise httpx.ReadTimeout("timed out")
        return await forward(method, endpoint, params=params, **kw)

    return AsyncMock(side_effect=api_call)


@pytest.mark.asyncio
async def test_timed_out_wide_lookup_falls_back_to_previous_start() -> None:
    backend = _backend()
    backend.set_wallet_creation_height(TIP - 1_000)
    backend._api_call = _timeout_below({"a" * 64: TIP - 500}, max_range=10_000)  # type: ignore[method-assign]

    [result] = await backend.verify_bonds([_bond()])

    assert result.valid is True
    starts = [c.kwargs["params"]["start_height"] for c in backend._api_call.call_args_list]
    assert starts == [TIP - PEER_BOND_LOOKBACK_BLOCKS, TIP - 1_000]
    await backend.close()


@pytest.mark.asyncio
async def test_fallback_miss_stays_inconclusive() -> None:
    backend = _backend()
    backend.set_wallet_scan_floor(600_000)
    backend.set_wallet_creation_height(TIP - 1_000)
    backend._api_call = _timeout_below({}, max_range=10_000)  # type: ignore[method-assign]

    [result] = await backend.verify_bonds([_bond()])

    starts = [c.kwargs["params"]["start_height"] for c in backend._api_call.call_args_list]
    assert starts == [610_000, TIP - 1_000]
    assert result.valid is False
    assert result.conclusive is False
    await backend.close()


@pytest.mark.asyncio
async def test_no_fallback_without_a_later_previous_start() -> None:
    backend = _backend()
    backend._api_call = _timeout_below({}, max_range=10_000)  # type: ignore[method-assign]

    [result] = await backend.verify_bonds([_bond()])

    assert result.conclusive is False
    assert backend._api_call.await_count == 1
    await backend.close()
