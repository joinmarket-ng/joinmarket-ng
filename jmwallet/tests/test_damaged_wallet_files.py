"""A wallet data file that cannot be read must never be replaced or taken as empty."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from jmwallet.wallet.bond_registry import (
    BondRegistry,
    BondRegistryError,
    get_registry_path,
    load_registry,
    save_registry,
)
from jmwallet.wallet.utxo_metadata import (
    UTXOMetadataStore,
    WalletMetadataError,
    load_metadata_store,
)

COIN_A = "aa" * 32 + ":0"
COIN_B = "bb" * 32 + ":1"
READ = "jmwallet.wallet.utxo_metadata.read_sensitive_file"


@pytest.fixture
def store(tmp_path: Path) -> UTXOMetadataStore:
    store = UTXOMetadataStore(tmp_path / "metadata.jsonl")
    store.freeze(COIN_A)
    return store


def test_failed_read_neither_forgets_nor_overwrites(store: UTXOMetadataStore) -> None:
    before = store.path.read_bytes()
    with patch(READ, side_effect=PermissionError("denied")):
        with pytest.raises(WalletMetadataError, match="permissions"):
            store.freeze(COIN_B)
    assert store.path.read_bytes() == before
    assert store.is_frozen(COIN_A)


def test_invalid_utf8_is_left_unchanged(store: UTXOMetadataStore) -> None:
    damaged = store.path.read_bytes() + b"\xff\xfe\n"
    store.path.write_bytes(damaged)
    with pytest.raises(WalletMetadataError, match="backup"):
        store.freeze(COIN_B)
    assert store.path.read_bytes() == damaged


def test_uninterpretable_lines_survive_saves(store: UTXOMetadataStore) -> None:
    bad = ['{"type":"output","ref":"cc', "[1,2]", '{"type":"output","spendable":false}']
    with store.path.open("a") as handle:
        handle.write("\n".join(bad) + "\n")
    store.freeze(COIN_B)
    store.unfreeze(COIN_A)
    store.unfreeze(COIN_B)
    lines = store.path.read_text().splitlines()
    assert [line for line in lines if line in bad] == bad


def test_wallet_open_refuses_unreadable_metadata(tmp_path: Path) -> None:
    load_metadata_store(tmp_path, fingerprint="deadbeef").freeze(COIN_A)
    with patch(READ, side_effect=PermissionError("denied")):
        with pytest.raises(WalletMetadataError):
            load_metadata_store(tmp_path, fingerprint="deadbeef")


def test_failed_migration_is_retried_on_next_open(tmp_path: Path) -> None:
    load_metadata_store(tmp_path).freeze(COIN_A)
    with patch(READ, side_effect=PermissionError("denied")):
        with pytest.raises(WalletMetadataError):
            load_metadata_store(tmp_path, fingerprint="deadbeef")
    assert load_metadata_store(tmp_path, fingerprint="deadbeef").is_frozen(COIN_A)


@pytest.mark.parametrize("content", ["{broken", json.dumps({"bonds": "nope"})])
def test_damaged_registry_is_never_replaced(tmp_path: Path, content: str) -> None:
    path = get_registry_path(tmp_path, "deadbeef")
    path.write_text(content)
    registry = load_registry(tmp_path, "deadbeef")
    assert registry.bonds == []
    with pytest.raises(BondRegistryError):
        save_registry(registry, tmp_path, "deadbeef")
    assert path.read_text() == content


def test_absent_registry_can_be_created(tmp_path: Path) -> None:
    save_registry(load_registry(tmp_path, "deadbeef"), tmp_path, "deadbeef")
    assert load_registry(tmp_path, "deadbeef") == BondRegistry()
