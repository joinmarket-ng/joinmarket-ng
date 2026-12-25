"""Durable cursor state for incremental on-chain history reconstruction."""

from __future__ import annotations

import os
import secrets
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Literal

from jmcore.secure_files import atomic_write_private, read_private_file
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from jmwallet.backends.base import BlockchainBackend

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX platforms
    fcntl = None  # type: ignore[assignment]


class ReconstructionCheckpoint(BaseModel):
    """A completed reconstruction baseline and its backend cursor."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = 1
    wallet_fingerprint: str
    network: str
    backend_id: str
    cursor: str | None = None
    regular_branch_ends: dict[str, int] = Field(default_factory=dict)
    scanned_address_hashes: set[str] = Field(default_factory=set)


def _backend_id(backend: BlockchainBackend) -> str:
    state_id = getattr(backend, "get_history_state_id", None)
    if callable(state_id):
        return str(state_id())
    backend_type = type(backend)
    return f"{backend_type.__module__}.{backend_type.__qualname__}"


def _checkpoint_path(data_dir: Path, wallet_fingerprint: str) -> Path:
    safe_fingerprint = wallet_fingerprint.strip().lower()
    if not safe_fingerprint or any(c not in "0123456789abcdef" for c in safe_fingerprint):
        raise ValueError("wallet fingerprint must contain only hexadecimal characters")
    return data_dir / "state" / f"history_reconstruction_{safe_fingerprint}.json"


class WalletScanFloor(BaseModel):
    """Lowest block height a completed explicit rescan has covered for a wallet."""

    model_config = ConfigDict(frozen=True)

    version: int = 1
    wallet_fingerprint: str
    network: str
    height: int = Field(ge=0)


def _scan_floor_path(data_dir: Path, wallet_fingerprint: str) -> Path:
    # Reuse the checkpoint path's fingerprint validation.
    checkpoint = _checkpoint_path(data_dir, wallet_fingerprint)
    return checkpoint.with_name(
        checkpoint.name.replace("history_reconstruction_", "scan_floor_", 1)
    )


def load_wallet_scan_floor(data_dir: Path, *, wallet_fingerprint: str, network: str) -> int | None:
    """Return the persisted scan floor, or None when absent or untrusted.

    Never deletes the file: an unreadable floor only means the default start
    height applies until the next completed explicit rescan overwrites it.
    """
    try:
        path = _scan_floor_path(data_dir, wallet_fingerprint)
    except ValueError as exc:
        logger.warning(f"Ignoring wallet scan floor: {exc}")
        return None
    if not path.exists():
        return None
    try:
        floor = WalletScanFloor.model_validate_json(read_private_file(path))
    except (OSError, ValidationError, ValueError) as exc:
        logger.warning("Ignoring invalid wallet scan floor")
        logger.bind(sensitive=True).warning(f"Ignoring invalid wallet scan floor {path}: {exc}")
        return None
    if (
        floor.version != 1
        or floor.wallet_fingerprint != wallet_fingerprint
        or floor.network != network
    ):
        logger.warning("Ignoring mismatched wallet scan floor")
        logger.bind(sensitive=True).warning(f"Ignoring mismatched wallet scan floor {path}")
        return None
    return floor.height


def lower_wallet_scan_floor(
    data_dir: Path, *, wallet_fingerprint: str, network: str, height: int
) -> int:
    """Persist min(existing valid floor, height) and return the stored floor."""
    path = _scan_floor_path(data_dir, wallet_fingerprint)
    existing = load_wallet_scan_floor(
        data_dir, wallet_fingerprint=wallet_fingerprint, network=network
    )
    stored = height if existing is None else min(existing, height)
    floor = WalletScanFloor(wallet_fingerprint=wallet_fingerprint, network=network, height=stored)
    atomic_write_private(path, floor.model_dump_json(indent=2).encode("utf-8") + b"\n")
    return stored


class PendingScan(BaseModel):
    """A Bitcoin Core history scan that is not yet known to have finished.

    Every field is required, so that an incomplete record is never taken as a
    reason to scan.
    """

    model_config = ConfigDict(frozen=True, strict=True, allow_inf_nan=False)

    version: Literal[1]
    # Tells this record from one that another process wrote in the meantime.
    record_id: str
    wallet_fingerprint: str
    network: str
    backend_id: str
    start_height: int = Field(ge=0)
    # Unix time from which the scan ran without a known interruption, or None
    # while Core has not confirmed that it started.
    started_at: float | None
    # Automatic restarts so far, to stop a scan that never gets confirmed.
    resumes: int = Field(ge=0)

    def updated(self, *, started_at: float | None, resumes: int) -> PendingScan:
        return self.model_copy(
            update={
                "record_id": secrets.token_hex(8),
                "started_at": started_at,
                "resumes": resumes,
            }
        )


def new_pending_scan(
    *, wallet_fingerprint: str, network: str, backend: BlockchainBackend, start_height: int
) -> PendingScan:
    return PendingScan(
        version=1,
        record_id=secrets.token_hex(8),
        wallet_fingerprint=wallet_fingerprint,
        network=network,
        backend_id=_backend_id(backend),
        start_height=start_height,
        started_at=None,
        resumes=0,
    )


def _pending_scan_path(data_dir: Path, wallet_fingerprint: str) -> Path:
    checkpoint = _checkpoint_path(data_dir, wallet_fingerprint)
    return checkpoint.with_name(
        checkpoint.name.replace("history_reconstruction_", "pending_scan_", 1)
    )


def _read_pending_scan(path: Path) -> PendingScan | None:
    if not path.exists():
        return None
    try:
        return PendingScan.model_validate_json(read_private_file(path))
    except (OSError, ValidationError, ValueError) as exc:
        logger.warning("Ignoring invalid pending scan record")
        logger.bind(sensitive=True).warning(f"Ignoring invalid pending scan record {path}: {exc}")
        return None


def load_pending_scan(
    data_dir: Path, *, wallet_fingerprint: str, network: str, backend: BlockchainBackend
) -> PendingScan | None:
    """Return the unfinished scan of this wallet, or None when none is recorded.

    None does not prove that history was scanned: wallets set up by older
    versions have no record either.
    """
    scan = _read_pending_scan(_pending_scan_path(data_dir, wallet_fingerprint))
    if scan is None or (
        scan.wallet_fingerprint != wallet_fingerprint
        or scan.network != network
        or scan.backend_id != _backend_id(backend)
    ):
        return None
    return scan


@contextmanager
def _pending_scan_lock(path: Path) -> Iterator[None]:
    if fcntl is None:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path.with_suffix(".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def save_pending_scan(data_dir: Path, scan: PendingScan) -> None:
    """Durably record a new scan before Bitcoin Core is asked to run it."""
    path = _pending_scan_path(data_dir, scan.wallet_fingerprint)
    with _pending_scan_lock(path):
        _write_pending_scan(path, scan)


def replace_pending_scan(data_dir: Path, current: PendingScan, new: PendingScan | None) -> bool:
    """Update or remove a record unless another process changed it since it was read."""
    path = _pending_scan_path(data_dir, current.wallet_fingerprint)
    with _pending_scan_lock(path):
        if _read_pending_scan(path) != current:
            return False
        if new is None:
            path.unlink(missing_ok=True)
        else:
            _write_pending_scan(path, new)
    return True


def _write_pending_scan(path: Path, scan: PendingScan) -> None:
    atomic_write_private(path, scan.model_dump_json(indent=2).encode("utf-8") + b"\n")


def _address_hash(address: str) -> str:
    return sha256(address.strip().lower().encode("ascii")).hexdigest()


def load_reconstruction_checkpoint_strict(
    data_dir: Path, *, wallet_fingerprint: str
) -> ReconstructionCheckpoint | None:
    """Load a checkpoint, raising when an existing file cannot be trusted.

    Deletion uses this when it must know every address previously covered by a
    Neutrino rescan. Unlike incremental reconstruction, it cannot safely ignore
    a corrupt state file because that could leave persisted watch state behind.
    """
    path = _checkpoint_path(data_dir, wallet_fingerprint)
    if not path.exists():
        return None
    try:
        return ReconstructionCheckpoint.model_validate_json(read_private_file(path), strict=True)
    except (OSError, ValidationError, ValueError) as exc:
        raise ValueError(f"Invalid history reconstruction checkpoint {path}: {exc}") from exc


def load_reconstruction_cursor(
    data_dir: Path,
    *,
    wallet_fingerprint: str,
    network: str,
    backend: BlockchainBackend,
) -> str | None:
    """Load a matching completed baseline, falling back safely on any mismatch."""
    try:
        path = _checkpoint_path(data_dir, wallet_fingerprint)
    except ValueError as exc:
        logger.warning(f"Ignoring history reconstruction checkpoint: {exc}")
        return None
    if not path.exists():
        return None

    try:
        checkpoint = ReconstructionCheckpoint.model_validate_json(read_private_file(path))
    except (OSError, ValidationError, ValueError) as exc:
        logger.warning("Ignoring invalid history reconstruction checkpoint")
        logger.bind(sensitive=True).warning(
            f"Ignoring invalid history reconstruction checkpoint {path}: {exc}"
        )
        return None

    if (
        checkpoint.version != 1
        or checkpoint.wallet_fingerprint != wallet_fingerprint
        or checkpoint.network != network
        or checkpoint.backend_id != _backend_id(backend)
    ):
        logger.debug("Ignoring mismatched history reconstruction checkpoint")
        logger.bind(sensitive=True).debug(
            f"Ignoring mismatched history reconstruction checkpoint {path}"
        )
        return None
    return checkpoint.cursor


def has_reconstruction_address_coverage(
    data_dir: Path,
    *,
    wallet_fingerprint: str,
    network: str,
    backend: BlockchainBackend,
    mixdepth_count: int,
    range_end: int,
) -> bool:
    """Return whether a completed baseline covered every initial regular branch."""
    try:
        path = _checkpoint_path(data_dir, wallet_fingerprint)
        checkpoint = ReconstructionCheckpoint.model_validate_json(read_private_file(path))
    except (OSError, ValidationError, ValueError):
        return False
    if (
        checkpoint.version != 1
        or checkpoint.wallet_fingerprint != wallet_fingerprint
        or checkpoint.network != network
        or checkpoint.backend_id != _backend_id(backend)
    ):
        return False
    return all(
        checkpoint.regular_branch_ends.get(f"{mixdepth}:{change}", -1) >= range_end
        for mixdepth in range(mixdepth_count)
        for change in (0, 1)
    )


def load_reconstruction_branch_ends(
    data_dir: Path,
    *,
    wallet_fingerprint: str,
    network: str,
    backend: BlockchainBackend,
) -> dict[str, int]:
    """Return recorded regular branch coverage ends, or {} when absent or mismatched."""
    try:
        path = _checkpoint_path(data_dir, wallet_fingerprint)
        checkpoint = ReconstructionCheckpoint.model_validate_json(read_private_file(path))
    except (OSError, ValidationError, ValueError):
        return {}
    if (
        checkpoint.version != 1
        or checkpoint.wallet_fingerprint != wallet_fingerprint
        or checkpoint.network != network
        or checkpoint.backend_id != _backend_id(backend)
    ):
        return {}
    return dict(checkpoint.regular_branch_ends)


def has_reconstruction_branch_coverage(
    data_dir: Path,
    *,
    wallet_fingerprint: str,
    network: str,
    backend: BlockchainBackend,
    mixdepth: int,
    change: int,
    range_end: int,
) -> bool:
    """Return whether one regular branch was historically scanned through an index."""
    try:
        path = _checkpoint_path(data_dir, wallet_fingerprint)
        checkpoint = ReconstructionCheckpoint.model_validate_json(read_private_file(path))
    except (OSError, ValidationError, ValueError):
        return False
    return (
        checkpoint.version == 1
        and checkpoint.wallet_fingerprint == wallet_fingerprint
        and checkpoint.network == network
        and checkpoint.backend_id == _backend_id(backend)
        and checkpoint.regular_branch_ends.get(f"{mixdepth}:{change}", -1) >= range_end
    )


def save_reconstruction_cursor(
    data_dir: Path,
    *,
    wallet_fingerprint: str,
    network: str,
    backend: BlockchainBackend,
    cursor: str,
    address_paths: Mapping[str, tuple[int, int, int]] | None = None,
) -> None:
    """Atomically persist a cursor after all corresponding rows are durable."""
    if not cursor:
        return
    regular_branch_ends: dict[str, int] = {}
    for mixdepth, change, index in (address_paths or {}).values():
        if change not in (0, 1):
            continue
        key = f"{mixdepth}:{change}"
        regular_branch_ends[key] = max(regular_branch_ends.get(key, -1), index)
    existing_coverage: dict[str, int] = {}
    existing_address_hashes: set[str] = set()
    try:
        existing = ReconstructionCheckpoint.model_validate_json(
            read_private_file(_checkpoint_path(data_dir, wallet_fingerprint))
        )
        if (
            existing.wallet_fingerprint == wallet_fingerprint
            and existing.network == network
            and existing.backend_id == _backend_id(backend)
        ):
            existing_coverage = existing.regular_branch_ends
            existing_address_hashes = existing.scanned_address_hashes
    except (OSError, ValidationError, ValueError):
        pass
    for key, index in existing_coverage.items():
        regular_branch_ends[key] = max(regular_branch_ends.get(key, -1), index)
    checkpoint = ReconstructionCheckpoint(
        wallet_fingerprint=wallet_fingerprint,
        network=network,
        backend_id=_backend_id(backend),
        cursor=cursor,
        regular_branch_ends=regular_branch_ends,
        scanned_address_hashes=existing_address_hashes,
    )
    path = _checkpoint_path(data_dir, wallet_fingerprint)
    atomic_write_private(path, checkpoint.model_dump_json(indent=2).encode("utf-8") + b"\n")


def record_reconstruction_address_coverage(
    data_dir: Path,
    *,
    wallet_fingerprint: str,
    network: str,
    backend: BlockchainBackend,
    branch_ends: Mapping[str, int],
) -> None:
    """Persist regular branches that completed historical scanning."""
    path = _checkpoint_path(data_dir, wallet_fingerprint)
    cursor: str | None = None
    regular_branch_ends: dict[str, int] = {}
    scanned_address_hashes: set[str] = set()
    try:
        existing = ReconstructionCheckpoint.model_validate_json(read_private_file(path))
        if (
            existing.wallet_fingerprint == wallet_fingerprint
            and existing.network == network
            and existing.backend_id == _backend_id(backend)
        ):
            cursor = existing.cursor
            regular_branch_ends.update(existing.regular_branch_ends)
            scanned_address_hashes.update(existing.scanned_address_hashes)
    except (OSError, ValidationError, ValueError):
        pass
    for key, index in branch_ends.items():
        regular_branch_ends[key] = max(regular_branch_ends.get(key, -1), index)
    checkpoint = ReconstructionCheckpoint(
        wallet_fingerprint=wallet_fingerprint,
        network=network,
        backend_id=_backend_id(backend),
        cursor=cursor,
        regular_branch_ends=regular_branch_ends,
        scanned_address_hashes=scanned_address_hashes,
    )
    atomic_write_private(path, checkpoint.model_dump_json(indent=2).encode("utf-8") + b"\n")


def get_uncovered_reconstruction_addresses(
    data_dir: Path,
    *,
    wallet_fingerprint: str,
    network: str,
    backend: BlockchainBackend,
    addresses: Iterable[str],
) -> list[str]:
    """Return explicit addresses without durable historical-scan coverage."""
    unique_addresses = list(dict.fromkeys(address.strip().lower() for address in addresses))
    try:
        checkpoint = ReconstructionCheckpoint.model_validate_json(
            read_private_file(_checkpoint_path(data_dir, wallet_fingerprint))
        )
    except (OSError, ValidationError, ValueError):
        return unique_addresses
    if (
        checkpoint.version != 1
        or checkpoint.wallet_fingerprint != wallet_fingerprint
        or checkpoint.network != network
        or checkpoint.backend_id != _backend_id(backend)
    ):
        return unique_addresses
    return [
        address
        for address in unique_addresses
        if _address_hash(address) not in checkpoint.scanned_address_hashes
    ]


def record_reconstruction_explicit_address_coverage(
    data_dir: Path,
    *,
    wallet_fingerprint: str,
    network: str,
    backend: BlockchainBackend,
    addresses: Iterable[str],
) -> None:
    """Persist explicit addresses that completed historical scanning."""
    path = _checkpoint_path(data_dir, wallet_fingerprint)
    cursor: str | None = None
    regular_branch_ends: dict[str, int] = {}
    scanned_address_hashes: set[str] = set()
    try:
        existing = ReconstructionCheckpoint.model_validate_json(read_private_file(path))
        if (
            existing.wallet_fingerprint == wallet_fingerprint
            and existing.network == network
            and existing.backend_id == _backend_id(backend)
        ):
            cursor = existing.cursor
            regular_branch_ends.update(existing.regular_branch_ends)
            scanned_address_hashes.update(existing.scanned_address_hashes)
    except (OSError, ValidationError, ValueError):
        pass
    scanned_address_hashes.update(_address_hash(address) for address in addresses)
    checkpoint = ReconstructionCheckpoint(
        wallet_fingerprint=wallet_fingerprint,
        network=network,
        backend_id=_backend_id(backend),
        cursor=cursor,
        regular_branch_ends=regular_branch_ends,
        scanned_address_hashes=scanned_address_hashes,
    )
    atomic_write_private(path, checkpoint.model_dump_json(indent=2).encode("utf-8") + b"\n")


def clear_reconstruction_cursor(data_dir: Path, *, wallet_fingerprint: str) -> None:
    """Invalidate incremental state before rebuilding or widening coverage."""
    path: Path | None = None
    try:
        path = _checkpoint_path(data_dir, wallet_fingerprint)
        if not path.exists():
            return
        checkpoint = ReconstructionCheckpoint.model_validate_json(read_private_file(path))
        checkpoint = checkpoint.model_copy(update={"cursor": None})
        atomic_write_private(path, checkpoint.model_dump_json(indent=2).encode("utf-8") + b"\n")
    except (OSError, ValidationError, ValueError) as exc:
        try:
            if path is not None:
                path.unlink(missing_ok=True)
        except OSError:
            pass
        logger.warning("Could not clear history reconstruction checkpoint")
        logger.bind(sensitive=True).warning(
            f"Could not clear history reconstruction checkpoint: {exc}"
        )
