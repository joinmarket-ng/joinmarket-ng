"""Equivalence and scale tests for linking fidelity bonds to offers."""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock

from jmcore.models import FidelityBond, Offer, OfferType, OrderBook

from orderbook_watcher.aggregator import OrderbookAggregator

LOCKTIME = 2_000_000_000


def _aggregator() -> OrderbookAggregator:
    return OrderbookAggregator(
        directory_nodes=[],
        network="mainnet",
        mempool_api_url="",
        blockchain_backend=AsyncMock(),
    )


def _bond(
    counterparty: str,
    index: int,
    *,
    bond_value: int | None = 100,
    with_data: bool = True,
    script: str = "script",
    verification_valid: bool | None = None,
    verification_stale: bool = False,
) -> FidelityBond:
    txid = f"{index:064x}"
    data = {"utxo_pub": f"pub{index}"} if with_data else None
    return FidelityBond(
        counterparty=counterparty,
        utxo_txid=txid,
        utxo_vout=index % 3,
        bond_value=bond_value,
        locktime=LOCKTIME + index,
        amount=0,
        script=script,
        utxo_confirmations=0,
        cert_expiry=0,
        fidelity_bond_data=data,
        verification_valid=verification_valid,
        verification_stale=verification_stale,
    )


def _claim(bond: FidelityBond, **overrides: object) -> dict[str, Any]:
    claim: dict[str, Any] = {
        "utxo_txid": bond.utxo_txid,
        "utxo_vout": bond.utxo_vout,
        "locktime": bond.locktime,
        "utxo_pub": (bond.fidelity_bond_data or {}).get("utxo_pub") or bond.script,
    }
    claim.update(overrides)
    return claim


def _offer(counterparty: str, oid: int, data: dict[str, Any] | None = None) -> Offer:
    return Offer(
        counterparty=counterparty,
        oid=oid,
        ordertype=OfferType.SW0_RELATIVE,
        minsize=10_000,
        maxsize=1_000_000,
        txfee=1000,
        cjfee="0.001",
        fidelity_bond_data=data,
    )


def _reference_link(orderbook: OrderBook) -> list[tuple[Any, ...]]:
    for offer in orderbook.offers:
        offer.fidelity_bond_value = 0
        offer.fidelity_bond_verified = None
        offer.fidelity_bond_verification_stale = False

    for offer in orderbook.offers:
        if offer.fidelity_bond_data:
            matching_bonds = [
                bond
                for bond in orderbook.fidelity_bonds
                if bond.counterparty == offer.counterparty
                and bond.utxo_txid == offer.fidelity_bond_data.get("utxo_txid")
                and bond.utxo_vout == offer.fidelity_bond_data.get("utxo_vout")
                and bond.locktime == offer.fidelity_bond_data.get("locktime")
                and ((bond.fidelity_bond_data or {}).get("utxo_pub") or bond.script)
                == offer.fidelity_bond_data.get("utxo_pub")
            ]
            if matching_bonds and matching_bonds[0].bond_value is not None:
                offer.fidelity_bond_value = matching_bonds[0].bond_value
            if matching_bonds:
                offer.fidelity_bond_verified = matching_bonds[0].verification_valid
                offer.fidelity_bond_verification_stale = matching_bonds[0].verification_stale
            continue

        matching_bonds = [
            bond for bond in orderbook.fidelity_bonds if bond.counterparty == offer.counterparty
        ]
        if not matching_bonds:
            continue
        bond = max(
            matching_bonds,
            key=lambda candidate: candidate.bond_value if candidate.bond_value is not None else 0,
        )
        if bond.fidelity_bond_data and bond.bond_value is not None:
            offer.fidelity_bond_data = bond.fidelity_bond_data
            offer.fidelity_bond_value = bond.bond_value
    return _snapshot(orderbook)


def _snapshot(orderbook: OrderBook) -> list[tuple[Any, ...]]:
    return [
        (
            offer.fidelity_bond_value,
            offer.fidelity_bond_verified,
            offer.fidelity_bond_verification_stale,
            offer.fidelity_bond_data,
        )
        for offer in orderbook.offers
    ]


def _fixture() -> OrderBook:
    first = _bond("alice", 1, bond_value=500, verification_valid=True)
    duplicate = _bond("alice", 1, bond_value=900, verification_valid=False)
    duplicate.locktime = first.locktime
    duplicate.utxo_vout = first.utxo_vout
    duplicate.utxo_txid = first.utxo_txid
    second = _bond("alice", 2, bond_value=700, verification_stale=True)
    no_data = _bond("bob", 3, with_data=False, script="bobscript", bond_value=None)
    none_value = _bond("carol", 4, bond_value=None)
    low = _bond("dave", 5, bond_value=10)
    high = _bond("dave", 6, bond_value=10)
    tied = _bond("erin", 7, bond_value=None, with_data=False)
    tied_two = _bond("erin", 8, bond_value=0)
    bonds = [first, duplicate, second, no_data, none_value, low, high, tied, tied_two]

    offers = [
        _offer("alice", 0, _claim(first)),
        _offer("alice", 1, _claim(second)),
        _offer("alice", 2, _claim(second, utxo_vout=99)),
        _offer("mallory", 3, _claim(first)),
        _offer("bob", 4, _claim(no_data)),
        _offer("carol", 5, _claim(none_value)),
        _offer("alice", 6, _claim(first, utxo_pub=["unhashable"])),
        _offer("alice", 7, {"utxo_txid": first.utxo_txid}),
        _offer("alice", 8),
        _offer("bob", 9),
        _offer("carol", 10),
        _offer("dave", 11),
        _offer("erin", 12),
        _offer("nobody", 13),
        _offer("alice", 14, _claim(first, utxo_vout=str(first.utxo_vout))),
    ]
    offers[0].fidelity_bond_value = 12345
    offers[0].fidelity_bond_verified = False
    return OrderBook(offers=offers, fidelity_bonds=bonds)


def test_link_matches_nested_scan_reference() -> None:
    expected = _reference_link(_fixture())
    orderbook = _fixture()

    _aggregator()._link_bonds_to_offers(orderbook)

    assert _snapshot(orderbook) == expected
    assert orderbook.offers[0].fidelity_bond_value == 500
    assert orderbook.offers[0].fidelity_bond_verified is True


def test_link_scales_to_ten_thousand_offers_and_bonds() -> None:
    count = 10_000
    bonds = [_bond(f"maker{i}", i, bond_value=i + 1) for i in range(count)]
    offers = [_offer(f"maker{i}", i, _claim(bonds[i])) for i in range(count)]
    orderbook = OrderBook(offers=offers, fidelity_bonds=bonds)

    start = time.monotonic()
    _aggregator()._link_bonds_to_offers(orderbook)
    elapsed = time.monotonic() - start

    assert elapsed < 5
    assert all(offer.fidelity_bond_value == i + 1 for i, offer in enumerate(offers))
