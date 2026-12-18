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


OLD_SERVER_STATUS = {"synced": True, "block_height": TIP}


def _forward_scan_server(confirmed_at: dict[str, int]) -> AsyncMock:
    """Emulate a server without batch lookups: ``GET v1/utxo`` only finds a
    bond when start <= its height."""

    async def api_call(
        method: str, endpoint: str, params: dict[str, Any] | None = None, **_: Any
    ) -> Any:
        if endpoint == "v1/status":
            return OLD_SERVER_STATUS
        assert params is not None
        txid = endpoint.split("/")[2]
        height = confirmed_at.get(txid)
        if height is None or height < params["start_height"]:
            request = httpx.Request(method, f"http://neutrino/{endpoint}")
            response = httpx.Response(404, request=request, text="UTXO not found")
            raise httpx.HTTPStatusError("404", request=request, response=response)
        return {"unspent": True, "value": 50_000_000, "block_height": height, "scriptpubkey": SPK}

    return AsyncMock(side_effect=api_call)


def _utxo_starts(api_call: AsyncMock) -> list[int]:
    return [
        c.kwargs["params"]["start_height"]
        for c in api_call.call_args_list
        if c.args[1].startswith("v1/utxo/")
    ]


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

    assert _utxo_starts(backend._api_call) == [expected_start]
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

    assert _utxo_starts(backend._api_call) == [0]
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
    backend._api_call = AsyncMock(side_effect=[OLD_SERVER_STATUS, error])  # type: ignore[method-assign]

    [result] = await backend.verify_bonds([_bond()])

    assert result.valid is False
    assert result.conclusive is False
    assert "a" * 64 not in caplog.text
    await backend.close()


@pytest.mark.asyncio
async def test_spent_bond_is_conclusive() -> None:
    backend = _backend()
    backend._api_call = AsyncMock(  # type: ignore[method-assign]
        side_effect=[OLD_SERVER_STATUS, {"unspent": False, "spending_txid": "b" * 64}]
    )

    [result] = await backend.verify_bonds([_bond()])

    assert result.valid is False
    assert result.conclusive is True
    assert result.error == "UTXO spent"
    await backend.close()


def _timeout_below(confirmed_at: dict[str, int], max_range: int) -> AsyncMock:
    """Forward-scan server that times out when the scanned range is too long."""
    forward = _forward_scan_server(confirmed_at)

    async def api_call(
        method: str, endpoint: str, params: dict[str, Any] | None = None, **kw: Any
    ) -> Any:
        if endpoint == "v1/status":
            return OLD_SERVER_STATUS
        assert params is not None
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
    starts = _utxo_starts(backend._api_call)
    assert starts == [TIP - PEER_BOND_LOOKBACK_BLOCKS, TIP - 1_000]
    await backend.close()


@pytest.mark.asyncio
async def test_fallback_miss_stays_inconclusive() -> None:
    backend = _backend()
    backend.set_wallet_scan_floor(600_000)
    backend.set_wallet_creation_height(TIP - 1_000)
    backend._api_call = _timeout_below({}, max_range=10_000)  # type: ignore[method-assign]

    [result] = await backend.verify_bonds([_bond()])

    starts = _utxo_starts(backend._api_call)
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
    assert len(_utxo_starts(backend._api_call)) == 1
    await backend.close()


PREFETCHED_STATUS = {
    "synced": True,
    "block_height": TIP,
    "utxo_batch_lookup": True,
    "filter_prefetch_start": 609_000,
    "filter_prefetch_height": TIP,
}


def _batch_server(
    confirmed_at: dict[str, int],
    *,
    status: dict[str, Any] = PREFETCHED_STATUS,
    spent: frozenset[str] = frozenset(),
    mismatched: frozenset[str] = frozenset(),
    batch_errors: list[Exception] | None = None,
    tamper: Any = None,
) -> AsyncMock:
    """Emulate a server with ``POST v1/utxos/lookup`` plus the per-bond endpoint."""
    forward = _forward_scan_server(confirmed_at)
    errors = list(batch_errors or [])

    async def api_call(
        method: str, endpoint: str, params: dict[str, Any] | None = None, **kw: Any
    ) -> Any:
        if endpoint == "v1/status":
            return status
        if endpoint != "v1/utxos/lookup":
            return await forward(method, endpoint, params=params, **kw)
        if errors:
            raise errors.pop(0)
        data = kw["data"]
        start = data["start_height"]
        results = []
        for outpoint in data["outpoints"]:
            height = confirmed_at.get(outpoint["txid"])
            item: dict[str, Any]
            if height is None or height < start:
                item = {"status": "not_found"}
            elif outpoint["txid"] in mismatched:
                item = {"status": "script_mismatch"}
            elif outpoint["txid"] in spent:
                item = {"status": "spent", "block_height": height, "spending_txid": "f" * 64}
            else:
                item = {
                    "status": "unspent",
                    "value": 50_000_000,
                    "block_height": height,
                    "scriptpubkey": SPK,
                }
            results.append({**outpoint, **item})
        report = {
            "start_height": start,
            "tip_height": TIP,
            "tip_hash": "00" * 32,
            "results": results,
        }
        return tamper(report) if tamper else report

    return AsyncMock(side_effect=api_call)


