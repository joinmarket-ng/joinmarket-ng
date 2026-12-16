"""CoinJoin fees are sized with the destination output at its real size."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from _taker_test_helpers import initialize_test_commitment_history, make_taker_config, make_utxo
from bitcointx.segwit_addr import encode as encode_segwit_address
from jmcore.bitcoin import TxInput, TxOutput, calculate_tx_vsize, serialize_transaction
from jmcore.fee_policy import output_script_extra_vsize

from taker.coinjoin_session import CoinJoinSession
from taker.taker import Taker

P2WPKH = bytes.fromhex("0014" + "11" * 20)
P2TR = bytes.fromhex("5120" + "22" * 32)
P2WPKH_WITNESS = [b"\x30" * 72, b"\x02" * 33]


def _make_taker(tmp_path: Path) -> Taker:
    initialize_test_commitment_history(tmp_path)
    utxo = make_utxo(txid_char="a", value=25_000_000, mixdepth=0, confirmations=10)
    wallet = AsyncMock()
    wallet.mixdepth_count = 5
    wallet.wallet_fingerprint = "deadbeef"
    wallet.get_utxos = AsyncMock(return_value=[utxo])
    wallet.get_locked_input_outpoints = Mock(return_value=set())
    wallet.select_utxos = Mock(return_value=[utxo])
    wallet.reserve_coinjoin_inputs = Mock(return_value=True)

    backend = AsyncMock()
    backend.can_provide_neutrino_metadata = Mock(return_value=False)
    backend.requires_neutrino_metadata = Mock(return_value=False)
    backend.get_block_height = AsyncMock(return_value=840_000)
    backend.get_mempool_min_fee = AsyncMock(return_value=None)

    taker = Taker(wallet, backend, make_taker_config(data_dir=tmp_path, fee_rate=1.0))
    taker.directory_client.fetch_orderbook = AsyncMock(return_value=[])
    return taker


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "version,program,extra",
    [(0, b"\xaa" * 20, 0), (0, b"\xaa" * 32, 12), (1, b"\xaa" * 32, 12)],
)
async def test_destination_script_size_is_recorded(
    tmp_path: Path, version: int, program: bytes, extra: int
) -> None:
    taker = _make_taker(tmp_path)
    destination = encode_segwit_address("bcrt", version, program)
    assert destination is not None

    await taker.do_coinjoin(amount=5_000_000, destination=destination, mixdepth=0)

    assert taker._session.destination_extra_vsize == extra


@pytest.mark.parametrize("num_makers", [3, 5, 8])
def test_fee_for_p2tr_destination_covers_signed_size(num_makers: int) -> None:
    rate = 1.0
    num_inputs = 1 + num_makers
    outputs = [TxOutput(1, P2TR)] + [TxOutput(1, P2WPKH)] * (1 + 2 * num_makers)
    inputs = [TxInput.from_hex(f"{index + 1:064x}", 0) for index in range(num_inputs)]
    signed = serialize_transaction(2, inputs, outputs, 0, witnesses=[P2WPKH_WITNESS] * num_inputs)
    signed_vsize = calculate_tx_vsize(signed)

    session = CoinJoinSession()
    session._randomized_fee_rate = rate
    assert session._estimate_tx_fee(num_inputs, len(outputs)) < rate * signed_vsize

    session.destination_extra_vsize = output_script_extra_vsize(P2TR)
    assert session._estimate_tx_fee(num_inputs, len(outputs)) >= rate * signed_vsize
