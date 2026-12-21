"""Wallet operations bridge.

Thin adapter layer between the HTTP API and our ``jmwallet.WalletService``.
These functions handle wallet creation, opening, and recovery, returning
the initialised WalletService instances that the daemon state holds.

The actual wallet implementation lives in the ``jmwallet`` package; this
module only wires things together in the way the HTTP daemon needs.
"""

from __future__ import annotations

import asyncio
import base64
import fcntl
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, ParamSpec, TypeVar

from loguru import logger

from jmcore.crypto import validate_bip39_checksum
from jmcore.secure_files import atomic_write_private, ensure_private_directory, read_private_file

if TYPE_CHECKING:
    from jmcore.settings import WalletSettings


P = ParamSpec("P")
T = TypeVar("T")


async def _run_wallet_file_operation(
    operation: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs
) -> T:
    """Run blocking wallet-file work without releasing lifecycle ownership early."""
    worker_task = asyncio.create_task(asyncio.to_thread(operation, *args, **kwargs))
    cancelled = False

    while not worker_task.done():
        try:
            await asyncio.shield(worker_task)
        except asyncio.CancelledError:
            cancelled = True
        except BaseException:
            break

    try:
        result = worker_task.result()
    except BaseException:
        if cancelled:
            raise asyncio.CancelledError from None
        raise

    if cancelled:
        raise asyncio.CancelledError
    return result


def _is_descriptor_backend(backend: Any) -> bool:
    """Return True if *backend* supports descriptor wallet operations."""
    from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend

    return isinstance(backend, DescriptorWalletBackend)


def _get_network() -> str:
    """Return the configured wallet address network (e.g. ``"regtest"``).

    Uses ``network_config.bitcoin_network`` when set, otherwise falls back to
    ``network_config.network``. This allows protocol network (directory
    handshakes) to differ from Bitcoin address network in regtest-compatible
    mixed deployments.
    """
    from jmcore.settings import get_settings

    network_config = get_settings().network_config
    if network_config.bitcoin_network is not None:
        return network_config.bitcoin_network.value
    return network_config.network.value


def _get_wallet_settings() -> WalletSettings:
    """Return the settings used to construct and initialize wallet services."""
    from jmcore.settings import get_settings

    return get_settings().wallet


@contextmanager
def _wallet_file_lock(wallet_path: Path) -> Iterator[None]:
    """Serialize operations that write wallet files across daemon processes."""
    ensure_private_directory(wallet_path.parent)
    lock_path = wallet_path.parent / ".wallet-operation.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise FileExistsError(f"Wallet operation already in progress: {wallet_path}") from exc
        yield
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


@contextmanager
def _reserve_wallet_path(wallet_path: Path) -> Iterator[None]:
    """Reserve the daemon's single-wallet create/recovery lifecycle."""
    with _wallet_file_lock(wallet_path):
        if wallet_path.exists():
            raise FileExistsError(f"Wallet file already exists: {wallet_path}")
        yield