def _http_error(code: int, headers: dict[str, str] | None = None) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://neutrino/v1/utxos/lookup")
    response = httpx.Response(code, request=request, headers=headers)
    return httpx.HTTPStatusError(str(code), request=request, response=response)


def _batch_calls(api_call: AsyncMock) -> list[dict[str, Any]]:
    return [c.kwargs["data"] for c in api_call.call_args_list if c.args[1] == "v1/utxos/lookup"]


@pytest.mark.asyncio
async def test_batch_lookup_reaches_bond_epoch_when_prefetch_covers_it() -> None:
    old, spent, mismatched, missing = "a" * 64, "b" * 64, "c" * 64, "d" * 64
    backend = _backend()
    backend._api_call = _batch_server(  # type: ignore[method-assign]
        {old: 650_000, spent: 700_000, mismatched: 800_000},
        spent=frozenset({spent}),
        mismatched=frozenset({mismatched}),
    )

    results = await backend.verify_bonds([_bond(t) for t in (old, spent, mismatched, missing)])

    [batch] = _batch_calls(backend._api_call)
    assert batch["start_height"] == 610_000
    assert [o["txid"] for o in batch["outpoints"]] == [old, spent, mismatched, missing]
    assert _utxo_starts(backend._api_call) == []
    assert results[0].valid is True and results[0].confirmations == TIP - 650_000 + 1
    assert (results[1].valid, results[1].conclusive, results[1].error) == (
        False,
        True,
        "UTXO spent",
    )
    assert (results[2].valid, results[2].conclusive) == (False, True)
    assert results[2].error == "ScriptPubKey mismatch"
    assert (results[3].valid, results[3].conclusive) == (False, True)
    await backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        {**PREFETCHED_STATUS, "filter_prefetch_height": TIP - 10_000},
        {k: v for k, v in PREFETCHED_STATUS.items() if k != "filter_prefetch_height"},
        {k: v for k, v in PREFETCHED_STATUS.items() if not k.startswith("filter_prefetch")},
        {**PREFETCHED_STATUS, "filter_prefetch_start": TIP - 1_000},
    ],
    ids=["prefetch-lagging", "prefetch-height-unknown", "prefetch-disabled", "prefetch-shallow"],
)
async def test_batch_lookup_keeps_peer_window_without_deep_prefetch(status: dict[str, Any]) -> None:
    backend = _backend()
    backend._api_call = _batch_server({"a" * 64: 650_000}, status=status)  # type: ignore[method-assign]

    [result] = await backend.verify_bonds([_bond()])

    [batch] = _batch_calls(backend._api_call)
    assert batch["start_height"] == TIP - PEER_BOND_LOOKBACK_BLOCKS
    assert (result.valid, result.conclusive) == (False, False)
    await backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [422, 503, 504])
async def test_failed_batch_falls_back_to_per_bond_lookups(code: int) -> None:
    backend = _backend()
    backend._api_call = _batch_server(  # type: ignore[method-assign]
        {"a" * 64: TIP - 100}, batch_errors=[_http_error(code)]
    )

    [result] = await backend.verify_bonds([_bond()])

    assert len(_batch_calls(backend._api_call)) == 1
    assert _utxo_starts(backend._api_call) == [TIP - PEER_BOND_LOOKBACK_BLOCKS]
    assert result.valid is True
    await backend.close()


@pytest.mark.asyncio
async def test_busy_batch_is_retried_after_capped_retry_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("jmwallet.backends.neutrino.asyncio.sleep", fake_sleep)
    backend = _backend()
    backend._api_call = _batch_server(  # type: ignore[method-assign]
        {"a" * 64: 650_000}, batch_errors=[_http_error(429, {"Retry-After": "90"})]
    )

    [result] = await backend.verify_bonds([_bond()])

    assert sleeps == [30.0]
    assert len(_batch_calls(backend._api_call)) == 2
    assert _utxo_starts(backend._api_call) == []
    assert result.valid is True
    await backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tamper",
    [
        lambda r: {**r, "start_height": r["start_height"] + 1},
        lambda r: {**r, "results": r["results"][:-1]},
        lambda r: {**r, "results": [{**r["results"][0], "txid": "e" * 64}]},
        lambda r: [],
    ],
    ids=["other-start", "missing-result", "other-outpoint", "not-an-object"],
)
async def test_malformed_batch_report_falls_back_to_per_bond_lookups(tamper: Any) -> None:
    backend = _backend()
    backend._api_call = _batch_server({"a" * 64: TIP - 100}, tamper=tamper)  # type: ignore[method-assign]

    [result] = await backend.verify_bonds([_bond()])

    assert _utxo_starts(backend._api_call) == [TIP - PEER_BOND_LOOKBACK_BLOCKS]
    assert result.valid is True
    await backend.close()


@pytest.mark.asyncio
async def test_large_bond_sets_are_split_into_bounded_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("jmwallet.backends.neutrino._BOND_BATCH_MAX_OUTPOINTS", 2)
    txids = [c * 64 for c in "abc"]
    backend = _backend()
    backend._api_call = _batch_server(dict.fromkeys(txids, 650_000))  # type: ignore[method-assign]

    results = await backend.verify_bonds([_bond(t) for t in txids])

    assert [len(b["outpoints"]) for b in _batch_calls(backend._api_call)] == [2, 1]
    assert [r.txid for r in results] == txids
    assert all(r.valid for r in results)
    await backend.close()
