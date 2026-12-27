"""Delete a daemon wallet file and the local state that belongs to it.

The daemon keeps wallets as ``<wallets_dir>/<name>.jmdat``. Labels, address
history and scan state live next to them, keyed by the wallet fingerprint, and
the Neutrino backend keeps a watch list for the wallet's addresses. Two
``.jmdat`` files can hold the same wallet, so that state is only removed when
no other wallet file is known or suspected to share the fingerprint.

The fingerprint is stored inside each file's encrypted payload. Another wallet
file can only be checked when it opens with the password given for this one;
any file that doesn't is treated as possibly sharing the fingerprint.

Bitcoin Core descriptor wallets are always kept: Core has no deletion RPC, and
removing its files is left to ``jm-wallet delete --core-wallet-dir``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from jmcore.secure_files import read_private_file
from jmwalletd.wallet_ops import (
    _decrypt_wallet_file,
    _run_wallet_file_operation,
    _wallet_file_lock,
)


class WalletIdentityUnconfirmed(ValueError):
    """The wallet file has no saved identity, so its fingerprint is ambiguous."""


@dataclass
class WalletDeletionPlan:
    """What deleting one wallet file removes, and what it keeps."""

    walletname: str
    wallet_path: Path
    mnemonic: str
    bip39_passphrase: str
    fingerprint: str
    # Other wallet files that hold, or may hold, the same fingerprint.
    possibly_shared_with: list[str] = field(default_factory=list)
    # Fingerprint-scoped local files that exist and would be removed.
    state_files: list[Path] = field(default_factory=list)

    @property
    def shared(self) -> bool:
        return bool(self.possibly_shared_with)


@dataclass
class WalletDeletionResult:
    removed_files: list[str]
    neutrino_watches_removed: int
    history_entries: int
    bond_entries: int


def _saved_fingerprint(data: dict[str, Any]) -> str | None:
    identity = data.get("wallet_identity")
    if isinstance(identity, dict) and isinstance(identity.get("fingerprint"), str):
        return str(identity["fingerprint"])
    return None


def _open_target(wallet_path: Path, password: str, bip39_passphrase: str) -> tuple[str, str]:
    """Return the mnemonic and confirmed fingerprint of the wallet to delete.

    Raises:
        FileNotFoundError: If the file doesn't exist.
        WalletIdentityUnconfirmed: If the file has no saved wallet identity.
        ValueError: If the password or BIP39 passphrase is wrong.
    """
    from jmcore.wallet_metadata import WalletIdentity
    from jmwallet.backends.descriptor_wallet import get_mnemonic_fingerprint

    if not wallet_path.exists():
        raise FileNotFoundError(f"Wallet file not found: {wallet_path}")
    data = json.loads(_decrypt_wallet_file(read_private_file(wallet_path), password=password))
    mnemonic: str = data["mnemonic"]
    if "wallet_identity" not in data:
        raise WalletIdentityUnconfirmed(
            "This wallet file has no saved identity, so the wallet it belongs to depends on "
            "the BIP39 passphrase used to unlock it. Recover it into a new wallet file first."
        )
    identity = WalletIdentity.model_validate(data["wallet_identity"])
    if get_mnemonic_fingerprint(mnemonic, bip39_passphrase) != identity.fingerprint or (
        identity.bip39 == "required" and not bip39_passphrase
    ):
        raise ValueError("BIP39 passphrase does not match the saved wallet identity")
    return mnemonic, identity.fingerprint


def _possibly_shared_with(
    wallets_dir: Path, wallet_path: Path, password: str, fingerprint: str
) -> list[str]:
    """Return the other wallet files that hold or may hold ``fingerprint``."""
    shared: list[str] = []
    for other in sorted(wallets_dir.glob("*.jmdat")):
        if other.name == wallet_path.name:
            continue
        try:
            data = json.loads(_decrypt_wallet_file(read_private_file(other), password=password))
        except Exception:
            # Another password, or unreadable: its fingerprint is unknown.
            shared.append(other.name)
            continue
        other_fingerprint = _saved_fingerprint(data)
        if other_fingerprint is None or other_fingerprint == fingerprint:
            shared.append(other.name)
    return shared


def _state_files(data_dir: Path, wallet_path: Path, fingerprint: str) -> list[Path]:
    from jmwallet.wallet.deletion import local_wallet_artifact_paths

    # local_wallet_artifact_paths ends with the mnemonic file's sidecar and the
    # mnemonic file itself; for the daemon those are the .jmdat, removed last.
    paths = local_wallet_artifact_paths(data_dir, wallet_path, fingerprint)[:-2]
    return [p for p in paths if p.exists() or p.is_symlink()]


def _build_plan(
    *,
    wallets_dir: Path,
    walletname: str,
    data_dir: Path,
    password: str,
    bip39_passphrase: str,
) -> WalletDeletionPlan:
    wallet_path = wallets_dir / walletname
    with _wallet_file_lock(wallet_path):
        mnemonic, fingerprint = _open_target(wallet_path, password, bip39_passphrase)
        shared = _possibly_shared_with(wallets_dir, wallet_path, password, fingerprint)
    plan = WalletDeletionPlan(
        walletname=walletname,
        wallet_path=wallet_path,
        mnemonic=mnemonic,
        bip39_passphrase=bip39_passphrase,
        fingerprint=fingerprint,
        possibly_shared_with=shared,
    )
    if not plan.shared:
        plan.state_files = _state_files(data_dir, wallet_path, fingerprint)
    return plan


async def plan_wallet_deletion(
    *,
    wallets_dir: Path,
    walletname: str,
    data_dir: Path,
    password: str,
    bip39_passphrase: str,
) -> WalletDeletionPlan:
    """Check the credentials and work out what deleting the wallet would remove.

    Raises:
        FileNotFoundError: If the wallet file doesn't exist.
        FileExistsError: If another wallet operation is in progress.
        WalletIdentityUnconfirmed: If the wallet's identity is ambiguous.
        ValueError: If the password or BIP39 passphrase is wrong.
    """
    return await _run_wallet_file_operation(
        _build_plan,
        wallets_dir=wallets_dir,
        walletname=walletname,
        data_dir=data_dir,
        password=password,
        bip39_passphrase=bip39_passphrase,
    )


def _neutrino_watch_addresses(plan: WalletDeletionPlan, data_dir: Path) -> list[str] | None:
    """Return the wallet's Neutrino watch set, or None for other backends."""
    from jmcore.cli_common import resolve_backend_settings
    from jmcore.settings import get_settings
    from jmwallet.wallet.deletion import collect_neutrino_watch_addresses

    settings = get_settings()
    backend = resolve_backend_settings(settings, data_dir=data_dir)
    if backend.backend_type != "neutrino":
        return None
    return list(
        collect_neutrino_watch_addresses(
            data_dir=data_dir,
            mnemonic=plan.mnemonic,
            bip39_passphrase=plan.bip39_passphrase,
            fingerprint=plan.fingerprint,
            network=backend.bitcoin_network,
            neutrino_url=backend.neutrino_url,
            mixdepth_count=settings.wallet.mixdepth_count,
            gap_limit=settings.wallet.gap_limit,
            scan_range=settings.wallet.scan_range,
        )
    )