async def create_wallet(
    *,
    wallet_path: Path,
    password: str,
    wallet_type: str,
    data_dir: Path,
    bip39_passphrase: str = "",
) -> tuple[Any, str]:
    """Create a new wallet and return ``(wallet_service, seedphrase)``.

    Args:
        wallet_path: Full path for the new .jmdat wallet file.
        password: Encryption password.
        wallet_type: One of ``"sw"``, ``"sw-legacy"``, ``"sw-fb"``.
        data_dir: Application data directory.

    Returns:
        Tuple of (WalletService, seed_phrase_string).

    Raises:
        FileExistsError: If the wallet file already exists.
        ValueError: If the wallet type is invalid.
    """
    if wallet_path.exists():
        raise FileExistsError(f"Wallet file already exists: {wallet_path}")

    valid_types = {"sw", "sw-legacy", "sw-fb"}
    if wallet_type not in valid_types:
        msg = f"Invalid wallet type: {wallet_type}. Must be one of {valid_types}"
        raise ValueError(msg)

    from jmwallet.commitment_history import (
        initialize_commitment_history_for_new_wallet,
        is_first_wallet_in_data_dir,
    )
    from jmwallet.mnemonic import generate_wallet_mnemonic
    from jmwallet.wallet.service import WalletService
    from jmwalletd._backend import get_backend

    with _reserve_wallet_path(wallet_path):
        first_wallet = is_first_wallet_in_data_dir(data_dir, wallet_path)
        seedphrase = generate_wallet_mnemonic(strength=128)

        backend = await get_backend(
            data_dir=data_dir,
            mnemonic=seedphrase,
            network=_get_network(),
            passphrase=bip39_passphrase,
        )

        # Record current block height as the wallet birthday. Since this is a
        # brand-new wallet, it cannot have received funds before this point.
        creation_height: int | None = None
        try:
            creation_height = await backend.get_block_height()
            logger.info(f"Recording wallet creation height: {creation_height}")
        except Exception as exc:
            logger.warning(f"Could not fetch block height for wallet birthday: {exc}")

        wallet_settings = _get_wallet_settings()
        ws = WalletService(
            mnemonic=seedphrase,
            passphrase=bip39_passphrase,
            backend=backend,
            data_dir=data_dir,
            network=_get_network(),
            mixdepth_count=wallet_settings.mixdepth_count,
            gap_limit=wallet_settings.gap_limit,
            scan_range=wallet_settings.scan_range,
            max_sats_freeze_reuse=wallet_settings.max_sats_freeze_reuse,
            reconstruct_history=wallet_settings.reconstruct_history,
        )

        # Ensure the watch-only descriptor wallet is loaded in Bitcoin Core
        # and import HD descriptors. No rescan is needed for a new wallet.
        if _is_descriptor_backend(backend):
            await ws.setup_descriptor_wallet(rescan=False)

        # Initial sync to populate caches.
        await ws.sync()

        await _run_wallet_file_operation(
            _save_wallet_file,
            wallet_path=wallet_path,
            mnemonic=seedphrase,
            password=password,
            wallet_type=wallet_type,
            creation_height=creation_height,
            bip39_passphrase=bip39_passphrase,
        )
        initialize_commitment_history_for_new_wallet(
            data_dir,
            mnemonic=seedphrase,
            wallet_file=wallet_path,
            first_wallet=first_wallet,
        )

    logger.info("Created wallet")
    logger.bind(sensitive=True).info("Created wallet: {}", wallet_path.name)
    return ws, seedphrase


async def recover_wallet(
    *,
    wallet_path: Path,
    password: str,
    wallet_type: str,
    seedphrase: str,
    data_dir: Path,
    scan_range: int | None = None,
    bip39_passphrase: str = "",
) -> Any:
    """Recover a wallet from a BIP39 seed phrase.

    Returns:
        WalletService instance.

    Raises:
        FileExistsError: If the wallet file already exists.
        ValueError: If the seed phrase or wallet type is invalid.
    """
    if wallet_path.exists():
        raise FileExistsError(f"Wallet file already exists: {wallet_path}")

    if not validate_bip39_checksum(seedphrase):
        msg = "Invalid BIP39 mnemonic seed phrase."
        raise ValueError(msg)

    valid_types = {"sw", "sw-legacy", "sw-fb"}
    if wallet_type not in valid_types:
        msg = f"Invalid wallet type: {wallet_type}. Must be one of {valid_types}"
        raise ValueError(msg)

    with _reserve_wallet_path(wallet_path):
        return await _recover_reserved_wallet(
            wallet_path=wallet_path,
            password=password,
            wallet_type=wallet_type,
            seedphrase=seedphrase,
            data_dir=data_dir,
            scan_range=scan_range,
            bip39_passphrase=bip39_passphrase,
        )


