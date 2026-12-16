"""Maker miner-fee verification uses the serialized weight of the transaction."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from jmcore.bitcoin import (
    TxInput,
    TxOutput,
    calculate_tx_vsize,
    parse_transaction,
    serialize_transaction,
)
from jmwallet.backends.base import UTXO

from maker.coinjoin import CoinJoinSession, estimate_signed_vsize

P2WPKH = bytes.fromhex("0014" + "11" * 20)
P2PKH = bytes.fromhex("76a914" + "22" * 20 + "88ac")
P2SH = bytes.fromhex("a914" + "33" * 20 + "87")
P2WSH = bytes.fromhex("0020" + "44" * 32)
P2TR = bytes.fromhex("5120" + "66" * 32)
P2WPKH_WITNESS = [b"\x30" * 72, b"\x02" * 33]
P2PKH_SCRIPTSIG = bytes([72]) + b"\x30" * 72 + bytes([33]) + b"\x02" * 33
NESTED_SCRIPTSIG = bytes([22]) + bytes.fromhex("0014" + "55" * 20)


def _inputs(count: int) -> list[TxInput]:
    return [TxInput.from_hex(f"{index + 1:064x}", 0) for index in range(count)]


def _unsigned(inputs: int, outputs: list[TxOutput]) -> bytes:
    return serialize_transaction(2, _inputs(inputs), outputs, 0)


def _estimate(tx_bytes: bytes, scripts: list[bytes | None]) -> int:
    return estimate_signed_vsize(parse_transaction(tx_bytes.hex()), scripts)


@pytest.mark.parametrize("num_inputs,num_outputs", [(1, 1), (3, 4), (5, 5)])
def test_all_p2wpkh_matches_classic_estimate_and_signed_size(
    num_inputs: int, num_outputs: int
) -> None:
    outputs = [TxOutput(value=1, script=P2WPKH)] * num_outputs
    estimate = _estimate(_unsigned(num_inputs, outputs), [P2WPKH] * num_inputs)

    assert estimate == num_inputs * 68 + num_outputs * 31 + 11
    signed = serialize_transaction(
        2, _inputs(num_inputs), outputs, 0, witnesses=[P2WPKH_WITNESS] * num_inputs
    )
    assert estimate >= calculate_tx_vsize(signed)


def test_unknown_prevouts_fall_back_to_p2wpkh_sizing() -> None:
    outputs = [TxOutput(value=1, script=P2WPKH)] * 2
    tx = _unsigned(2, outputs)

    assert _estimate(tx, [None, P2WSH]) == _estimate(tx, [P2WPKH, P2WPKH])


def test_output_scripts_are_measured_not_assumed() -> None:
    p2wpkh_outputs = [TxOutput(value=1, script=P2WPKH)] * 2
    large_outputs = [TxOutput(value=1, script=b"\x6a" * 100)] * 2
    baseline = _estimate(_unsigned(2, p2wpkh_outputs), [P2WPKH] * 2)

    assert _estimate(_unsigned(2, large_outputs), [P2WPKH] * 2) == baseline + 2 * (100 - 22)


def test_mixed_input_types_cover_final_signed_size() -> None:
    outputs = [TxOutput(value=1, script=P2WPKH), TxOutput(value=1, script=P2PKH)]
    scripts: list[bytes | None] = [P2WPKH, P2PKH, P2SH]
    estimate = _estimate(_unsigned(3, outputs), scripts)

    inputs = _inputs(3)
    inputs[1].scriptsig = P2PKH_SCRIPTSIG
    inputs[2].scriptsig = NESTED_SCRIPTSIG
    signed = serialize_transaction(
        2, inputs, outputs, 0, witnesses=[P2WPKH_WITNESS, [], P2WPKH_WITNESS]
    )
    assert estimate == calculate_tx_vsize(signed)


def test_all_legacy_transaction_has_no_witness_overhead() -> None:
    outputs = [TxOutput(value=1, script=P2PKH)]
    inputs = _inputs(2)
    for tx_input in inputs:
        tx_input.scriptsig = P2PKH_SCRIPTSIG
    signed = serialize_transaction(2, inputs, outputs, 0)

    assert _estimate(_unsigned(2, outputs), [P2PKH, P2PKH]) == calculate_tx_vsize(signed)


def test_present_signature_data_is_not_double_counted_or_undercounted() -> None:
    outputs = [TxOutput(value=1, script=P2WPKH)]
    inputs = _inputs(2)
    inputs[0].scriptsig = P2PKH_SCRIPTSIG
    signed = serialize_transaction(2, inputs, outputs, 0, witnesses=[[], P2WPKH_WITNESS])
    exact = calculate_tx_vsize(signed)

    assert _estimate(signed, [P2PKH, P2WPKH]) == exact

    oversized = [[b"\x01" * 400], P2WPKH_WITNESS]
    big = serialize_transaction(2, _inputs(2), outputs, 0, witnesses=oversized)
    assert _estimate(big, [P2WPKH, P2WPKH]) >= calculate_tx_vsize(big)
    assert _estimate(big, [P2WPKH, P2WPKH]) > _estimate(_unsigned(2, outputs), [P2WPKH] * 2)


def _session(foreign_script: bytes, rate: float) -> CoinJoinSession:
    backend = MagicMock()
    backend.get_utxo = AsyncMock(
        return_value=UTXO("bb" * 32, 1, 10_000, "addr", 1, foreign_script.hex())
    )
    session = CoinJoinSession(
        taker_nick="J5FeeVsize",
        offer=MagicMock(),
        wallet=MagicMock(),
        backend=backend,
        minimum_fee_rate_sat_vb=rate,
    )
    session.our_utxos = {("aa" * 32, 0): MagicMock(value=10_000, scriptpubkey=P2WPKH.hex())}
    return session


def _two_input_tx(output_script: bytes, fee: int) -> str:
    inputs = [TxInput.from_hex("aa" * 32, 0), TxInput.from_hex("bb" * 32, 1)]
    outputs = [TxOutput(value=20_000 - fee, script=output_script)]
    return serialize_transaction(2, inputs, outputs, 0).hex()


@pytest.mark.asyncio
async def test_fee_boundary_uses_actual_output_script_size() -> None:
    rate = 2.0
    large_output = b"\x6a" * 200
    vsize = estimate_signed_vsize(
        parse_transaction(_two_input_tx(large_output, 0)), [P2WPKH, P2WPKH]
    )
    assert vsize > 2 * 68 + 31 + 11
    minimum_fee = int(rate * vsize)
    session = _session(P2WPKH, rate)

    assert (
        await session._verify_minimum_miner_fee(_two_input_tx(large_output, minimum_fee), None)
        is None
    )
    error = await session._verify_minimum_miner_fee(
        _two_input_tx(large_output, minimum_fee - 1), None
    )
    assert error is not None and "below required" in error


@pytest.mark.asyncio
async def test_fee_boundary_accounts_for_legacy_foreign_input() -> None:
    rate = 2.0
    vsize = estimate_signed_vsize(parse_transaction(_two_input_tx(P2WPKH, 0)), [P2WPKH, P2PKH])
    assert vsize > 2 * 68 + 31 + 11
    minimum_fee = int(rate * vsize)
    session = _session(P2PKH, rate)

    assert await session._verify_minimum_miner_fee(_two_input_tx(P2WPKH, minimum_fee), None) is None
    error = await session._verify_minimum_miner_fee(_two_input_tx(P2WPKH, minimum_fee - 1), None)
    assert error is not None and "below required" in error


@pytest.mark.asyncio
async def test_ordinary_p2wpkh_boundary_is_unchanged() -> None:
    rate = 2.0
    session = _session(P2WPKH, rate)
    minimum_fee = int(rate * (2 * 68 + 31 + 11))

    assert await session._verify_minimum_miner_fee(_two_input_tx(P2WPKH, minimum_fee), None) is None
    assert "below required" in (
        await session._verify_minimum_miner_fee(_two_input_tx(P2WPKH, minimum_fee - 1), None) or ""
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "script", [P2SH, P2PKH, P2WSH, P2TR], ids=["p2sh", "p2pkh", "p2wsh", "p2tr"]
)
async def test_fee_sized_for_p2wpkh_outputs_is_accepted_for_address_outputs(
    script: bytes,
) -> None:
    rate = 2.0
    session = _session(P2WPKH, rate)
    minimum_fee = int(rate * (2 * 68 + 31 + 11))

    assert await session._verify_minimum_miner_fee(_two_input_tx(script, minimum_fee), None) is None
    assert "below required" in (
        await session._verify_minimum_miner_fee(_two_input_tx(script, minimum_fee - 1), None) or ""
    )


@pytest.mark.asyncio
async def test_only_one_address_output_gets_the_allowance() -> None:
    rate = 2.0
    session = _session(P2WPKH, rate)
    minimum_fee = int(rate * (2 * 68 + 2 * 31 + 11 + 12))

    def tx(fee: int) -> str:
        inputs = [TxInput.from_hex("aa" * 32, 0), TxInput.from_hex("bb" * 32, 1)]
        outputs = [TxOutput(value=1_000, script=P2TR), TxOutput(value=19_000 - fee, script=P2WSH)]
        return serialize_transaction(2, inputs, outputs, 0).hex()

    assert await session._verify_minimum_miner_fee(tx(minimum_fee), None) is None
    assert "below required" in (
        await session._verify_minimum_miner_fee(tx(minimum_fee - 1), None) or ""
    )


@pytest.mark.asyncio
async def test_scripts_larger_than_address_outputs_get_no_allowance() -> None:
    rate = 2.0
    script = b"\x6a" * 35
    session = _session(P2WPKH, rate)
    minimum_fee = int(rate * (2 * 68 + 31 + 11 + 13))

    assert await session._verify_minimum_miner_fee(_two_input_tx(script, minimum_fee), None) is None
    assert "below required" in (
        await session._verify_minimum_miner_fee(_two_input_tx(script, minimum_fee - 1), None) or ""
    )