async def _remove_neutrino_watches(plan: WalletDeletionPlan, data_dir: Path) -> int:
    from jmcore.cli_common import resolve_backend_settings
    from jmcore.settings import get_settings
    from jmwallet.wallet.deletion import remove_neutrino_wallet_watches

    addresses = _neutrino_watch_addresses(plan, data_dir)
    if not addresses:
        return 0
    backend = resolve_backend_settings(get_settings(), data_dir=data_dir)
    removed, _ = await remove_neutrino_wallet_watches(backend, addresses)
    return removed


def _delete_local_files(
    plan: WalletDeletionPlan,
    *,
    data_dir: Path,
    delete_history: bool,
    delete_bond_registry: bool,
) -> tuple[list[str], int, int]:
    from jmwallet.history import delete_wallet_history_entries
    from jmwallet.wallet.bip32 import HDKey, mnemonic_to_seed
    from jmwallet.wallet.bond_registry import (
        delete_wallet_registry_entries,
        make_wallet_ownership_predicate,
    )
    from jmwalletd.wallet_ops import _get_network

    removed: list[str] = []
    history_entries = bond_entries = 0
    with _wallet_file_lock(plan.wallet_path):
        if not plan.shared:
            if delete_history:
                history_entries = delete_wallet_history_entries(plan.fingerprint, data_dir)
            if delete_bond_registry:
                master_key = HDKey.from_seed(mnemonic_to_seed(plan.mnemonic, plan.bip39_passphrase))
                coin_type = 0 if _get_network() == "mainnet" else 1
                predicate = make_wallet_ownership_predicate(master_key, f"m/84'/{coin_type}'")
                bond_entries = delete_wallet_registry_entries(data_dir, plan.fingerprint, predicate)
            for path in plan.state_files:
                if path.is_dir() and not path.is_symlink():
                    raise ValueError(f"Refusing to delete unexpected directory: {path}")
                path.unlink(missing_ok=True)
                removed.append(path.name)
        # The wallet file goes last, so a failure above leaves it recoverable.
        plan.wallet_path.unlink()
        removed.append(plan.wallet_path.name)
    return removed, history_entries, bond_entries


async def execute_wallet_deletion(
    plan: WalletDeletionPlan,
    *,
    data_dir: Path,
    delete_history: bool,
    delete_bond_registry: bool,
) -> WalletDeletionResult:
    """Remove the Neutrino watches, then the local state, then the wallet file."""
    watches = 0
    if not plan.shared:
        watches = await _remove_neutrino_watches(plan, data_dir)
    removed, history_entries, bond_entries = await _run_wallet_file_operation(
        _delete_local_files,
        plan,
        data_dir=data_dir,
        delete_history=delete_history,
        delete_bond_registry=delete_bond_registry,
    )
    logger.info("Deleted a wallet file")
    return WalletDeletionResult(
        removed_files=removed,
        neutrino_watches_removed=watches,
        history_entries=history_entries,
        bond_entries=bond_entries,
    )