async def _recover_reserved_wallet(
    *,
    wallet_path: Path,
    password: str,
    wallet_type: str,
    seedphrase: str,
    data_dir: Path,
    scan_range: int | None,
    bip39_passphrase: str = "",
) -> Any:
    """Recover a wallet while the caller owns its exclusive path reservation."""
    from jmwallet.wallet.service import WalletService
    from jmwalletd._backend import get_backend

    backend = await get_backend(
        data_dir=data_dir,
        mnemonic=seedphrase,
        network=_get_network(),
        passphrase=bip39_passphrase,
    )

    wallet_settings = _get_wallet_settings()
    # ``scan_range`` can only widen coverage. Clients built around the legacy
    # gaplimit semantics (JAM) send small values like 6; honoring those
    # verbatim would shrink descriptor coverage below the configured default
    # and hide funds.
    effective_scan_range = wallet_settings.scan_range
    if scan_range is not None:
        effective_scan_range = max(scan_range, wallet_settings.scan_range)
    ws = WalletService(
        mnemonic=seedphrase,
        passphrase=bip39_passphrase,
        backend=backend,
        data_dir=data_dir,
        network=_get_network(),
        mixdepth_count=wallet_settings.mixdepth_count,
        gap_limit=wallet_settings.gap_limit,
        scan_range=effective_scan_range,
        max_sats_freeze_reuse=wallet_settings.max_sats_freeze_reuse,
        reconstruct_history=wallet_settings.reconstruct_history,
    )

    try:
        # Ensure the watch-only descriptor wallet is loaded in Bitcoin Core
        # and import HD descriptors so sync can find existing UTXOs.
        # Skipped for non-descriptor backends (e.g. neutrino).
        if _is_descriptor_backend(backend):
            await ws.setup_descriptor_wallet(
                include_all_fidelity_bonds=wallet_type == "sw-fb",
                rescan_existing=True,
                smart_scan=wallet_settings.smart_scan,
                background_full_rescan=wallet_settings.background_full_rescan,
            )

        # Bond-aware sync so any fidelity bonds recorded in the per-wallet
        # registry are imported and their UTXOs scanned (otherwise recovered
        # bonds would be invisible in /utxos and /display).
        await ws.sync_with_registered_bonds()

        # Light-client backends (neutrino) do not discover fidelity bonds here:
        # scanning the 960 timelock candidates back to the bond epoch can take
        # far longer than a request. The explicit rescan clients send after
        # import (``rescanblockchain/{height}``) scans them together with the
        # regular addresses from the user's chosen height.

        # Do not leave a wallet file behind when descriptor setup or initial
        # synchronization fails. The same recovery request must be retryable.
        await _run_wallet_file_operation(
            _save_wallet_file,
            wallet_path=wallet_path,
            mnemonic=seedphrase,
            password=password,
            wallet_type=wallet_type,
            bip39_passphrase=bip39_passphrase,
        )
    except Exception:
        wallet_path.unlink(missing_ok=True)
        raise

    logger.info("Recovered wallet")
    logger.bind(sensitive=True).info("Recovered wallet: {}", wallet_path.name)
    return ws


async def open_wallet_with_mnemonic(
    *,
    wallet_path: Path,
    password: str,
    data_dir: Path,
    sync_on_open: bool = True,
    bip39_passphrase: str = "",
) -> tuple[Any, str]:
    """Open (unlock) an existing wallet file and return mnemonic.

    Returns:
        Tuple of (WalletService, seedphrase).

    Raises:
        FileNotFoundError: If the wallet file doesn't exist.
        ValueError: If the password is wrong.
    """
    from jmwallet.wallet.service import WalletService
    from jmwalletd._backend import get_backend

    if not wallet_path.exists():
        raise FileNotFoundError(f"Wallet file not found: {wallet_path}")

    seedphrase, creation_height = await _run_wallet_file_operation(
        _load_wallet_file,
        wallet_path=wallet_path,
        password=password,
        **({"bip39_passphrase": bip39_passphrase} if bip39_passphrase else {}),
    )

    # Legacy or manually migrated wallet data may contain a phrase with an
    # invalid BIP39 checksum. Such a phrase still derives a wallet and may
    # already hold funds, so keep it accessible but report the problem at
    # ERROR so warning-filtering log configurations cannot hide it.
    if not validate_bip39_checksum(seedphrase):
        logger.error(
            "Wallet {} contains a mnemonic with an INVALID BIP39 checksum. "
            "This usually means a word is misspelled, missing, or in the wrong "
            "order, and the derived wallet is NOT the one the words were "
            "intended to encode. Do not deposit funds until the seed phrase "
            "has been verified.",
            wallet_path.name,
        )

    backend = await get_backend(
        data_dir=data_dir,
        mnemonic=seedphrase,
        network=_get_network(),
        passphrase=bip39_passphrase,
    )

    # Propagate wallet creation height hint to the backend.  Passing None
    # clears any stale hint from a previously opened wallet when backend
    # instances are reused.
    backend.set_wallet_creation_height(creation_height)

    wallet_settings = _get_wallet_settings()
    ws = WalletService(
        mnemonic=seedphrase,
        passphrase=bip39_passphrase,
        backend=backend,
        data_dir=data_dir,
        network=_get_network(),
        mixdepth_count=wallet_settings.mixdepth_count,
        gap_limit=wallet_settings.gap_limit,
        scan_range=wallet_settings.scan_range,
        max_sats_freeze_reuse=wallet_settings.max_sats_freeze_reuse,
        reconstruct_history=wallet_settings.reconstruct_history,
    )

    # Ensure the watch-only descriptor wallet is loaded in Bitcoin Core
    # and import HD descriptors.  Idempotent — skips if already set up.
    # Skipped for non-descriptor backends (e.g. neutrino).
    if _is_descriptor_backend(backend):
        await ws.setup_descriptor_wallet(
            smart_scan=wallet_settings.smart_scan,
            background_full_rescan=wallet_settings.background_full_rescan,
        )

    if sync_on_open:
        # Bond-aware sync so funded fidelity bonds from the registry are
        # imported and surfaced in /utxos and /display.
        await ws.sync_with_registered_bonds()

    logger.info("Opened wallet")
    logger.bind(sensitive=True).info("Opened wallet: {}", wallet_path.name)
    return ws, seedphrase


async def verify_wallet_password(
    *, wallet_path: Path, password: str, bip39_passphrase: str = ""
) -> None:
    """Verify a wallet password without initializing a backend service.

    This lets a cross-wallet unlock authenticate its target before it tears
    down the currently active backend and its associated daemon state.
    """
    if not wallet_path.exists():
        raise FileNotFoundError(f"Wallet file not found: {wallet_path}")
    await _run_wallet_file_operation(
        _load_wallet_file,
        wallet_path=wallet_path,
        password=password,
        **({"bip39_passphrase": bip39_passphrase} if bip39_passphrase else {}),
    )


async def change_wallet_password(
    *, wallet_path: Path, password: str, new_password: str, on_replaced: Callable[[], None]
) -> None:
    """Re-encrypt a wallet file with a new password.

    ``on_replaced`` runs in the worker thread as soon as the file holds the new
    password, so a caller that remembers the password stays in step with the file
    even when the call is cancelled (cancellation only surfaces after the worker
    has finished).

    Raises:
        FileNotFoundError: If the wallet file doesn't exist.
        FileExistsError: If another wallet operation is in progress.
        ValueError: If the current password is wrong or the file is corrupted.
    """

    def reencrypt_and_notify() -> None:
        _reencrypt_wallet_file(
            wallet_path=wallet_path, password=password, new_password=new_password
        )
        on_replaced()

    await _run_wallet_file_operation(reencrypt_and_notify)


async def open_wallet(
    *,
    wallet_path: Path,
    password: str,
    data_dir: Path,
    sync_on_open: bool = True,
    bip39_passphrase: str = "",
) -> Any:
    """Open (unlock) an existing wallet file.

    Returns:
        WalletService instance.

    Raises:
        FileNotFoundError: If the wallet file doesn't exist.
        ValueError: If the password is wrong.
    """
    ws, _ = await open_wallet_with_mnemonic(
        wallet_path=wallet_path,
        password=password,
        data_dir=data_dir,
        sync_on_open=sync_on_open,
        bip39_passphrase=bip39_passphrase,
    )
    return ws


def _save_wallet_file(
    *,
    wallet_path: Path,
    mnemonic: str,
    password: str,
    wallet_type: str,
    creation_height: int | None = None,
    bip39_passphrase: str | None = None,
) -> None:
    """Persist an encrypted wallet file.

    Uses Fernet symmetric encryption (AES-128-CBC + HMAC-SHA256, from the
    ``cryptography`` library) with a key derived from the password via
    Argon2id. Argon2id is memory-hard and significantly more resistant to
    offline GPU/ASIC cracking than the legacy PBKDF2-HMAC-SHA256 format.

    The on-disk layout is:

    ``[ magic 'JMNG' 4B ][ ver 1B ][ kdf_id 1B ][ m_cost u32 BE ]``
    ``[ t_cost u32 BE ][ p_cost u8 ][ salt 16B ][ Fernet token ... ]``

    Older PBKDF2 wallet files (which have no magic and start with a raw
    16-byte salt) are still readable via :func:`_load_wallet_file`. New
    saves always use the Argon2id format.
    """
    import json

    wallet_data_dict: dict[str, Any] = {
        "mnemonic": mnemonic,
        "wallet_type": wallet_type,
    }
    if creation_height is not None:
        wallet_data_dict["creation_height"] = creation_height
    if bip39_passphrase is not None:
        from jmcore.wallet_metadata import WalletIdentity
        from jmwallet.backends.descriptor_wallet import get_mnemonic_fingerprint

        wallet_data_dict["identity_version"] = 1
        wallet_data_dict["wallet_identity"] = WalletIdentity(
            fingerprint=get_mnemonic_fingerprint(mnemonic, bip39_passphrase),
            bip39="required" if bip39_passphrase else "none",
        ).model_dump()

    _write_encrypted_wallet_data(
        wallet_path=wallet_path,
        wallet_data=json.dumps(wallet_data_dict).encode(),
        password=password,
        version=2 if bip39_passphrase else 1,
    )


def _write_encrypted_wallet_data(
    *, wallet_path: Path, wallet_data: bytes, password: str, version: int
) -> None:
    """Encrypt serialized wallet data with a fresh salt and replace the file atomically."""
    from cryptography.fernet import Fernet

    salt = os.urandom(_SALT_LEN)
    key = base64.urlsafe_b64encode(
        _derive_key_argon2id(
            password=password,
            salt=salt,
            memory_cost=_ARGON2ID_MEMORY_COST,
            time_cost=_ARGON2ID_TIME_COST,
            parallelism=_ARGON2ID_PARALLELISM,
        )
    )
    encrypted = Fernet(key).encrypt(wallet_data)

    header = _pack_argon2id_header(
        memory_cost=_ARGON2ID_MEMORY_COST,
        time_cost=_ARGON2ID_TIME_COST,
        parallelism=_ARGON2ID_PARALLELISM,
        salt=salt,
        version=version,
    )

    ensure_private_directory(wallet_path.parent)
    atomic_write_private(wallet_path, header + encrypted)

    logger.debug("Saved wallet file (argon2id)")
    logger.bind(sensitive=True).debug("Saved wallet file (argon2id): {}", wallet_path)


def _decrypt_wallet_file(raw: bytes, *, password: str) -> bytes:
    """Return the decrypted wallet data of either on-disk format."""
    from cryptography.fernet import Fernet, InvalidToken

    if raw.startswith(_WALLET_MAGIC):
        key, encrypted = _derive_key_from_header(raw, password=password)
    else:
        key, encrypted = _derive_key_legacy_pbkdf2(raw, password=password)

    try:
        return Fernet(base64.urlsafe_b64encode(key)).decrypt(encrypted)
    except InvalidToken as exc:
        raise ValueError("Wrong password or corrupted wallet file.") from exc


def _reencrypt_wallet_file(*, wallet_path: Path, password: str, new_password: str) -> None:
    """Replace the password of a wallet file, upgrading legacy files to Argon2id.

    The decrypted data is written back unchanged. This keeps fields that
    :func:`_load_wallet_file` does not return, and leaves an unconfirmed BIP39
    identity unconfirmed instead of binding it to a guess.

    Returns normally whenever the file was replaced, including when a directory
    sync error left its durability unconfirmed.
    """
    if not wallet_path.exists():
        raise FileNotFoundError(f"Wallet file not found: {wallet_path}")
    with _wallet_file_lock(wallet_path):
        raw = read_private_file(wallet_path)
        wallet_data = _decrypt_wallet_file(raw, password=password)
        try:
            _write_encrypted_wallet_data(
                wallet_path=wallet_path,
                wallet_data=wallet_data,
                password=new_password,
                version=raw[4] if raw.startswith(_WALLET_MAGIC) else _WALLET_FORMAT_VERSION,
            )
        except OSError:
            if read_private_file(wallet_path) == raw:
                raise
            logger.warning("Replaced the wallet file, but could not confirm that it is durable")


def _load_wallet_file(
    *, wallet_path: Path, password: str, bip39_passphrase: str = ""
) -> tuple[str, int | None]:
    """Load and decrypt a wallet file, returning the mnemonic and creation height.

    Auto-detects the on-disk format:

    - New format: ``JMNG`` magic + version + KDF parameters + salt + ciphertext,
      decrypted with Argon2id.
    - Legacy format: 16-byte salt + Fernet ciphertext, decrypted with PBKDF2.
      Kept for backward compatibility with wallet files written before
      the Argon2id migration. The file is *not* silently re-encrypted on
      load; a password change upgrades it (:func:`change_wallet_password`).

    Returns:
        Tuple of (mnemonic, creation_height).  ``creation_height`` is ``None``
        for wallet files created before that feature was added.

    Raises:
        ValueError: If the password is incorrect or the file is corrupted.
    """
    import json

    raw = read_private_file(wallet_path)
    data = json.loads(_decrypt_wallet_file(raw, password=password))
    mnemonic: str = data["mnemonic"]
    requires_identity = raw.startswith(_WALLET_MAGIC) and raw[4] == 2
    if requires_identity or "identity_version" in data or "wallet_identity" in data:
        from jmcore.wallet_metadata import WalletIdentity
        from jmwallet.backends.descriptor_wallet import get_mnemonic_fingerprint

        if type(data.get("identity_version")) is not int or data["identity_version"] != 1:
            raise ValueError("Unsupported wallet identity version; use compatible software")
        identity = WalletIdentity.model_validate(data.get("wallet_identity"))
        if requires_identity and identity.bip39 != "required":
            raise ValueError("Version 2 wallet requires complete passphrase identity metadata")
        if get_mnemonic_fingerprint(mnemonic, bip39_passphrase) != identity.fingerprint or (
            identity.bip39 == "required" and not bip39_passphrase
        ):
            raise ValueError("BIP39 passphrase does not match the saved wallet identity")
    else:
        logger.warning(
            "Legacy daemon wallet identity is unconfirmed; no migration or rescan is scheduled. "
            "Supply the intended bip39_passphrase when unlocking "
            "and verify the wallet fingerprint. "
            "A mnemonic recovery can create a separately named identity-bound container."
        )

    raw_creation_height = data.get("creation_height")
    creation_height: int | None
    if isinstance(raw_creation_height, int) and not isinstance(raw_creation_height, bool):
        creation_height = raw_creation_height if raw_creation_height >= 0 else None
    else:
        creation_height = None

    return mnemonic, creation_height


# ---------------------------------------------------------------------------
# Wallet file encryption format helpers
# ---------------------------------------------------------------------------

# Magic prefix marking a versioned wallet file. Legacy PBKDF2 files have no
# magic and start with a raw 16-byte random salt; that prefix can never
# coincide with this ASCII tag.
_WALLET_MAGIC = b"JMNG"
_WALLET_FORMAT_VERSION = 1
_KDF_ID_ARGON2ID = 1

_SALT_LEN = 16
_KEY_LEN = 32

# OWASP 2024 baseline for Argon2id (interactive-resistant settings tuned for
# file decryption rather than per-request login): m=19 MiB, t=2, p=1.
# Parameters are stored in the header so they can be raised later without
# breaking older files.
_ARGON2ID_MEMORY_COST = 19_456  # KiB (~19 MiB)
_ARGON2ID_TIME_COST = 2
_ARGON2ID_PARALLELISM = 1

# Wallet-file headers are attacker-controlled input. Keep enough room for
# compatible parameter upgrades while bounding the memory, CPU, and threading
# work that a malformed file can request before password verification fails.
_ARGON2ID_MIN_MEMORY_COST = 8 * 1024  # KiB
_ARGON2ID_MAX_MEMORY_COST = 256 * 1024  # KiB
_ARGON2ID_MIN_TIME_COST = 1
_ARGON2ID_MAX_TIME_COST = 10
_ARGON2ID_MIN_PARALLELISM = 1
_ARGON2ID_MAX_PARALLELISM = 4
_ARGON2ID_MAX_COMBINED_WORK = 1_048_576  # KiB-rounds across lanes

# Legacy PBKDF2 parameters. Kept fixed; we only need to *read* these files.
_LEGACY_PBKDF2_ITERATIONS = 600_000


def _derive_key_argon2id(
    *,
    password: str,
    salt: bytes,
    memory_cost: int,
    time_cost: int,
    parallelism: int,
) -> bytes:
    """Derive a 32-byte key from *password* using Argon2id."""
    from argon2.low_level import Type, hash_secret_raw

    return hash_secret_raw(
        secret=password.encode(),
        salt=salt,
        time_cost=time_cost,
        memory_cost=memory_cost,
        parallelism=parallelism,
        hash_len=_KEY_LEN,
        type=Type.ID,
    )


def _validate_argon2id_parameters(*, memory_cost: int, time_cost: int, parallelism: int) -> None:
    """Reject unsupported Argon2id header parameters before deriving a key."""
    if not _ARGON2ID_MIN_MEMORY_COST <= memory_cost <= _ARGON2ID_MAX_MEMORY_COST:
        raise ValueError("Unsupported Argon2id memory cost in wallet file.")
    if not _ARGON2ID_MIN_TIME_COST <= time_cost <= _ARGON2ID_MAX_TIME_COST:
        raise ValueError("Unsupported Argon2id time cost in wallet file.")
    if not _ARGON2ID_MIN_PARALLELISM <= parallelism <= _ARGON2ID_MAX_PARALLELISM:
        raise ValueError("Unsupported Argon2id parallelism in wallet file.")
    if memory_cost < 8 * parallelism:
        raise ValueError("Unsupported Argon2id memory cost for parallelism in wallet file.")
    if memory_cost * time_cost * parallelism > _ARGON2ID_MAX_COMBINED_WORK:
        raise ValueError("Unsupported Argon2id combined work in wallet file.")


def _pack_argon2id_header(
    *,
    memory_cost: int,
    time_cost: int,
    parallelism: int,
    salt: bytes,
    version: int = 1,
) -> bytes:
    """Build the binary header for an Argon2id-encrypted wallet file."""
    if len(salt) != _SALT_LEN:
        msg = f"salt must be {_SALT_LEN} bytes, got {len(salt)}"
        raise ValueError(msg)
    return (
        _WALLET_MAGIC
        + bytes([version, _KDF_ID_ARGON2ID])
        + memory_cost.to_bytes(4, "big")
        + time_cost.to_bytes(4, "big")
        + bytes([parallelism])
        + salt
    )


def _derive_key_from_header(raw: bytes, *, password: str) -> tuple[bytes, bytes]:
    """Parse a new-format wallet file header and return ``(key, ciphertext)``."""
    # Layout: magic(4) | version(1) | kdf_id(1) | m_cost(4) | t_cost(4) | p_cost(1) | salt(16)
    header_len = 4 + 1 + 1 + 4 + 4 + 1 + _SALT_LEN
    if len(raw) < header_len:
        raise ValueError("Wallet file is truncated (header too short).")

    version = raw[4]
    kdf_id = raw[5]
    if version not in {_WALLET_FORMAT_VERSION, 2}:
        msg = f"Unsupported wallet file version: {version}"
        raise ValueError(msg)
    if kdf_id != _KDF_ID_ARGON2ID:
        msg = f"Unsupported wallet KDF id: {kdf_id}"
        raise ValueError(msg)

    memory_cost = int.from_bytes(raw[6:10], "big")
    time_cost = int.from_bytes(raw[10:14], "big")
    parallelism = raw[14]
    salt = raw[15 : 15 + _SALT_LEN]
    ciphertext = raw[header_len:]

    _validate_argon2id_parameters(
        memory_cost=memory_cost,
        time_cost=time_cost,
        parallelism=parallelism,
    )
    if not ciphertext:
        raise ValueError("Wallet file is truncated (ciphertext missing).")

    key = _derive_key_argon2id(
        password=password,
        salt=salt,
        memory_cost=memory_cost,
        time_cost=time_cost,
        parallelism=parallelism,
    )
    return key, ciphertext


def _derive_key_legacy_pbkdf2(raw: bytes, *, password: str) -> tuple[bytes, bytes]:
    """Parse a legacy PBKDF2 wallet file and return ``(key, ciphertext)``."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    if len(raw) < _SALT_LEN:
        raise ValueError("Wallet file is truncated (legacy salt missing).")

    salt = raw[:_SALT_LEN]
    ciphertext = raw[_SALT_LEN:]

    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=_KEY_LEN,
        salt=salt,
        iterations=_LEGACY_PBKDF2_ITERATIONS,
    )
    return kdf.derive(password.encode()), ciphertext
