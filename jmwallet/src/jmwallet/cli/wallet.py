"""
Wallet management commands: import, generate, info, validate.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import Callable
from datetime import UTC
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer
from jmcore.cli_common import (
    ResolvedBackendSettings,
    resolve_backend_settings,
    resolve_configured_mnemonic_file,
    resolve_mnemonic,
    setup_cli,
)
from loguru import logger

from jmwallet.cli import app
from jmwallet.cli.ansi import (
    ANSI_BOLD_CYAN,
    ANSI_BOLD_WHITE,
    ANSI_BOLD_YELLOW,
    ANSI_CYAN,
    colorize,
)
from jmwallet.cli.mnemonic import (
    generate_mnemonic_secure,
    interactive_mnemonic_input,
    load_mnemonic_file,
    prompt_password_with_confirmation,
    save_mnemonic_file,
    validate_mnemonic,
)

if TYPE_CHECKING:
    from jmcore.settings import JoinMarketSettings

    from jmwallet.wallet.models import AddressInfo
    from jmwallet.wallet.service import WalletService


@app.command("delete")
def delete_wallet(
    mnemonic_file: Annotated[
        Path | None,
        typer.Option("--mnemonic-file", "-f", help="Path to mnemonic file", envvar="MNEMONIC_FILE"),
    ] = None,
    prompt_bip39_passphrase: Annotated[
        bool,
        typer.Option(
            "--prompt-bip39-passphrase",
            help="Prompt for the BIP39 passphrase used by this wallet",
        ),
    ] = False,
    allow_fingerprint_mismatch: Annotated[
        bool,
        typer.Option(
            "--allow-fingerprint-mismatch",
            help="Proceed when the mnemonic .meta fingerprint differs from the derived wallet",
        ),
    ] = False,
    network: Annotated[str | None, typer.Option("--network", "-n", help="Bitcoin network")] = None,
    backend_type: Annotated[
        str | None,
        typer.Option("--backend", "-b", help="Backend: descriptor_wallet | neutrino"),
    ] = None,
    rpc_url: Annotated[str | None, typer.Option("--rpc-url", envvar="BITCOIN_RPC_URL")] = None,
    core_wallet_dir: Annotated[
        Path | None,
        typer.Option(
            "--core-wallet-dir",
            help="Host-local Bitcoin Core -walletdir containing the descriptor wallet",
        ),
    ] = None,
    keep_backend_wallet: Annotated[
        bool,
        typer.Option(
            "--keep-backend-wallet",
            help="Keep the Bitcoin Core descriptor wallet (required for remote Core cleanup)",
        ),
    ] = False,
    delete_history: Annotated[
        bool,
        typer.Option(
            "--delete-history",
            help="Delete this wallet's fingerprint-scoped rows from history.csv",
        ),
    ] = False,
    delete_bond_registry: Annotated[
        bool,
        typer.Option(
            "--delete-bond-registry",
            help="Delete this wallet's fidelity-bond registry entries",
        ),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Show the deletion plan without changing anything"),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip the fingerprint confirmation prompt"),
    ] = False,
    data_dir: Annotated[
        Path | None,
        typer.Option(
            "--data-dir",
            envvar="JOINMARKET_DATA_DIR",
            help="Data directory (default: ~/.joinmarket-ng or $JOINMARKET_DATA_DIR)",
        ),
    ] = None,
    config_file: Annotated[
        Path | None,
        typer.Option(
            "--config-file",
            envvar="JOINMARKET_CONFIG_FILE",
            help="Config file path (decoupled from data dir). Defaults to <data-dir>/config.toml",
        ),
    ] = None,
    log_level: Annotated[
        str | None,
        typer.Option("--log-level", "-l", help="Log level"),
    ] = None,
) -> None:
    """Permanently delete one wallet and its private local state.

    The mnemonic file, companion metadata, UTXO labels/freezes, and history
    reconstruction cache are always deleted. CoinJoin history and fidelity-bond
    registry entries are retained unless their explicit deletion flags are set.

    Bitcoin Core has no wallet deletion RPC, so descriptor-wallet deletion also
    requires host-local access to Core's configured wallet directory. Neutrino
    watched addresses are removed from a current neutrino-api before local files;
    shared chain, filter, and confirmed-history data remain.
    Stop makers, takers, the wallet daemon, and other wallet users first.
    """
    from jmwallet.backends.descriptor_wallet import generate_wallet_name, get_mnemonic_fingerprint
    from jmwallet.wallet.deletion import (
        collect_neutrino_watch_addresses,
        core_wallet_path,
        delete_core_descriptor_wallet,
        delete_wallet_data,
        local_wallet_artifact_paths,
        remove_neutrino_wallet_watches,
    )

    settings = setup_cli(log_level, data_dir=data_dir, config_file=config_file)
    resolved_mnemonic_file = mnemonic_file or resolve_configured_mnemonic_file(settings)
    if resolved_mnemonic_file is None:
        logger.error(
            "jm-wallet delete requires a file-backed wallet. Pass --mnemonic-file or configure "
            "wallet.mnemonic_file."
        )
        raise typer.Exit(1)

    try:
        resolved = resolve_mnemonic(
            settings,
            mnemonic_file=resolved_mnemonic_file,
            prompt_bip39_passphrase=prompt_bip39_passphrase,
        )
        if resolved is None:
            raise ValueError("No mnemonic provided")
    except (FileNotFoundError, ValueError) as exc:
        logger.error(str(exc))
        raise typer.Exit(1)

    backend_settings = resolve_backend_settings(
        settings,
        network=network,
        backend_type=backend_type,
        rpc_url=rpc_url,
        data_dir=data_dir,
    )
    fingerprint = get_mnemonic_fingerprint(
        resolved.mnemonic,
        resolved.bip39_passphrase or "",
    )
    from jmcore.wallet_metadata import load_mnemonic_meta, registered_identities, selected_identity

    from jmwallet.cli.mnemonic import load_mnemonic_meta_fingerprint

    identities = registered_identities(resolved_mnemonic_file)
    meta = load_mnemonic_meta(resolved_mnemonic_file, strict=True)
    entries = meta.get("identities", {})
    if len(identities) > 1 or not isinstance(entries, dict) or len(entries) != len(identities):
        logger.error(
            "This mnemonic file holds multiple registered wallet identities "
            "or unconfirmed entries. Deletion would "
            "remove their shared seed material. Back up the mnemonic and sidecar and retire "
            "all derived wallets explicitly; this command will not delete the shared file."
        )
        raise typer.Exit(1)
    identity = selected_identity(resolved_mnemonic_file)
    cached_fingerprint = (
        identity.fingerprint
        if identity is not None
        else load_mnemonic_meta_fingerprint(resolved_mnemonic_file)
    )
    if (
        cached_fingerprint is not None
        and cached_fingerprint != fingerprint
        and not allow_fingerprint_mismatch
    ):
        logger.error(
            "The fingerprint stored beside this mnemonic does not match the wallet derived with "
            "the current BIP39 passphrase. Verify the passphrase, or use "
            "--allow-fingerprint-mismatch only after confirming the displayed deletion plan."
        )
        logger.bind(sensitive=True).error(
            f"Stored fingerprint {cached_fingerprint}, derived fingerprint {fingerprint}"
        )
        raise typer.Exit(1)

    supported_backends = {"descriptor_wallet", "neutrino"}
    if backend_settings.backend_type not in supported_backends:
        logger.error(
            f"Unsupported backend {backend_settings.backend_type!r}; expected descriptor_wallet "
            "or neutrino."
        )
        raise typer.Exit(2)
    wallet_name = generate_wallet_name(fingerprint, backend_settings.network)

    core_path: Path | None = None
    if backend_settings.backend_type == "descriptor_wallet":
        if keep_backend_wallet and core_wallet_dir is not None:
            logger.error("Use either --core-wallet-dir or --keep-backend-wallet, not both.")
            raise typer.Exit(2)
        if not keep_backend_wallet:
            if core_wallet_dir is None:
                logger.error(
                    "Bitcoin Core does not expose wallet deletion over RPC. Pass the host-local "
                    "--core-wallet-dir path, or explicitly use --keep-backend-wallet."
                )
                raise typer.Exit(2)
            try:
                core_path = core_wallet_path(core_wallet_dir, wallet_name)
            except (OSError, ValueError) as exc:
                logger.error(str(exc))
                raise typer.Exit(1)
    elif core_wallet_dir is not None or keep_backend_wallet:
        logger.error("Core wallet options cannot be used with the Neutrino backend.")
        raise typer.Exit(2)

    neutrino_watch_addresses: tuple[str, ...] | None = None
    if backend_settings.backend_type == "neutrino":
        try:
            neutrino_watch_addresses = collect_neutrino_watch_addresses(
                data_dir=backend_settings.data_dir,
                mnemonic=resolved.mnemonic,
                bip39_passphrase=resolved.bip39_passphrase,
                fingerprint=fingerprint,
                network=backend_settings.bitcoin_network,
                neutrino_url=backend_settings.neutrino_url,
                mixdepth_count=settings.wallet.mixdepth_count,
                gap_limit=settings.wallet.gap_limit,
                scan_range=settings.wallet.scan_range,
            )
        except ValueError as exc:
            logger.error(f"Wallet deletion stopped before confirmation: {exc}")
            raise typer.Exit(1)

    typer.echo("Wallet deletion plan")
    typer.echo(f"  Fingerprint: {fingerprint}")
    typer.echo(f"  Backend: {backend_settings.backend_type}")
    if core_path is not None:
        typer.echo(f"  Bitcoin Core wallet: {core_path}")
    elif backend_settings.backend_type == "descriptor_wallet":
        typer.echo(f"  Bitcoin Core wallet: keep {wallet_name}")
    else:
        typer.echo(f"  Neutrino watched addresses: remove {len(neutrino_watch_addresses or ())}")
        typer.echo("  Neutrino state: keep shared chain, filter, and confirmed-history data")
    for path in local_wallet_artifact_paths(
        backend_settings.data_dir,
        resolved_mnemonic_file,
        fingerprint,
    ):
        typer.echo(f"  Delete local file: {path}")
    typer.echo(
        "  CoinJoin history: "
        + ("delete matching rows" if delete_history else "keep matching rows")
    )
    typer.echo(
        "  Fidelity-bond registry: "
        + ("delete matching entries" if delete_bond_registry else "keep matching entries")
    )

    if dry_run:
        typer.echo("Dry run complete; nothing was deleted.")
        return

    if not yes:
        typer.echo("Ensure the mnemonic is backed up and all wallet processes are stopped.")
        confirmation = typer.prompt(f"Type {fingerprint} to permanently delete this wallet")
        if confirmation.strip().lower() != fingerprint:
            typer.echo("Wallet deletion cancelled.")
            raise typer.Exit(1)

    neutrino_cleanup = (0, 0)
    if neutrino_watch_addresses is not None:
        try:
            neutrino_cleanup = asyncio.run(
                remove_neutrino_wallet_watches(backend_settings, list(neutrino_watch_addresses))
            )
        except Exception as exc:
            logger.error(f"Neutrino cleanup failed; local wallet data was not deleted: {exc}")
            raise typer.Exit(1)

    deleted_core_path: Path | None = None
    try:
        if core_path is not None:
            deleted_core_path = asyncio.run(
                delete_core_descriptor_wallet(
                    backend_settings,
                    wallet_name,
                    core_wallet_dir=core_path.parent,
                )
            )
        result = delete_wallet_data(
            data_dir=backend_settings.data_dir,
            mnemonic_file=resolved_mnemonic_file,
            mnemonic=resolved.mnemonic,
            bip39_passphrase=resolved.bip39_passphrase,
            fingerprint=fingerprint,
            network=backend_settings.bitcoin_network,
            delete_history=delete_history,
            delete_bond_registry=delete_bond_registry,
            core_path=deleted_core_path,
        )
    except Exception as exc:
        logger.error(
            f"Wallet deletion stopped: {exc}. Some earlier items in the displayed plan may "
            "already have been removed; correct the error and rerun the command."
        )
        raise typer.Exit(1)

    typer.echo(f"Deleted wallet {fingerprint}.")
    typer.echo(f"  Removed files: {len(result.removed_paths)}")
    if delete_history:
        typer.echo(f"  Removed history rows: {result.history_entries}")
    if delete_bond_registry:
        typer.echo(f"  Removed fidelity-bond entries: {result.bond_entries}")
    if neutrino_watch_addresses is not None:
        typer.echo(f"  Removed Neutrino watched addresses: {neutrino_cleanup[0]}")
        typer.echo(f"  Removed Neutrino UTXOs: {neutrino_cleanup[1]}")
    if keep_backend_wallet:
        typer.echo(f"  Kept Bitcoin Core wallet: {wallet_name}")
    typer.echo(
        "Remove or update wallet.mnemonic_file in config.toml if it points to the deleted file."
    )


@app.command("import")
def import_mnemonic(
    word_count: Annotated[
        int, typer.Option("--words", "-w", help="Number of words (12, 15, 18, 21, or 24)")
    ] = 24,
    output_file: Annotated[
        Path | None, typer.Option("--output", "-o", help="Output file path")
    ] = None,
    prompt_password: Annotated[
        bool,
        typer.Option(
            "--prompt-password/--no-prompt-password",
            help="Prompt for password interactively (default: prompt)",
        ),
    ] = True,
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Overwrite existing file without confirmation"),
    ] = False,
    register_identity: Annotated[
        bool | None,
        typer.Option(
            "--register-identity/--no-register-identity",
            help="Confirm and select a derived wallet identity (default: follow BIP39 setting)",
        ),
    ] = None,
    data_dir: Annotated[
        Path | None,
        typer.Option(
            "--data-dir",
            envvar="JOINMARKET_DATA_DIR",
            help=(
                "Data directory (default: ~/.joinmarket-ng or $JOINMARKET_DATA_DIR). "
                "When --output is not given, the wallet is saved under "
                "<data-dir>/wallets/default.mnemonic."
            ),
        ),
    ] = None,
) -> None:
    """Import an existing BIP39 mnemonic phrase to create/recover a wallet.

    Enter your existing mnemonic interactively with autocomplete support,
    or set the MNEMONIC environment variable.

    By default, saves to <data-dir>/wallets/default.mnemonic with password
    protection. The data directory is taken from --data-dir, the
    JOINMARKET_DATA_DIR environment variable, data_dir in config.toml, or
    ~/.joinmarket-ng (in that order of precedence).

    Examples:
        jm-wallet import                          # Interactive input, 24 words
        jm-wallet import --words 12               # Interactive input, 12 words
        MNEMONIC="word1 word2 ..." jm-wallet import  # Via env var
        jm-wallet import -o my-wallet.mnemonic    # Custom output file
    """
    settings = setup_cli(data_dir=data_dir)
    resolved_data_dir = data_dir if data_dir else settings.get_data_dir()

    if word_count not in (12, 15, 18, 21, 24):
        logger.error(f"Invalid word count: {word_count}. Must be 12, 15, 18, 21, or 24.")
        raise typer.Exit(1)

    # Get mnemonic from env var or interactive input
    env_mnemonic = os.environ.get("MNEMONIC")
    if env_mnemonic:
        mnemonic = env_mnemonic.strip()
        # Validate provided mnemonic
        words = mnemonic.split()
        if len(words) != word_count:
            logger.warning(
                f"Mnemonic has {len(words)} words but --words={word_count} was specified. "
                f"Using actual word count: {len(words)}"
            )
        if not validate_mnemonic(mnemonic):
            logger.error("Provided mnemonic is INVALID (bad checksum)")
            if not typer.confirm("Continue anyway?", default=False):
                raise typer.Exit(1)
        resolved_mnemonic = mnemonic
    else:
        # Interactive input with autocomplete
        if not sys.stdin.isatty():
            logger.error("Interactive input requires a terminal. Set MNEMONIC env var instead.")
            raise typer.Exit(1)
        resolved_mnemonic = interactive_mnemonic_input(word_count)

    # Display summary
    typer.echo("\n" + "=" * 80)
    typer.echo("IMPORTED MNEMONIC")
    typer.echo("=" * 80)
    word_list = resolved_mnemonic.split()
    typer.echo(f"Word count: {len(word_list)}")
    typer.echo("=" * 80 + "\n")

    # Determine output file
    if output_file is None:
        output_file = resolved_data_dir / "wallets" / "default.mnemonic"

    # Check if file exists
    if output_file.exists() and not force:
        logger.warning("Wallet file already exists")
        logger.bind(sensitive=True).warning(f"Wallet file already exists: {output_file}")
        if not typer.confirm("Overwrite existing wallet file?", default=False):
            typer.echo("Import cancelled")
            raise typer.Exit(1)

    # Get password for encryption
    password: str | None = None
    # Allow callers (typically the TUI) to pre-provide the password via
    # MNEMONIC_PASSWORD so the user isn't prompted again after already
    # entering it in a whiptail dialog (issue #462).
    env_password = os.environ.get("MNEMONIC_PASSWORD")
    if env_password:
        password = env_password
    elif prompt_password:
        password = prompt_password_with_confirmation()

    # Save the mnemonic and defer the expensive canonical fidelity-bond scan
    # until the first blockchain synchronization.
    save_mnemonic_file(resolved_mnemonic, output_file, password)
    from jmwallet.cli.mnemonic import (
        FIDELITY_BOND_RECOVERY_PENDING,
        reset_mnemonic_meta,
        save_mnemonic_meta,
    )

    reset_mnemonic_meta(output_file)
    save_mnemonic_meta(
        output_file,
        fidelity_bond_recovery=FIDELITY_BOND_RECOVERY_PENDING,
    )

    typer.echo(f"\nMnemonic saved to: {output_file}")
    if password:
        typer.echo("File is encrypted - you will need the password to use it.")
    else:
        typer.echo("WARNING: File is NOT encrypted")
        typer.echo("For production use, consider using a password!")
    typer.echo("\nSeed imported. Wallet recovery is not yet verified.")
    typer.echo(
        "WARNING: Previously spent addresses may still appear unused. "
        "Before receiving or spending, synchronize and compare known addresses "
        "and balances with your original records."
    )
    typer.echo(
        "A visible balance or an idle scan does not prove complete recovery. "
        "Historical recovery requires a backend with the necessary block and history data."
    )
    _onboard_saved_identity(
        settings,
        output_file,
        password,
        register_identity,
        resolved_mnemonic,
        ask_bip39_on_import=True,
    )


_IMPORT_BIP39_QUESTION = "Does the imported seed phrase use a BIP39 passphrase?"


def _echo_registration_interrupted() -> None:
    typer.echo(
        "Mnemonic was saved, but identity registration did not complete. "
        "The saved seed was not deleted."
    )


def _onboard_saved_identity(
    settings: JoinMarketSettings,
    output_file: Path,
    password: str | None,
    register: bool | None,
    mnemonic: str,
    *,
    ask_bip39_on_import: bool = False,
) -> None:
    enabled = settings.wallet.bip39_passphrase_enabled if register is None else register
    prompted_on_import = False
    if not enabled and ask_bip39_on_import and register is None:
        # An imported seed may already belong to a wallet that uses a BIP39
        # passphrase (e.g. legacy JoinMarket's mnemonic extension). Recording
        # the passphrase-free hint without asking would confirm that wrong
        # derivation on the first unlock and suppress the passphrase prompt
        # even after the BIP39 setting is enabled. Headless imports keep the
        # hint behavior; explicit --register-identity/--no-register-identity
        # takes precedence over the question.
        from jmcore.confirmation import is_interactive_mode

        if is_interactive_mode():
            try:
                typer.echo("\n" + "=" * 80)
                typer.echo("BIP39 PASSPHRASE")
                typer.echo("=" * 80)
                typer.echo(
                    'Also called "mnemonic extension" or 13th/25th word. This is NOT '
                    "the file-encryption password chosen above - that one is new and "
                    "local to JoinMarket NG. The BIP39 passphrase belongs to the seed "
                    "itself and must match the original wallet exactly; a wrong one "
                    "derives a different, usually empty wallet."
                )
                typer.echo("=" * 80)
                uses_passphrase = typer.confirm(_IMPORT_BIP39_QUESTION, default=False)
            except typer.Abort:
                _echo_registration_interrupted()
                raise typer.Exit(1) from None
            if uses_passphrase:
                enabled = True
                prompted_on_import = True
    if not enabled:
        # Record the passphrase-free wallet as an unconfirmed hint, as earlier
        # releases did. The first matching unlock confirms it automatically.
        from jmwallet.backends.descriptor_wallet import get_mnemonic_fingerprint
        from jmwallet.cli.mnemonic import save_mnemonic_meta

        save_mnemonic_meta(output_file, fingerprint=get_mnemonic_fingerprint(mnemonic, ""))
        return
    from jmwallet.cli.identity import confirm_and_register

    try:
        confirm_and_register(
            settings,
            output_file,
            password=password,
            # A previous wallet's stored credential does not belong to this seed.
            force_bip39_prompt=prompted_on_import,
            warn_if_passphrase_empty=prompted_on_import,
            confirm_bip39_passphrase=True,
            select=True,
        )
    except (ValueError, OSError, typer.Abort) as exc:
        _echo_registration_interrupted()
        if not isinstance(exc, typer.Abort):
            logger.error(str(exc))
        raise typer.Exit(1) from exc


# Hard cap (seconds) for the best-effort chain tip lookup performed by
# ``generate``. Wallet generation must never hang on an unreachable node.
_CREATION_HEIGHT_FETCH_TIMEOUT = 15.0


async def _fetch_current_block_height(backend_settings: ResolvedBackendSettings) -> int:
    """Fetch the current chain tip height from the configured backend."""
    from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend
    from jmwallet.backends.neutrino import NeutrinoBackend

    backend: DescriptorWalletBackend | NeutrinoBackend
    if backend_settings.backend_type == "neutrino":
        backend = NeutrinoBackend(
            neutrino_url=backend_settings.neutrino_url,
            network=backend_settings.network,
            tls_cert_path=backend_settings.neutrino_tls_cert,
            auth_token=backend_settings.neutrino_auth_token,
        )
    else:
        backend = DescriptorWalletBackend(
            rpc_url=backend_settings.rpc_url,
            rpc_user=backend_settings.rpc_user,
            rpc_password=backend_settings.rpc_password,
        )
    try:
        return await asyncio.wait_for(
            backend.get_block_height(), timeout=_CREATION_HEIGHT_FETCH_TIMEOUT
        )
    finally:
        await backend.close()


def _record_wallet_creation_height(mnemonic_file: Path) -> None:
    """Best-effort: record the current chain tip as the new wallet's birthday.

    A freshly generated mnemonic cannot have any transaction history, so
    storing the current block height in the ``.meta`` sidecar file lets the
    first sync import descriptors with a timestamp at the wallet's creation
    instead of the generic ~1 year smart-scan lookback. Without this, the
    first wallet command triggers a synchronous multi-minute blockchain
    rescan inside Bitcoin Core's ``importdescriptors`` even though the
    wallet is seconds old (issue #472).

    Failures are non-fatal: wallet generation must succeed even when no
    backend is reachable yet. The first sync then falls back to the
    smart-scan lookback window (with progress reporting).
    """
    try:
        from jmcore.settings import get_settings, reset_settings

        from jmwallet.cli.mnemonic import save_mnemonic_meta

        reset_settings()
        settings = get_settings()
        backend_settings = resolve_backend_settings(settings)
        height = asyncio.run(_fetch_current_block_height(backend_settings))
        if height <= 0:
            raise ValueError(f"backend reported invalid block height {height}")
        save_mnemonic_meta(mnemonic_file, creation_height=height)
        typer.echo(
            f"Recorded wallet creation height {height} - the first sync will "
            "skip blocks that predate this wallet."
        )
    except Exception as exc:
        logger.warning(
            f"Could not record the wallet creation height ({exc}). "
            "The first wallet command will scan about one year of blockchain "
            "history for this (empty) wallet, which can take a long time on "
            "mainnet. Configure and start your Bitcoin backend before "
            "generating wallets to avoid this."
        )


@app.command()
def generate(
    word_count: Annotated[
        int, typer.Option("--words", "-w", help="Number of words (12, 15, 18, 21, or 24)")
    ] = 24,
    save: Annotated[
        bool, typer.Option("--save/--no-save", help="Save to file (default: save)")
    ] = True,
    output_file: Annotated[
        Path | None, typer.Option("--output", "-o", help="Output file path")
    ] = None,
    prompt_password: Annotated[
        bool,
        typer.Option(
            "--prompt-password/--no-prompt-password",
            help="Prompt for password interactively (default: prompt)",
        ),
    ] = True,
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Overwrite existing file without confirmation"),
    ] = False,
    register_identity: Annotated[
        bool | None,
        typer.Option(
            "--register-identity/--no-register-identity",
            help="Confirm and select a derived wallet identity (default: follow BIP39 setting)",
        ),
    ] = None,
    data_dir: Annotated[
        Path | None,
        typer.Option(
            "--data-dir",
            envvar="JOINMARKET_DATA_DIR",
            help=(
                "Data directory (default: ~/.joinmarket-ng or $JOINMARKET_DATA_DIR). "
                "When --output is not given, the wallet is saved under "
                "<data-dir>/wallets/default.mnemonic."
            ),
        ),
    ] = None,
) -> None:
    """Generate a new BIP39 mnemonic phrase with secure entropy.

    By default, saves to <data-dir>/wallets/default.mnemonic with password
    protection. The data directory is taken from --data-dir, the
    JOINMARKET_DATA_DIR environment variable, data_dir in config.toml, or
    ~/.joinmarket-ng (in that order of precedence). Use --no-save to only
    display the mnemonic without saving.
    """
    settings = setup_cli(data_dir=data_dir)
    resolved_data_dir = data_dir if data_dir else settings.get_data_dir()

    try:
        # Auto-enable save if output_file is specified (even if --no-save was used)
        should_save = save or output_file is not None

        if should_save:
            if output_file is None:
                output_file = resolved_data_dir / "wallets" / "default.mnemonic"

            # Check if file already exists BEFORE generating the seed
            if output_file.exists() and not force:
                logger.warning("Wallet file already exists")
                logger.bind(sensitive=True).warning(f"Wallet file already exists: {output_file}")
                overwrite = typer.confirm("Overwrite existing wallet file?", default=False)
                if not overwrite:
                    typer.echo("Wallet generation cancelled")
                    raise typer.Exit(1)

        from jmwallet.commitment_history import (
            initialize_commitment_history_for_new_wallet,
            is_first_wallet_in_data_dir,
        )

        first_wallet = output_file is not None and is_first_wallet_in_data_dir(
            resolved_data_dir, output_file
        )
        mnemonic = generate_mnemonic_secure(word_count)

        # Validate the generated mnemonic
        if not validate_mnemonic(mnemonic):
            logger.error("Generated mnemonic failed validation - this should not happen")
            raise typer.Exit(1)

        # Always display the mnemonic first
        typer.echo("\n" + "=" * 80)
        typer.echo("GENERATED MNEMONIC - WRITE THIS DOWN AND KEEP IT SAFE!")
        typer.echo("=" * 80)
        typer.echo(f"\n{mnemonic}\n")
        typer.echo("=" * 80)
        typer.echo("\nThis mnemonic controls your Bitcoin funds.")
        typer.echo("Anyone with this phrase can spend your coins.")
        typer.echo("Store it securely offline - NEVER share it with anyone!")
        typer.echo("=" * 80 + "\n")

        if should_save:
            # Narrowing for the type checker: the first ``should_save`` block
            # above always assigns a concrete path.
            assert output_file is not None

            # Prompt for password if requested
            password: str | None = None
            # Allow callers (typically the TUI) to pre-provide the password
            # via MNEMONIC_PASSWORD so the user isn't asked for it again
            # after having already entered it in a whiptail dialog
            # (issue #462). An empty env value is treated as "no password".
            env_password = os.environ.get("MNEMONIC_PASSWORD")
            if env_password:
                password = env_password
            elif prompt_password:
                password = prompt_password_with_confirmation()

            save_mnemonic_file(mnemonic, output_file, password)

            # Generated wallets cannot contain a pre-existing fidelity bond.
            # Write this even if the best-effort creation-height lookup below
            # fails, so they are never mistaken for imported legacy wallets.
            from jmwallet.cli.mnemonic import (
                FIDELITY_BOND_RECOVERY_NOT_REQUIRED,
                reset_mnemonic_meta,
                save_mnemonic_meta,
            )

            reset_mnemonic_meta(output_file)
            save_mnemonic_meta(
                output_file,
                fidelity_bond_recovery=FIDELITY_BOND_RECOVERY_NOT_REQUIRED,
            )

            # Record the wallet's birthday so the first sync does not rescan
            # a year of history for a brand-new (empty) wallet (issue #472).
            _record_wallet_creation_height(output_file)
            initialize_commitment_history_for_new_wallet(
                resolved_data_dir,
                mnemonic=mnemonic,
                wallet_file=output_file,
                first_wallet=first_wallet,
            )

            typer.echo(f"\nMnemonic saved to: {output_file}")
            if password:
                typer.echo("File is encrypted - you will need the password to use it.")
            else:
                typer.echo("WARNING: File is NOT encrypted")
                typer.echo("For production use, generate again with a password!")
            typer.echo("KEEP THIS FILE SECURE - IT CONTROLS YOUR FUNDS!")
            _onboard_saved_identity(settings, output_file, password, register_identity, mnemonic)
        else:
            typer.echo("\nMnemonic NOT saved (--no-save was used)")
            typer.echo("To save it, run: jm-wallet generate")

    except ValueError as e:
        logger.error(f"Failed to generate mnemonic: {e}")
        raise typer.Exit(1)
    except typer.Exit:
        # Re-raise Exit exceptions without modification
        raise
    except Exception as e:
        logger.error(f"Unexpected error: {e}")
        raise typer.Exit(1)


@app.command()
def info(
    ctx: typer.Context,
    mnemonic_file: Annotated[
        Path | None,
        typer.Option("--mnemonic-file", "-f", help="Path to mnemonic file", envvar="MNEMONIC_FILE"),
    ] = None,
    prompt_bip39_passphrase: Annotated[
        bool,
        typer.Option(
            "--prompt-bip39-passphrase",
            help="Prompt for BIP39 passphrase interactively",
        ),
    ] = False,
    network: Annotated[str | None, typer.Option("--network", "-n", help="Bitcoin network")] = None,
    backend_type: Annotated[
        str | None,
        typer.Option("--backend", "-b", help="Backend: descriptor_wallet | neutrino"),
    ] = None,
    rpc_url: Annotated[str | None, typer.Option("--rpc-url", envvar="BITCOIN_RPC_URL")] = None,
    neutrino_url: Annotated[
        str | None, typer.Option("--neutrino-url", envvar="NEUTRINO_URL")
    ] = None,
    extended: Annotated[
        bool,
        typer.Option(
            "--extended",
            "-e",
            help="Show detailed addresses, derivations, and UTXO outpoints",
        ),
    ] = False,
    view: Annotated[
        str,
        typer.Option(
            "--view",
            help=(
                "Extended-view layout: 'legacy' (the existing layout, default), "
                "'full' (pipe-aligned table, one line per UTXO, exact "
                "confirmation counts, explicit spendable state), or 'compact' "
                "(80-column variant of 'full': two lines per UTXO, three for "
                "funded bonds, full copyable outpoints). Requires --extended."
            ),
        ),
    ] = "legacy",
    gap: Annotated[
        int, typer.Option("--gap", "-g", help="Max address gap to show in extended view")
    ] = 6,
    show_empty: Annotated[
        bool,
        typer.Option(
            "--show-empty/--no-show-empty",
            help=(
                "In --extended view, show addresses with zero balance. "
                "When disabled (default), empty addresses are hidden except "
                "for the first unused one per branch so you still have a "
                "fresh receive address."
            ),
        ),
    ] = False,
    show_utxos: Annotated[
        bool,
        typer.Option(
            "--show-utxos",
            help=(
                "In the basic view, add a per-mixdepth UTXO breakdown grouped "
                "by type (cj-out, cj-change, deposit, reg-change) plus "
                "fidelity bonds."
            ),
        ),
    ] = False,
    scan_status: Annotated[
        bool,
        typer.Option(
            "--scan-status",
            help=(
                "Print Bitcoin Core's wallet scan/coverage diagnostics and exit "
                "(descriptor wallet only). Use it when the wallet proposes "
                "already-used addresses; if coverage is incomplete, repair it "
                "with `jm-wallet rescan`. See the wallet scanning docs."
            ),
        ),
    ] = False,
    data_dir: Annotated[
        Path | None,
        typer.Option(
            "--data-dir",
            envvar="JOINMARKET_DATA_DIR",
            help="Data directory (default: ~/.joinmarket-ng or $JOINMARKET_DATA_DIR)",
        ),
    ] = None,
    config_file: Annotated[
        Path | None,
        typer.Option(
            "--config-file",
            envvar="JOINMARKET_CONFIG_FILE",
            help="Config file path (decoupled from data dir). Defaults to <data-dir>/config.toml",
        ),
    ] = None,
    log_level: Annotated[
        str | None,
        typer.Option("--log-level", "-l", help="Log level"),
    ] = None,
) -> None:
    """Display wallet information and balances by mixdepth."""
    # Fail fast on invalid flag combinations, before any mnemonic prompt or
    # backend connection: --view only selects the *extended* layout, so it is
    # meaningless (and likely a user mistake) without --extended.
    if view not in ("legacy", "full", "compact"):
        typer.echo(f"Error: Invalid --view '{view}'. Choose from: legacy, full, compact.", err=True)
        raise typer.Exit(2)
    view_source = ctx.get_parameter_source("view")
    if view_source is not None and view_source.name == "COMMANDLINE" and not extended:
        typer.echo("Error: --view requires --extended.", err=True)
        raise typer.Exit(2)

    settings = setup_cli(log_level, data_dir=data_dir, config_file=config_file)

    try:
        resolved = resolve_mnemonic(
            settings,
            mnemonic_file=mnemonic_file,
            prompt_bip39_passphrase=prompt_bip39_passphrase,
        )
        if not resolved:
            raise ValueError("No mnemonic provided")
        resolved_mnemonic = resolved.mnemonic
        resolved_bip39_passphrase = resolved.bip39_passphrase
    except (FileNotFoundError, ValueError) as e:
        logger.error(str(e))
        raise typer.Exit(1)

    # Resolve backend settings with CLI overrides taking priority
    backend = resolve_backend_settings(
        settings,
        network=network,
        backend_type=backend_type,
        rpc_url=rpc_url,
        neutrino_url=neutrino_url,
        data_dir=data_dir,
    )

    asyncio.run(
        _show_wallet_info(
            resolved_mnemonic,
            backend,
            resolved_bip39_passphrase,
            extended=extended,
            view=view,
            display_gap=gap,
            gap_limit=settings.wallet.gap_limit,
            scan_range=settings.wallet.scan_range,
            mixdepth_count=settings.wallet.mixdepth_count,
            max_sats_freeze_reuse=settings.wallet.max_sats_freeze_reuse,
            reconstruct_history=settings.wallet.reconstruct_history,
            show_empty=show_empty,
            show_utxos=show_utxos,
            show_fidelity_bonds=settings.wallet.info_show_fidelity_bonds,
            creation_height=resolved.creation_height if resolved else None,
            mnemonic_file=resolved.mnemonic_file if resolved else None,
            scan_status_only=scan_status,
        )
    )


def _balance_footer_lines(
    spendable_balance: int,
    total_frozen: int,
    fb_balance: int,
    bond_locked_total: int,
    expired_frozen: int,
    *,
    compact: bool = False,
) -> list[str]:
    """Format the wallet-wide balance footer printed after every info view.

    The footer is a small calculation printed sums-first (amount column on
    the left, explanation on the right) under a colored title line: from the
    total wallet balance it subtracts everything that cannot be spent in any
    transaction (frozen UTXOs, time-locked fidelity bonds, expired bonds that
    are additionally frozen) and reports the spendable total. That total
    counts expired, non-frozen fidelity bonds as spendable because they are
    usable via explicit selection or a bond-only sweep; the ``thereof`` lines
    split the total into the regular part and the part that needs bond selection
    whenever the latter is non-zero.

    ``compact=True`` (the 80-column ``compact`` view) shortens the
    explicit-selection thereof line (``fidelity bonds`` -> ``bonds``) so the
    footer keeps the view's 80-column budget even for very large balances;
    every other view keeps the full wording.

    Returns the footer lines including the leading blank line; the caller
    prints any trailing hint and blank line.
    """
    total_balance = spendable_balance + total_frozen + fb_balance
    expired_spendable = fb_balance - bond_locked_total - expired_frozen
    spendable_total = spendable_balance + expired_spendable

    # Rows of the calculation: (marker, amount, text). The marker prefixes
    # the amount so the arithmetic reads top-down (total minus deductions
    # equals spendable); unmarked rows are the total and the thereof-split.
    rows: list[tuple[str, int, str]] = [(" ", total_balance, "Total Wallet Balance")]
    if total_frozen > 0:
        rows.append(("-", total_frozen, "Frozen UTXOs"))
    if fb_balance > 0:
        if bond_locked_total > 0:
            rows.append(("-", bond_locked_total, "fidelity bonds time-locked"))
        if expired_frozen > 0:
            rows.append(("-", expired_frozen, "fidelity bonds expired (frozen)"))
    rows.append(("=", spendable_total, "Total Spendable Balance"))
    if expired_spendable > 0:
        rows.append((" ", spendable_balance, "thereof auto-selectable"))
        # The compact view's 80-column budget cannot afford the full
        # wording next to very large amounts; the legend explains the
        # spendability rule, so the footer stays a pure calculation.
        thereof_text = (
            "thereof expired bonds"
            if compact
            else "thereof expired fidelity bonds (explicit selection or bond-only sweep)"
        )
        rows.append((" ", expired_spendable, thereof_text))

    # Right-align the amounts so the sats column lines up, sizing the column
    # to the widest printed amount; the free-text explanations trail after
    # the sats column and never feed back into its width.
    amount_width = max(len(f"{amount:,}") for _, amount, _ in rows)

    lines = ["", colorize("Wallet balance calculation", ANSI_BOLD_YELLOW)]
    for marker, amount, text in rows:
        line = f"{marker} {amount:>{amount_width},} sats  {text}"
        # The total line is rendered like the "Mixdepth N" headers.
        lines.append(colorize(line, ANSI_BOLD_CYAN) if text == "Total Wallet Balance" else line)
    return lines


async def _show_wallet_info(
    mnemonic: str,
    backend_settings: ResolvedBackendSettings,
    bip39_passphrase: str = "",
    extended: bool = False,
    view: str = "legacy",
    display_gap: int = 6,
    gap_limit: int = 20,
    scan_range: int = 1000,
    mixdepth_count: int = 5,
    max_sats_freeze_reuse: int = -1,
    reconstruct_history: bool = True,
    show_empty: bool = False,
    show_utxos: bool = False,
    show_fidelity_bonds: bool = True,
    creation_height: int | None = None,
    mnemonic_file: Path | None = None,
    scan_status_only: bool = False,
) -> None:
    """Show wallet info implementation.

    Args:
        display_gap: Empty addresses beyond the last used or reserved receive address.
        gap_limit: BIP44 gap limit (trailing-empty threshold). Forwarded to
            ``WalletService`` for sync-time logic.
        scan_range: Initial descriptor scan range (the address-index lookahead
            window imported into Bitcoin Core). Forwarded to ``WalletService``
            and used by ``setup_descriptor_wallet`` on first-time setup. To
            widen the range for an already-imported wallet (e.g. one migrated
            from legacy joinmarket-clientserver), use ``jm-wallet rescan
            --scan-depth N``. See docs/technical/wallet-scanning.md.
    """
    from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend
    from jmwallet.backends.neutrino import NeutrinoBackend
    from jmwallet.history import (
        get_address_history_types,
        get_used_addresses,
        update_all_pending_transactions,
    )
    from jmwallet.wallet.service import WalletService

    network = backend_settings.network
    backend_type = backend_settings.backend_type
    data_dir = backend_settings.data_dir

    # Fail fast for backend-incompatible options. --scan-status surfaces
    # Bitcoin Core's descriptor scan coverage, which has no Neutrino
    # analogue. Refuse before instantiating any backend or waiting on
    # network sync, so the user is not made to wait for an error they
    # could have known up front.
    if scan_status_only and backend_type != "descriptor_wallet":
        logger.error(
            "--scan-status is only supported with the descriptor_wallet backend "
            f"(configured backend: {backend_type}). Neutrino exposes its own "
            "sync state through `jm-wallet info` directly."
        )
        raise typer.Exit(2)

    # Report the fidelity bond registry state. Loaded with the legacy
    # fallback *disabled* so this count matches what
    # ``wallet.sync_with_registered_bonds()`` (below) actually uses -- that
    # method always reads the strict per-wallet file. Using the (default)
    # legacy-fallback-enabled load here would let this log claim bonds that
    # sync then silently ignores, which is exactly how funded bonds went
    # missing after the per-wallet registry partition (#492): the legacy
    # shared file still had entries that were never migrated (pubkey/path
    # mismatch), so this line kept reporting them as "found" while sync
    # registered none of them.
    from jmwallet.backends.descriptor_wallet import get_mnemonic_fingerprint
    from jmwallet.wallet.bond_registry import load_registry

    wallet_fingerprint = get_mnemonic_fingerprint(mnemonic, bip39_passphrase or "")
    bond_registry = load_registry(data_dir, wallet_fingerprint, allow_legacy_fallback=False)
    fidelity_bond_addresses: list[tuple[str, int, int]] = [
        (bond.address, bond.locktime, bond.index)
        for bond in bond_registry.bonds
        if bond.network == network
    ]
    if fidelity_bond_addresses:
        logger.info(f"Found {len(fidelity_bond_addresses)} fidelity bond(s) in registry")

    # Surface bonds stuck in the legacy shared file: they display here as
    # "found" would have, but sync will not use them until they are
    # migrated (automatic, on WalletService init, if their pubkey matches
    # this wallet) or manually recovered. This is display-only; it does not
    # change what gets synced.
    legacy_registry = load_registry(data_dir, wallet_fingerprint, allow_legacy_fallback=True)
    unmigrated = len(legacy_registry.bonds) - len(bond_registry.bonds)
    if unmigrated > 0:
        logger.warning(
            f"{unmigrated} bond(s) found only in the legacy shared registry "
            "(not yet claimed by this wallet); they will not be synced until "
            "migrated. If they belong to this wallet and are funded, a sync "
            "still recovers them automatically via canonical derivation; "
            "otherwise run 'jm-wallet recover-bonds' or 'jm-wallet import-bond'."
        )

    # Create backend
    backend: DescriptorWalletBackend | NeutrinoBackend
    if backend_type == "neutrino":
        backend = NeutrinoBackend(
            neutrino_url=backend_settings.neutrino_url,
            network=network,
            scan_start_height=backend_settings.scan_start_height,
            add_peers=backend_settings.neutrino_add_peers,
            tls_cert_path=backend_settings.neutrino_tls_cert,
            auth_token=backend_settings.neutrino_auth_token,
        )
        logger.info("Waiting for neutrino to sync...")
        synced = await backend.wait_for_sync(timeout=300.0)
        if not synced:
            logger.error("Neutrino sync timeout")
            raise typer.Exit(1)
    elif backend_type == "descriptor_wallet":
        from jmwallet.backends.descriptor_wallet import generate_wallet_name

        wallet_name = generate_wallet_name(wallet_fingerprint, network)
        backend = DescriptorWalletBackend(
            rpc_url=backend_settings.rpc_url,
            rpc_user=backend_settings.rpc_user,
            rpc_password=backend_settings.rpc_password,
            wallet_name=wallet_name,
            scan_start_height=backend_settings.scan_start_height,
            scan_lookback_blocks=backend_settings.scan_lookback_blocks,
        )
    else:
        raise ValueError(f"Unknown backend type: {backend_type}")

    # If the wallet file records a creation height, tell the backend so it
    # can skip scanning blocks that predate the wallet.
    if creation_height is not None:
        backend.set_wallet_creation_height(creation_height)

    # Create wallet with data_dir for history lookups. The ``scan_range``
    # field on ``WalletService`` is the initial descriptor lookahead window
    # (default 1000) and ``gap_limit`` is the BIP44 trailing-empty threshold.
    # Widening the range for an already-imported wallet (e.g. one migrated
    # from legacy joinmarket-clientserver) is done with ``jm-wallet rescan
    # --scan-depth N``. See docs/technical/wallet-scanning.md.
    wallet = WalletService(
        mnemonic=mnemonic,
        backend=backend,
        network=network,
        mixdepth_count=mixdepth_count,
        gap_limit=gap_limit,
        scan_range=scan_range,
        passphrase=bip39_passphrase,
        data_dir=data_dir,
        max_sats_freeze_reuse=max_sats_freeze_reuse,
        reconstruct_history=reconstruct_history,
        mnemonic_file=mnemonic_file,
    )

    try:
        # Early-exit diagnostic path: report Bitcoin Core's wallet scan
        # status and exit without running the full sync. Cheap and useful
        # when the wallet is proposing already-used addresses (see
        # ``get_wallet_scan_status`` docstring for the failure modes this
        # surfaces).
        if scan_status_only:
            # Backend-type guard runs early (see top of this function); by
            # the time we get here, backend must be a DescriptorWalletBackend.
            from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend

            assert isinstance(backend, DescriptorWalletBackend)
            # Make sure the wallet is loaded so getwalletinfo /
            # listdescriptors actually return something. ``is_wallet_setup``
            # also loads the wallet as a side effect.
            await backend.is_wallet_setup(expected_descriptor_count=None)
            status = await backend.get_wallet_scan_status()
            _print_scan_status(status)
            return

        # Bond-aware sync: loads the per-wallet bond registry and ensures each
        # registered bond's watch-only ``addr()`` descriptor is imported into
        # Bitcoin Core (and rescanned) before scanning. The previous
        # descriptor-*count* readiness check over-counted the base wallet
        # (Bitcoin Core records extra internal/external variants), so a bond
        # funded after the base wallet was set up was never imported and showed
        # as locked with 0 sats. Non-descriptor backends (neutrino) scan the
        # bond addresses directly inside this call.
        await wallet.sync_with_registered_bonds()

        # Update any pending transaction statuses
        # This safeguards against one-shot coinjoins that exited before confirmation
        await update_all_pending_transactions(
            backend, data_dir, wallet_fingerprint=wallet.wallet_fingerprint
        )

        # Show the wallet name and master fingerprint so users can pass the
        # fingerprint via --wallet-fingerprint to cold-wallet bond commands.
        if wallet.mnemonic_file is not None:
            if view == "compact":
                from jmwallet.cli.info_compact import render_compact_wallet_header

                print()
                for line in render_compact_wallet_header(wallet.mnemonic_file.name):
                    print(line)
            else:
                print(f"\n{colorize('Wallet:', ANSI_BOLD_YELLOW)} {wallet.mnemonic_file.name}")
            print(
                f"{colorize('Wallet fingerprint:', ANSI_BOLD_YELLOW)} {wallet.wallet_fingerprint}"
            )
        else:
            print(
                f"\n{colorize('Wallet fingerprint:', ANSI_BOLD_YELLOW)} {wallet.wallet_fingerprint}"
            )

        # Spendable balance: get_total_balance() excludes frozen UTXOs (and,
        # with include_fidelity_bonds=False, fidelity bonds). It is therefore
        # the *spendable* total, not the grand total; frozen and FB amounts are
        # added back explicitly below for the wallet-wide summary and for the
        # column width.
        spendable_balance = await wallet.get_total_balance(include_fidelity_bonds=False)
        fb_balance = await wallet.get_fidelity_bond_balance(0)  # FB only in mixdepth 0
        # Calculate total frozen balance across all mixdepths (excluding FB)
        total_frozen = sum(
            u.value
            for utxos_list in wallet.utxo_cache.values()
            for u in utxos_list
            if u.frozen and not u.is_fidelity_bond
        )

        # Use the same chain-time snapshot for every bond display and the
        # footer. Spending requires locktime < MTP, not merely host expiry.
        # A failed lookup must not fall back to host time and overstate funds.
        bond_now = None
        bond_locked_total = 0
        expired_frozen = 0
        if fb_balance > 0:
            bond_now = await backend.get_median_time_past()
            for utxos in wallet.utxo_cache.values():
                for u in utxos:
                    if not u.is_fidelity_bond:
                        continue
                    if u.locktime is not None and u.locktime >= bond_now:
                        bond_locked_total += u.value
                    elif u.frozen:
                        expired_frozen += u.value

        # Calculate formatting width for branch balances
        balance_width = len(f"{spendable_balance + total_frozen:,}")

        # Show pending transactions if any
        from jmwallet.history import get_pending_transactions

        pending = get_pending_transactions(data_dir, wallet_fingerprint=wallet.wallet_fingerprint)
        if pending:
            print(f"\nPending Transactions: {len(pending)}")
            for entry in pending:
                if entry.txid:
                    print(f"  {entry.txid[:16]}... - {entry.role} - {entry.confirmations} confs")
                else:
                    print(f"  [Broadcasting...] - {entry.role}")

        # Get history info for address status (scoped to active wallet, #473)
        used_addresses = get_used_addresses(data_dir, wallet_fingerprint=wallet.wallet_fingerprint)
        history_addresses = get_address_history_types(
            data_dir,
            wallet_fingerprint=wallet.wallet_fingerprint,
            preserve_flagged_roles=True,
        )

        if extended:
            # Extended view with detailed address information. ``legacy``
            # keeps the existing layout; ``full`` renders the
            # canonical row model as pipe-aligned tables; ``compact`` is
            # the 80-column two-line variant of ``full``.
            if view == "full":
                _show_full_wallet_info(
                    wallet,
                    used_addresses,
                    history_addresses,
                    display_gap,
                    show_empty=show_empty,
                    show_fidelity_bonds=show_fidelity_bonds,
                    now=bond_now,
                )
            elif view == "compact":
                _show_compact_wallet_info(
                    wallet,
                    used_addresses,
                    history_addresses,
                    display_gap,
                    show_empty=show_empty,
                    show_fidelity_bonds=show_fidelity_bonds,
                    now=bond_now,
                )
            else:
                _show_extended_wallet_info(
                    wallet,
                    used_addresses,
                    history_addresses,
                    display_gap,
                    show_empty=show_empty,
                    balance_width=balance_width,
                    show_fidelity_bonds=show_fidelity_bonds,
                    now=bond_now,
                )
        else:
            # Balance checks must not allocate receive addresses.
            # Simple view - show UTXO breakdown, then balance per mixdepth
            if show_utxos:
                _print_categorized_utxos(wallet, now=bond_now)

            print(f"\n{colorize('Spendable Balance by Mixdepth:', ANSI_BOLD_YELLOW)}")
            md_balances = [
                await wallet.get_balance(md, include_fidelity_bonds=False)
                for md in range(wallet.mixdepth_count)
            ]
            # Right-align the sums so the ``sats`` column lines up, sizing the
            # column to the widest value so padding stays minimal for small sums.
            md_balance_width = max((len(f"{b:,}") for b in md_balances), default=0)
            # Right-align the per-mixdepth frozen amounts too, so the frozen
            # figures line up in one column across mixdepths.
            md_frozen = [
                sum(
                    u.value
                    for u in wallet.utxo_cache.get(md, [])
                    if u.frozen and not u.is_fidelity_bond
                )
                for md in range(wallet.mixdepth_count)
            ]
            frozen_width = max((len(f"{f:,}") for f in md_frozen), default=0)
            for md, balance in enumerate(md_balances):
                frozen_balance = md_frozen[md]
                # Build suffix parts (frozen first, then fidelity bonds)
                md_suffix_parts: list[str] = []
                if frozen_balance > 0:
                    md_suffix_parts.append(f"{frozen_balance:>{frozen_width},} frozen")
                if md == 0:
                    fb_balance = await wallet.get_fidelity_bond_balance(md)
                    if fb_balance > 0:
                        md_suffix_parts.append(f"{fb_balance:,} Fidelity Bonds")
                suffix = f" ({', '.join(md_suffix_parts)})" if md_suffix_parts else ""
                print(f"  Mixdepth {md}: {balance:>{md_balance_width},} sats{suffix}")

        for line in _balance_footer_lines(
            spendable_balance,
            total_frozen,
            fb_balance,
            bond_locked_total,
            expired_frozen,
            compact=view == "compact",
        ):
            print(line)
        # Basic (non-extended) view: point users to how to get a fresh receive
        # address. Printed last so it is the final actionable line of the output.
        if not extended:
            print("\nTo receive funds, reserve a fresh address: jm-wallet address new <mixdepth>")
        # Trailing blank line so the output stands out from the next prompt
        print()

    finally:
        await wallet.close()


def _print_scan_status(status: dict) -> None:
    """Pretty-print the diagnostic dict from
    ``DescriptorWalletBackend.get_wallet_scan_status``.

    Formats import timestamps without inferring historical coverage, and
    notes whether a rescan is currently in progress. Intended for ``jm-wallet info
    --scan-status`` and ``jm-wallet rescan``.
    """
    from datetime import datetime

    def _fmt_ts(ts: int | None) -> str:
        if not ts:
            return "(unknown)"
        return (
            datetime.fromtimestamp(int(ts), tz=UTC).isoformat(timespec="seconds")
            + f"  (unix {int(ts)})"
        )

    print("\nBitcoin Core wallet scan status:")
    print(f"  Transactions known to Core:    {status.get('txcount', 0):,}")
    print(f"  Wallet birthtime:              {_fmt_ts(status.get('birthtime'))}")
    print(f"  Oldest descriptor timestamp:   {_fmt_ts(status.get('oldest_descriptor_timestamp'))}")

    if status.get("scanning_in_progress"):
        progress = status.get("scan_progress")
        progress_str = f"{progress * 100:.1f}%" if progress is not None else "?"
        duration = status.get("scan_duration_s")
        duration_str = f", {duration}s elapsed" if duration else ""
        print(f"  Rescan currently running:      yes ({progress_str}{duration_str})")
    elif status.get("scanning_in_progress") is False:
        print("  Rescan currently running:      no")
    else:
        print("  Rescan currently running:      unknown (status unavailable)")
    print(
        "\n  Historical scan coverage: unknown. Descriptor timestamps reflect import "
        "boundaries, not the completion or range of later rescans."
    )


def _print_utxo_rows(utxos: list[Any]) -> None:
    """Print compact child rows with copy-ready outpoints and per-UTXO state."""
    for utxo in utxos:
        confs_display = "5+ conf" if utxo.confirmations >= 5 else f"{utxo.confirmations} conf"
        frozen_display = " [FROZEN]" if utxo.frozen else ""
        print(f"    - {utxo.outpoint}  {utxo.value:,} sats  ({confs_display}){frozen_display}")


def _elide_address(addr: str, width: int) -> str:
    """Truncate an address to exactly ``width`` chars, eliding the middle.

    Bech32m fidelity-bond addresses are longer than regular spend addresses;
    keeping both ends (prefix and checksum) while eliding the middle keeps them
    recognizable while lining up with the normal-address column.
    """
    if len(addr) <= width:
        return addr
    inner = width - 3  # reserve 3 chars for the "..."
    first = (inner + 1) // 2
    last = inner - first
    return f"{addr[:first]}...{addr[-last:]}"


def _print_categorized_utxos(wallet: WalletService, *, now: int | None = None) -> None:
    """Print the basic ``jm-wallet info`` UTXO breakdown grouped by type.

    Every funded UTXO is bucketed by its CoinJoin provenance classification
    (``cj-out``, ``cj-change``, ``deposit``, ``non-cj-change``), with one
    section per type. Fidelity bonds are excluded from those four categories
    (they are time-locked and never CoinJoin outputs) and get their own
    ``fidelity bonds`` section instead, so the sum of all sections matches the
    total wallet balance.

    Each row shows a copy-ready ``TXID:VOUT`` outpoint plus a lowercase state
    (``spendable``, ``frozen``, ``locked`` for time-locked fidelity bonds, or
    ``redeemable`` for an expired bond that is ready to be redeemed), with
    fields separated by ``|`` like the UTXO selector. Within each section,
    UTXOs are ordered like the extended view (by mixdepth, then
    external/internal branch, then derivation index), which also groups UTXOs
    sharing an address so the address is printed once and elided on
    continuation rows. Empty categories print a single ``none`` line rather
    than one ``none`` per mixdepth.
    """
    from jmwallet.wallet.models import UTXOInfo

    if now is None:
        now = int(time.time())

    # Bucket UTXOs by classification, keeping (mixdepth, utxo) pairs.
    by_category: dict[str, list[tuple[int, UTXOInfo]]] = {
        "cj-out": [],
        "cj-change": [],
        "deposit": [],
        "non-cj-change": [],
    }
    bonds: list[tuple[int, UTXOInfo]] = []
    label_cache: dict[str, str] = {}

    for md in range(wallet.mixdepth_count):
        for utxo in wallet.utxo_cache.get(md, []):
            if utxo.is_fidelity_bond:
                bonds.append((md, utxo))
                continue
            label = label_cache.get(utxo.address)
            if label is None:
                label = wallet.get_utxo_label_from_wallet(utxo.address)
                label_cache[utxo.address] = label
            by_category.setdefault(label, []).append((md, utxo))

    # Order UTXOs within each category the same way the extended view lists
    # addresses: by mixdepth, then external/internal branch, then derivation
    # index (resolved via ``address_cache``). Sorting by the address path also
    # groups UTXOs that share an address, so the address column is printed
    # once on the first row and elided on the continuation rows below.
    def _path_sort_key(item: tuple[int, UTXOInfo]) -> tuple[int, int, int]:
        md, utxo = item
        return wallet.address_cache.get(utxo.address, (md, 0, 0))

    for key in by_category:
        by_category[key].sort(key=_path_sort_key)
    bonds.sort(key=_path_sort_key)

    # Column widths so every row lines up regardless of value magnitude.
    all_utxos = [u for items in by_category.values() for _, u in items] + [u for _, u in bonds]
    normal_utxos = [u for items in by_category.values() for _, u in items]
    value_width = max((len(f"{u.value:,}") for u in all_utxos), default=9)
    md_width = max((len(f"MD {md}:") for md in range(wallet.mixdepth_count)), default=8)
    # Match the widest normal (non-bond) address so long fidelity-bond
    # addresses are elided down to the same column as ordinary UTXOs.
    addr_width = max((len(u.address) for u in normal_utxos), default=42)
    # Fixed-width confs/state columns so outpoints align in their own column.
    confs_width = max(
        (len("5+ conf" if u.confirmations >= 5 else f"{u.confirmations} conf") for u in all_utxos),
        default=len("5+ conf"),
    )
    # Widest state label (``redeemable``) so outpoints stay aligned in their
    # own column for every row, including expired fidelity bonds.
    state_width = max(len(s) for s in ("spendable", "frozen", "locked", "redeemable"))

    sections: list[tuple[str, list[tuple[int, UTXOInfo]]]] = [
        ("cj-out UTXOs:", by_category["cj-out"]),
        ("cj-change UTXOs:", by_category["cj-change"]),
        ("deposit UTXOs:", by_category["deposit"]),
        ("reg-change UTXOs:", by_category["non-cj-change"]),
        ("fidelity bonds:", bonds),
    ]

    for title, items in sections:
        print(f"\n{colorize(title, ANSI_BOLD_CYAN)}")
        if not items:
            print("  none")
            continue
        last_md: int | None = None
        last_addr: str | None = None
        for md, utxo in items:
            if md == last_md and utxo.address == last_addr:
                addr_field = ""
            else:
                addr_field = _elide_address(utxo.address, addr_width)
            confs_display = "5+ conf" if utxo.confirmations >= 5 else f"{utxo.confirmations} conf"
            if utxo.frozen:
                state = "frozen"
            elif utxo.is_fidelity_bond and utxo.locktime is not None and utxo.locktime >= now:
                state = "locked"
            elif utxo.is_fidelity_bond:
                # Expired bond: still redeemable via the bond redeem flow, not
                # a regular spendable UTXO.
                state = "redeemable"
            else:
                state = "spendable"
            md_label = colorize(f"MD {md}:".ljust(md_width), ANSI_CYAN)
            print(
                f"  {md_label} {addr_field:<{addr_width}} | "
                f"{utxo.value:>{value_width},} sats | "
                f"{confs_display:<{confs_width}} | {state:<{state_width}} | "
                f"{utxo.outpoint}"
            )
            last_md = md
            last_addr = utxo.address


def _print_branch_addresses(
    addresses: list,  # list[AddressInfo] - avoid import cycle at module top
    pending_addresses: set[str],
    show_empty: bool = False,
    new_address_limit: int = 6,
    balance_width: int = 10,
) -> tuple[int, int]:
    """Print addresses for one wallet branch and return (total_balance, hidden_count).

    When ``show_empty`` is False, addresses with zero balance are skipped
    with two exceptions:

    * Up to ``new_address_limit`` unused ``new`` addresses are displayed so
      users (especially in the TUI) can pick multiple fresh receive
      addresses without dropping to ``--show-empty`` (see issue #463).
    * ``reserved`` (set-aside/handed-out) addresses are always shown, with
      their label, so the user can see what they gave out.

    ``used-empty`` and ``flagged`` empty entries are always hidden in this
    mode because they are not safe to reuse and only add noise.

    Total balance is computed over all addresses (even skipped ones) so
    balance display remains accurate. ``hidden_count`` counts addresses
    that were omitted from the output because they were empty.

    Funded addresses are followed by one compact child row per UTXO. This keeps
    the address row readable while exposing copy-ready ``TXID:VOUT`` values.
    """

    total_balance = 0
    hidden = 0
    empty_new_shown = 0

    for addr_info in addresses:
        total_balance += addr_info.balance

        # Filter empty addresses unless explicitly requested.
        if not show_empty and addr_info.balance == 0:
            if addr_info.status == "reserved":
                # Set-aside/handed-out addresses are always shown (with their
                # label) even when empty, so the user can see what they gave
                # out and never accidentally reuse it.
                pass
            elif addr_info.status == "new" and empty_new_shown < new_address_limit:
                empty_new_shown += 1
            else:
                # Unsafe-to-reuse (used-empty/flagged) and surplus empty
                # addresses are omitted from the default view; still count
                # them so the "hidden" summary stays accurate.
                hidden += 1
                continue

        status_display: str = addr_info.status
        # For reused addresses keep the underlying UTXO classification visible
        # (issue #564): show e.g. "deposit (reused)" instead of just "reused".
        base_status = getattr(addr_info, "base_status", None)
        if addr_info.status == "reused" and base_status:
            status_display = f"{base_status} (reused)"
        label = getattr(addr_info, "label", "")
        if label:
            status_display += f' "{label}"'
        if addr_info.address in pending_addresses:
            status_display += " (pending)"
        elif addr_info.has_unconfirmed:
            status_display += " (unconfirmed)"

        unit_suffix = " sats"
        unit_suffix_width = len(unit_suffix)

        balance_unit = f"{addr_info.balance:,}{unit_suffix}"
        print(
            f"{addr_info.path:<24}{addr_info.address:<44}"
            f"{balance_unit:>{balance_width + unit_suffix_width}}  {status_display}"
        )
        _print_utxo_rows(addr_info.utxos)

    return total_balance, hidden


def _fidelity_bond_hidden_notice_parts(
    bond_addresses: list[AddressInfo], coin_type: int, *, now: int | None = None
) -> tuple[str, str] | None:
    """``(base, hint)`` parts of the notice standing in for the hidden bond table.

    Only funded bonds (balance > 0) count — an unfunded or fully redeemed
    bond address hides nothing, so ``None`` is returned and no notice
    appears at all. Funded bonds are split into active (locktime still
    running) and expired (redeemable); the total value is included so
    the page's balances stay reconcilable even though the branch and
    mixdepth totals exclude the hidden bonds.

    The ``full`` view joins the parts with ``" - "`` into a single line
    (:func:`_fidelity_bond_hidden_notice`); the ``compact`` view prints
    the hint indented on a second line to stay within 80 columns.
    """
    from jmwallet.wallet.constants import FIDELITY_BOND_BRANCH

    if now is None:
        now = int(time.time())
    active = sum(
        1 for a in bond_addresses if a.balance > 0 and a.locktime is not None and a.locktime >= now
    )
    expired = sum(
        1 for a in bond_addresses if a.balance > 0 and (a.locktime is None or a.locktime < now)
    )
    if active + expired == 0:
        return None
    counts = ", ".join(
        part
        for part in (
            f"{active} active" if active else "",
            f"{expired} expired" if expired else "",
        )
        if part
    )
    total = sum(a.balance for a in bond_addresses)
    bond_path = f"m/84'/{coin_type}'/0'/{FIDELITY_BOND_BRANCH}"
    base = (
        f"{colorize('fidelity bond addr.', ANSI_CYAN)}  {bond_path}  hidden "
        f"({counts}, {total:,} sats)"
    )
    hint = "set wallet.info_show_fidelity_bonds = true in config.toml to show"
    return base, hint


def _fidelity_bond_hidden_notice(
    bond_addresses: list[AddressInfo], coin_type: int, *, now: int | None = None
) -> str | None:
    """One-line notice standing in for the hidden fidelity bond table.

    Shown when ``wallet.info_show_fidelity_bonds`` is false so the user
    knows the wallet holds bonds and where to re-enable the table. See
    :func:`_fidelity_bond_hidden_notice_parts` for the counting rules.
    """
    parts = _fidelity_bond_hidden_notice_parts(bond_addresses, coin_type, now=now)
    if parts is None:
        return None
    return f"{parts[0]} - {parts[1]}"


def _show_extended_wallet_info(
    wallet: WalletService,
    used_addresses: set[str],
    history_addresses: dict[str, str],
    gap_limit: int,
    show_empty: bool = False,
    balance_width: int = 10,
    show_fidelity_bonds: bool = True,
    *,
    now: int | None = None,
) -> None:
    """
    Display extended wallet information with detailed address listings.

    Mirrors the reference implementation's output format:
    - Shows zpub for each mixdepth (BIP84 native segwit format)
    - Lists external and internal addresses with derivation paths
    - Shows address status (deposit, cj-out, cj-change, non-cj-change, new, etc.)
    - Shows balance per address and per branch

    When ``show_empty`` is False (the default), addresses with zero balance
    are hidden to keep the output readable on long-running wallets. The
    first unused "new" address of each branch is still displayed so the
    user has a fresh receive address at a glance, and the number of
    hidden entries is printed as a summary line.

    ``show_fidelity_bonds=False`` (``wallet.info_show_fidelity_bonds``)
    drops the fidelity bond block of mixdepth 0. The bond addresses are
    still fetched so a one-line notice can point at funded hidden bonds
    instead of hiding them silently.
    """
    from jmcore.timenumber import format_locktime_date

    from jmwallet.history import get_pending_transactions
    from jmwallet.wallet.service import FIDELITY_BOND_BRANCH

    if now is None:
        now = int(time.time())

    # Print legend for address statuses
    print(f"\n{colorize('Address status legend:', ANSI_BOLD_WHITE)}")
    print("  new           - Unused, safe for receiving")
    print("  deposit       - Address with funds from internal or external sources")
    print("  cj-out        - CoinJoin output (mixed funds)")
    print("  cj-change     - Change output from a CoinJoin (deanonymising, keep separate)")
    print("  non-cj-change - Regular change (not from CoinJoin)")
    print("  (reused)      - Appended when paid to more than once (privacy warning; avoid reuse)")
    print('  reserved      - Previously issued or set aside (label in "quotes"); do not reuse')
    print("  used-empty    - Previously used, now empty (do not reuse)")
    print("  flagged       - Shared with peers but tx failed (do not reuse)")
    print()

    # Get pending transactions to mark addresses (scoped to active wallet, #473)
    pending_txs = get_pending_transactions(
        wallet.data_dir, wallet_fingerprint=wallet.wallet_fingerprint
    )
    pending_addresses = set()
    for entry in pending_txs:
        if entry.destination_address:
            pending_addresses.add(entry.destination_address)
        if entry.change_address:
            pending_addresses.add(entry.change_address)

    print("-" * 89)
    for md in range(wallet.mixdepth_count):
        # Get account zpub (BIP84 format for native segwit)
        zpub = wallet.get_account_zpub(md)

        print()  # Visual separator before mixdepth output

        print(f"{colorize(f'Mixdepth {md}', ANSI_BOLD_CYAN)}\t{zpub}")

        # External addresses (receive / deposit)
        ext_addresses = wallet.get_address_info_for_mixdepth(
            md, 0, gap_limit, used_addresses, history_addresses
        )
        # Get the external branch zpub path
        ext_path = f"m/84'/{0 if wallet.network == 'mainnet' else 1}'/{md}'/0"
        print(f"{colorize('external addresses', ANSI_CYAN)}\t{ext_path}\t{zpub}")

        ext_balance = 0
        ext_balance, ext_hidden = _print_branch_addresses(
            ext_addresses,
            pending_addresses,
            show_empty=show_empty,
            balance_width=balance_width,
        )

        # Calculate frozen balance for external branch (change=0)
        ext_frozen = sum(
            u.value
            for u in wallet.utxo_cache.get(md, [])
            if u.frozen
            and not u.is_fidelity_bond
            and wallet.address_cache.get(u.address, (None, None, None))[1] == 0
        )

        if ext_hidden:
            print(
                f"\t\t\t({ext_hidden} empty addresses hidden; "
                f"to display use CLI and pass --show-empty)"
            )
        print(f"Balance: {ext_balance:,} sats (spendable: {ext_balance - ext_frozen:,} sats)")

        # Internal addresses (change / CJ output)
        int_addresses = wallet.get_address_info_for_mixdepth(
            md, 1, gap_limit, used_addresses, history_addresses
        )
        int_path = f"m/84'/{0 if wallet.network == 'mainnet' else 1}'/{md}'/1"
        print(f"{colorize('internal addresses', ANSI_CYAN)}\t{int_path}")

        int_balance, int_hidden = _print_branch_addresses(
            int_addresses,
            pending_addresses,
            show_empty=show_empty,
            balance_width=balance_width,
        )

        # Calculate frozen balance for internal branch (change=1)
        int_frozen = sum(
            u.value
            for u in wallet.utxo_cache.get(md, [])
            if u.frozen
            and not u.is_fidelity_bond
            and wallet.address_cache.get(u.address, (None, None, None))[1] == 1
        )

        if int_hidden:
            print(
                f"\t\t\t({int_hidden} empty addresses hidden; "
                f"to display use CLI and pass --show-empty)"
            )
        print(f"Balance: {int_balance:,} sats (spendable: {int_balance - int_frozen:,} sats)")

        # Fidelity bond addresses (only for mixdepth 0). Fetched even when
        # the branch is hidden (wallet.info_show_fidelity_bonds=false) so a
        # one-line notice can point at funded bonds instead of hiding them
        # silently.
        bond_addresses: list = []  # Initialize for type checker
        if md == 0:
            bond_addresses = wallet.get_fidelity_bond_addresses_info(gap_limit)

        # Fidelity bond branch (only for mixdepth 0)
        if md == 0 and show_fidelity_bonds:
            if bond_addresses:
                bond_path = (
                    f"m/84'/{0 if wallet.network == 'mainnet' else 1}'/0'/{FIDELITY_BOND_BRANCH}"
                )
                print(f"{colorize('fidelity bond addresses', ANSI_CYAN)}\t{bond_path}\t{zpub}")

                bond_balance = 0
                bond_locked = 0  # Locked balance (not yet expired)
                for addr_info in bond_addresses:
                    bond_balance += addr_info.balance
                    is_locked = addr_info.locktime is not None and addr_info.locktime >= now
                    if is_locked:
                        bond_locked += addr_info.balance

                    # Show locktime as date for bonds
                    locktime_str = ""
                    if addr_info.locktime:
                        locktime_str = format_locktime_date(addr_info.locktime)
                        if is_locked:
                            locktime_str += " [FB TIME-LOCKED]"
                        else:
                            locktime_str += " [FB EXPIRED]"

                    print(
                        f"{addr_info.path:<24}\t{addr_info.address}\t"
                        f"{addr_info.balance:,} sats\t{locktime_str}"
                    )
                    _print_utxo_rows(addr_info.utxos)

                # Show bond balance with detailed breakdown
                expired_balance = bond_balance - bond_locked

                if bond_locked > 0 and expired_balance > 0:
                    print(
                        f"Balance: {bond_balance:,} sats "
                        f"({bond_locked:,} time-locked + {expired_balance:,} expired) "
                        f"(redeemable: {expired_balance:,} sats)"
                    )
                elif bond_locked > 0:
                    print(
                        f"Balance: {bond_balance:,} sats "
                        f"({bond_locked:,} time-locked) "
                        f"(redeemable: 0 sats)"
                    )
                else:
                    print(
                        f"Balance: {bond_balance:,} sats "
                        f"({expired_balance:,} expired) "
                        f"(redeemable: {expired_balance:,} sats)"
                    )

        # With the branch hidden, a one-line notice stands in its place so
        # funded bonds do not vanish silently (and the reduced totals below
        # can be reconciled via the notice's sats sum).
        if md == 0 and not show_fidelity_bonds:
            notice = _fidelity_bond_hidden_notice(
                bond_addresses, 0 if wallet.network == "mainnet" else 1, now=now
            )
            if notice is not None:
                print()
                print(notice)

        # Total balance for mixdepth with spendable calculation
        total_md_balance = ext_balance + int_balance
        spendable_md = (ext_balance - ext_frozen) + (int_balance - int_frozen)

        # For mixdepth 0, add FB balance to total (FBs are not spendable) —
        # only when the branch is actually shown, so the displayed branch
        # balances keep adding up to the mixdepth total when bonds are hidden.
        if md == 0 and show_fidelity_bonds and bond_addresses:
            total_md_balance += sum(addr_info.balance for addr_info in bond_addresses)

        md_label = colorize(f"Balance for mixdepth {md}:", ANSI_CYAN)
        print(f"{md_label}\t{total_md_balance:,} sats (spendable: {spendable_md:,} sats)")
        print("-" * 89)


def _show_full_wallet_info(
    wallet: WalletService,
    used_addresses: set[str],
    history_addresses: dict[str, str],
    gap_limit: int,
    show_empty: bool = False,
    show_fidelity_bonds: bool = True,
    *,
    now: int | None = None,
) -> None:
    """Render the ``full`` extended view via the canonical row model.

    Uses the same data sources as the legacy extended view
    (:func:`_show_extended_wallet_info`), but all layout is delegated to the
    row model (:mod:`jmwallet.wallet.rows`) and the pipe-aligned renderer
    (:mod:`jmwallet.cli.info_render`): one line per UTXO, exact confirmation
    counts, explicit ``spendable`` state, and the display-level
    ``reg-change`` label. This function only orchestrates: it fetches the
    address lists, builds rows, and prints what the renderer returns.

    ``show_fidelity_bonds=False`` (``wallet.info_show_fidelity_bonds``)
    drops the fidelity bond branch; the addresses are still fetched so a
    one-line notice can point at funded hidden bonds instead of hiding
    them silently, and the legend loses its fb-a/fb-x tags and the lock
    state row.
    """
    from jmwallet.cli.info_render import (
        BRANCH_NAME_WIDTH,
        compute_widths,
        render_branch_summary,
        render_branch_table,
        render_hidden_note,
        render_legend,
        render_mixdepth_summary,
        separator_width,
    )
    from jmwallet.history import get_pending_transactions
    from jmwallet.wallet.constants import FIDELITY_BOND_BRANCH
    from jmwallet.wallet.rows import (
        EXTERNAL_BRANCH,
        INTERNAL_BRANCH,
        BranchSummaryRow,
        HiddenRow,
        Row,
        UtxoRow,
        build_branch_rows,
        summarize_branch,
        summarize_mixdepth,
    )

    if now is None:
        now = int(time.time())

    for line in render_legend(show_fidelity_bonds=show_fidelity_bonds):
        print(line)

    # Get pending transactions to mark addresses (scoped to active wallet,
    # #473) -- same source as the legacy view.
    pending_txs = get_pending_transactions(
        wallet.data_dir, wallet_fingerprint=wallet.wallet_fingerprint
    )
    pending_addresses: set[str] = set()
    for entry in pending_txs:
        if entry.destination_address:
            pending_addresses.add(entry.destination_address)
        if entry.change_address:
            pending_addresses.add(entry.change_address)

    coin_type = 0 if wallet.network == "mainnet" else 1

    # Pass 1: fetch the addresses and build the row model for every branch,
    # so the amount column width can be global across all tables (the `sats`
    # edge lines up in every mixdepth).
    plan: list[tuple[int, str, list[tuple[int, str, str, list[Row]]]]] = []
    # md -> one-line notice standing in for the hidden fidelity bond table
    hidden_fb_notices: dict[int, str] = {}
    for md in range(wallet.mixdepth_count):
        branches: list[tuple[int, str, str, list[Row]]] = []
        # Fidelity bond branch first (only for mixdepth 0): bonds are
        # fundamentally different from the day-to-day addresses, so they
        # read better up front than wedged between the regular branches.
        # Fetched even when hidden (wallet.info_show_fidelity_bonds=false)
        # so the notice can count funded bonds instead of hiding them
        # silently.
        if md == 0:
            bond_addresses = wallet.get_fidelity_bond_addresses_info(gap_limit)
            if show_fidelity_bonds and bond_addresses:
                bond_path = f"m/84'/{coin_type}'/0'/{FIDELITY_BOND_BRANCH}"
                bond_rows = build_branch_rows(
                    bond_addresses,
                    mixdepth=md,
                    branch=FIDELITY_BOND_BRANCH,
                    pending_addresses=pending_addresses,
                    show_empty=show_empty,
                    now=now,
                )
                branches.append((FIDELITY_BOND_BRANCH, "fidelity bond addr.", bond_path, bond_rows))
            elif not show_fidelity_bonds:
                notice = _fidelity_bond_hidden_notice(bond_addresses, coin_type, now=now)
                if notice is not None:
                    hidden_fb_notices[md] = notice

        # External addresses (receive / deposit), then internal (change /
        # CJ output) -- same order and header format as the legacy view.
        for branch, branch_name in (
            (EXTERNAL_BRANCH, "external addresses"),
            (INTERNAL_BRANCH, "internal addresses"),
        ):
            addresses = wallet.get_address_info_for_mixdepth(
                md, branch, gap_limit, used_addresses, history_addresses
            )
            branch_path = f"m/84'/{coin_type}'/{md}'/{branch}"
            rows = build_branch_rows(
                addresses,
                mixdepth=md,
                branch=branch,
                pending_addresses=pending_addresses,
                show_empty=show_empty,
            )
            branches.append((branch, branch_name, branch_path, rows))

        # Get account zpub (BIP84 format for native segwit)
        plan.append((md, wallet.get_account_zpub(md), branches))

    # Global amount-column width over the regular branches only; the
    # fidelity-bond raster is fully independent and sizes its own amount
    # column from the bond rows.
    num_width = max(
        (
            len(f"{row.utxo.value:,}")
            for _, _, md_branches in plan
            for branch, _, _, rows in md_branches
            if branch != FIDELITY_BOND_BRANCH
            for row in rows
            if isinstance(row, UtxoRow)
        ),
        default=1,
    )
    fb_num_width = max(
        (
            len(f"{row.utxo.value:,}")
            for _, _, md_branches in plan
            for branch, _, _, rows in md_branches
            if branch == FIDELITY_BOND_BRANCH
            for row in rows
            if isinstance(row, UtxoRow)
        ),
        default=1,
    )

    # No per-table hidden-address notes in the full view (they interrupt the
    # table flow): pull the HiddenRows out of the plan and aggregate them
    # into a single note at the end of the page.
    hidden_total = 0
    for _md, _zpub, md_branches in plan:
        for i, (branch, branch_name, branch_path, rows) in enumerate(md_branches):
            visible_rows: list[Row] = []
            for row in rows:
                if isinstance(row, HiddenRow):
                    hidden_total += row.hidden_count
                else:
                    visible_rows.append(row)
            md_branches[i] = (branch, branch_name, branch_path, visible_rows)

    # Global column alignment: every regular branch table on the page uses
    # the same width vector, so all pipe columns line up across mixdepths.
    # Fidelity-bond tables keep their own fully independent raster (wider
    # addresses, fb-date, own amount width).
    regular_widths = compute_widths(
        [
            row
            for _, _, md_branches in plan
            for branch, _, _, rows in md_branches
            if branch != FIDELITY_BOND_BRANCH
            for row in rows
        ],
        fidelity_bond=False,
        num_width=num_width,
    )
    fb_widths = compute_widths(
        [
            row
            for _, _, md_branches in plan
            for branch, _, _, rows in md_branches
            if branch == FIDELITY_BOND_BRANCH
            for row in rows
        ],
        fidelity_bond=True,
        num_width=fb_num_width,
    )

    # Every dashed line on the page shares one length: the widest table
    # separator. Shorter table separators are right-extended with dashes
    # (sep_width below); the page separators print at this width.
    page_width = separator_width(regular_widths)
    if any(
        branch == FIDELITY_BOND_BRANCH
        for _, _, md_branches in plan
        for branch, _, _, _ in md_branches
    ):
        page_width = max(page_width, separator_width(fb_widths))

    # Pass 2: render. Header names pad to a common width (fixed padding
    # instead of unpredictable terminal tab stops), so the derivation paths
    # line up; the account zpub appears once per mixdepth, in the external
    # branch header.
    print("-" * page_width)
    for md, zpub, md_branches in plan:
        print()  # Visual separator before mixdepth output
        print(colorize(f"Mixdepth {md}", ANSI_BOLD_CYAN))

        # The hidden fidelity bond table is replaced by a one-line notice
        # exactly where the table would be (before the regular branches).
        if md in hidden_fb_notices:
            print()
            print(hidden_fb_notices[md])

        branch_summaries: list[BranchSummaryRow] = []
        for branch, branch_name, branch_path, rows in md_branches:
            print()  # Visual separator before each branch block
            padded_name = branch_name.ljust(BRANCH_NAME_WIDTH)
            header = f"{colorize(padded_name, ANSI_CYAN)}  {branch_path}"
            # The external branch header carries the account zpub (legacy).
            if branch == EXTERNAL_BRANCH:
                header += f"  {zpub}"
            print(header)

            for line in render_branch_table(
                rows,
                fidelity_bond=branch == FIDELITY_BOND_BRANCH,
                num_width=fb_num_width if branch == FIDELITY_BOND_BRANCH else num_width,
                widths=fb_widths if branch == FIDELITY_BOND_BRANCH else regular_widths,
                sep_width=page_width,
            ):
                print(line)
            summary = summarize_branch(rows, mixdepth=md, branch=branch, now=now)
            branch_summaries.append(summary)
            print(render_branch_summary(summary))

        print(render_mixdepth_summary(summarize_mixdepth(branch_summaries, mixdepth=md)))
        print("-" * page_width)

    if hidden_total > 0:
        # Single aggregated hidden-address note for the whole page.
        print(render_hidden_note(hidden_total))


def _show_compact_wallet_info(
    wallet: WalletService,
    used_addresses: set[str],
    history_addresses: dict[str, str],
    gap_limit: int,
    show_empty: bool = False,
    show_fidelity_bonds: bool = True,
    *,
    now: int | None = None,
) -> None:
    """Render the ``compact`` extended view (80-column, ``--view compact``).

    Same data sources and row model as :func:`_show_full_wallet_info`; only
    the renderer differs (:mod:`jmwallet.cli.info_compact`): two lines per
    UTXO with the full, copyable outpoint on the detail line. This function
    only orchestrates: it fetches the address lists, builds rows, strips
    hidden rows into the aggregated note, and prints the page.

    ``show_fidelity_bonds=False`` (``wallet.info_show_fidelity_bonds``)
    drops the fidelity bond branch; the addresses are still fetched so a
    two-line notice can point at funded hidden bonds instead of hiding
    them silently. The legend keeps its fb-a/fb-x vocabulary whenever the
    corresponding bond state is visible or funded, so both unfunded rows
    and the balance footer (which always counts hidden bond funds) stay explained.
    """
    from jmwallet.cli.info_compact import render_compact_page
    from jmwallet.history import get_pending_transactions
    from jmwallet.wallet.constants import FIDELITY_BOND_BRANCH
    from jmwallet.wallet.rows import (
        EXTERNAL_BRANCH,
        INTERNAL_BRANCH,
        HiddenRow,
        Row,
        build_branch_rows,
    )

    # One time snapshot for the whole page (bond existence, row states,
    # summaries, notices) -- same as the full view.
    if now is None:
        now = int(time.time())

    # Get pending transactions to mark addresses (scoped to active wallet,
    # #473) -- same source as the other views.
    pending_txs = get_pending_transactions(
        wallet.data_dir, wallet_fingerprint=wallet.wallet_fingerprint
    )
    pending_addresses: set[str] = set()
    for entry in pending_txs:
        if entry.destination_address:
            pending_addresses.add(entry.destination_address)
        if entry.change_address:
            pending_addresses.add(entry.change_address)

    coin_type = 0 if wallet.network == "mainnet" else 1

    # Pass 1: fetch the addresses and build the row model for every branch
    # (same plan shape as the full view, minus the account zpub).
    plan: list[tuple[int, list[tuple[int, str, str, list[Row]]]]] = []
    # md -> (base, hint) notice parts standing in for the hidden bond table.
    hidden_fb_notices: dict[int, tuple[str, str]] = {}
    # Bond-state existence for the legend, from the unfiltered wallet data:
    # the page references bond funds even when the branch is hidden (notice,
    # balance footer). Visible unfunded bonds also carry fb-a/fb-x tags,
    # so their vocabulary must remain explained before funding and after redemption.
    has_locked_bond = False
    has_expired_bond = False
    for md in range(wallet.mixdepth_count):
        branches: list[tuple[int, str, str, list[Row]]] = []
        # Fidelity bond branch first (only for mixdepth 0); fetched even
        # when hidden so the notice can count funded bonds instead of
        # hiding them silently.
        if md == 0:
            bond_addresses = wallet.get_fidelity_bond_addresses_info(gap_limit)
            has_locked_bond = any(
                (show_fidelity_bonds or a.balance > 0)
                and a.locktime is not None
                and a.locktime >= now
                for a in bond_addresses
            )
            has_expired_bond = any(
                (show_fidelity_bonds or a.balance > 0) and (a.locktime is None or a.locktime < now)
                for a in bond_addresses
            )
            if show_fidelity_bonds and bond_addresses:
                bond_path = f"m/84'/{coin_type}'/0'/{FIDELITY_BOND_BRANCH}"
                bond_rows = build_branch_rows(
                    bond_addresses,
                    mixdepth=md,
                    branch=FIDELITY_BOND_BRANCH,
                    pending_addresses=pending_addresses,
                    show_empty=show_empty,
                    now=now,
                )
                branches.append((FIDELITY_BOND_BRANCH, "fidelity bond addr.", bond_path, bond_rows))
            elif not show_fidelity_bonds:
                notice_parts = _fidelity_bond_hidden_notice_parts(
                    bond_addresses, coin_type, now=now
                )
                if notice_parts is not None:
                    hidden_fb_notices[md] = notice_parts

        # External addresses (receive / deposit), then internal (change /
        # CJ output) -- same order as the full and legacy views.
        for branch, branch_name in (
            (EXTERNAL_BRANCH, "external addresses"),
            (INTERNAL_BRANCH, "internal addresses"),
        ):
            addresses = wallet.get_address_info_for_mixdepth(
                md, branch, gap_limit, used_addresses, history_addresses
            )
            branch_path = f"m/84'/{coin_type}'/{md}'/{branch}"
            rows = build_branch_rows(
                addresses,
                mixdepth=md,
                branch=branch,
                pending_addresses=pending_addresses,
                show_empty=show_empty,
            )
            branches.append((branch, branch_name, branch_path, rows))

        plan.append((md, branches))

    # Pull the HiddenRows out of the plan and aggregate them into a single
    # note at the end of the page (same as the full view).
    hidden_total = 0
    for _md, md_branches in plan:
        for i, (branch, branch_name, branch_path, rows) in enumerate(md_branches):
            visible_rows: list[Row] = []
            for row in rows:
                if isinstance(row, HiddenRow):
                    hidden_total += row.hidden_count
                else:
                    visible_rows.append(row)
            md_branches[i] = (branch, branch_name, branch_path, visible_rows)

    for line in render_compact_page(
        plan,
        hidden_fb_notices=hidden_fb_notices,
        hidden_total=hidden_total,
        now=now,
        has_locked_bond=has_locked_bond,
        has_expired_bond=has_expired_bond,
    ):
        print(line)


@app.command("verify-password")
def verify_password(
    ctx: typer.Context,
    mnemonic_file: Annotated[
        Path,
        typer.Option(
            "--mnemonic-file",
            "-f",
            help="Path to encrypted mnemonic file",
            envvar="MNEMONIC_FILE",
        ),
    ],
    password: Annotated[
        str | None,
        typer.Option(
            "--password",
            "-p",
            help="Password to verify. If not provided, read from MNEMONIC_PASSWORD env or prompt.",
            envvar="MNEMONIC_PASSWORD",
        ),
    ] = None,
    prompt: Annotated[
        bool,
        typer.Option(
            "--prompt/--no-prompt",
            help="Prompt for password if not provided via flag/env.",
        ),
    ] = True,
) -> None:
    """Verify that a password can decrypt an encrypted mnemonic file.

    Exits with status 0 if the password is correct, 1 otherwise.
    Intended for scripting (e.g. the TUI) to validate a password before
    storing it in config.toml. No mnemonic content is printed.
    """
    # Recent Typer versions vendor Click, so the enum's identity is not shared.
    source = ctx.get_parameter_source("password")
    if source is not None and source.name == "COMMANDLINE":
        typer.echo(
            "WARNING: Passing a password on the command line can expose it to other users.",
            err=True,
        )

    if not mnemonic_file.exists():
        print(f"Error: Mnemonic file not found: {mnemonic_file}")
        raise typer.Exit(1)

    # Detect plaintext wallets up front: there is nothing to verify.
    try:
        data = mnemonic_file.read_bytes()
        text = data.decode("utf-8")
        words = text.strip().split()
        if len(words) in (12, 15, 18, 21, 24) and all(w.isalpha() for w in words):
            print("Mnemonic file is not encrypted; no password to verify.")
            raise typer.Exit(2)
    except UnicodeDecodeError:
        pass

    if not password and prompt:
        password = typer.prompt("Enter password to verify", hide_input=True)

    if not password:
        print("Error: No password provided.")
        raise typer.Exit(1)

    try:
        load_mnemonic_file(mnemonic_file, password)
    except ValueError as e:
        # Wrong password or corrupt file -- do not leak details.
        msg = str(e).lower()
        if "decryption failed" in msg or "wrong password" in msg:
            print("Password is INCORRECT")
        else:
            print(f"Error: {e}")
        raise typer.Exit(1)
    except FileNotFoundError as e:
        print(f"Error: {e}")
        raise typer.Exit(1)

    print("Password is CORRECT")


@app.command()
def validate(
    mnemonic_file: Annotated[
        Path | None,
        typer.Option("--mnemonic-file", "-f", help="Path to mnemonic file", envvar="MNEMONIC_FILE"),
    ] = None,
) -> None:
    """Validate a mnemonic phrase.

    Provide a mnemonic via --mnemonic-file, the MNEMONIC environment variable,
    or enter it interactively when prompted.
    """
    import os

    mnemonic: str = ""

    if mnemonic_file:
        try:
            mnemonic = load_mnemonic_file(mnemonic_file)
        except ValueError as e:
            if "encrypted" in str(e).lower():
                # File is encrypted, prompt for password
                password = typer.prompt("Enter password to decrypt mnemonic file", hide_input=True)
                try:
                    mnemonic = load_mnemonic_file(mnemonic_file, password)
                except (FileNotFoundError, ValueError) as e2:
                    print(f"Error: {e2}")
                    raise typer.Exit(1)
            else:
                print(f"Error: {e}")
                raise typer.Exit(1)
        except FileNotFoundError as e:
            print(f"Error: {e}")
            raise typer.Exit(1)
    else:
        env_mnemonic = os.environ.get("MNEMONIC")
        if env_mnemonic:
            mnemonic = env_mnemonic.strip()
        else:
            mnemonic = typer.prompt("Enter mnemonic to validate", hide_input=True)

    if validate_mnemonic(mnemonic):
        print("Mnemonic is VALID")
        word_count = len(mnemonic.strip().split())
        print(f"Word count: {word_count}")
    else:
        print("Mnemonic is INVALID")
        raise typer.Exit(1)


@app.command()
def showseed(
    ctx: typer.Context,
    mnemonic_file: Annotated[
        Path,
        typer.Option(
            "--mnemonic-file",
            "-f",
            help="Path to the mnemonic file",
            envvar="MNEMONIC_FILE",
        ),
    ],
    password: Annotated[
        str | None,
        typer.Option(
            "--password",
            "-p",
            help=(
                "Password for an encrypted mnemonic file. If not given, the "
                "MNEMONIC_PASSWORD env var is used, otherwise an interactive "
                "prompt is shown."
            ),
            envvar="MNEMONIC_PASSWORD",
        ),
    ] = None,
    numbered: Annotated[
        bool,
        typer.Option(
            "--numbered/--no-numbered",
            help="Print each seed word on its own line, prefixed with its index.",
        ),
    ] = True,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            help="Skip the interactive 'Are you sure?' confirmation. Use with care.",
        ),
    ] = False,
) -> None:
    """Display the BIP39 seed words (mnemonic) of an existing wallet.

    Reads the encrypted ``.mnemonic`` file produced by ``jm-wallet generate``
    (or any compatible wallet) and prints the seed words to stdout.

    SECURITY:
    - The seed words give full control over all funds. Never share them, never
      type them into a website, never store them in cloud sync.
    - Only run this command in a private setting. Output goes to stdout in
      plaintext; redirect carefully.
    - The password is required when the mnemonic file is encrypted.
    """
    # Recent Typer versions vendor Click, so the enum's identity is not shared.
    source = ctx.get_parameter_source("password")
    if source is not None and source.name == "COMMANDLINE":
        typer.echo(
            "WARNING: Passing a password on the command line can expose it to other users.",
            err=True,
        )

    if not mnemonic_file.exists():
        print(f"Error: Mnemonic file not found: {mnemonic_file}")
        raise typer.Exit(1)

    # Try plaintext load first; if encrypted, prompt for / use password.
    try:
        mnemonic = load_mnemonic_file(mnemonic_file)
    except ValueError as e:
        if "encrypted" in str(e).lower():
            if not password:
                password = typer.prompt("Enter password to decrypt mnemonic file", hide_input=True)
            try:
                mnemonic = load_mnemonic_file(mnemonic_file, password)
            except ValueError as e2:
                msg = str(e2).lower()
                if "decryption failed" in msg or "wrong password" in msg:
                    print("Error: Incorrect password.")
                else:
                    print(f"Error: {e2}")
                raise typer.Exit(1)
            except FileNotFoundError as e2:
                print(f"Error: {e2}")
                raise typer.Exit(1)
        else:
            print(f"Error: {e}")
            raise typer.Exit(1)
    except FileNotFoundError as e:
        print(f"Error: {e}")
        raise typer.Exit(1)

    if not yes:
        # Interactive guard so seed words are never accidentally splashed on
        # a shared terminal (e.g. when the user mistypes another command).
        confirm = typer.confirm(
            "About to print the BIP39 seed words to stdout. "
            "Are you in a private setting and sure you want to continue?",
            default=False,
        )
        if not confirm:
            print("Aborted.")
            raise typer.Exit(1)

    words = mnemonic.strip().split()

    typer.secho(
        "WARNING: Anyone with these words can spend all your funds. "
        "Do not share them, photograph them, or paste them into any website.",
        fg=typer.colors.RED,
        bold=True,
        err=True,
    )

    if numbered:
        for i, word in enumerate(words, start=1):
            print(f"{i:2d}. {word}")
    else:
        print(mnemonic.strip())


@app.command()
def rescan(
    mnemonic_file: Annotated[
        Path | None,
        typer.Option("--mnemonic-file", "-f", help="Path to mnemonic file", envvar="MNEMONIC_FILE"),
    ] = None,
    prompt_bip39_passphrase: Annotated[
        bool,
        typer.Option(
            "--prompt-bip39-passphrase",
            help="Prompt for BIP39 passphrase interactively",
        ),
    ] = False,
    network: Annotated[str | None, typer.Option("--network", "-n", help="Bitcoin network")] = None,
    rpc_url: Annotated[str | None, typer.Option("--rpc-url", envvar="BITCOIN_RPC_URL")] = None,
    start_height: Annotated[
        int,
        typer.Option(
            "--start-height",
            help=(
                "Block height to rescan from (default: 0 = genesis). The "
                "wallet's recorded creation height is used as a floor when "
                "available, so values below it are clamped up automatically. "
                "Honored both on its own and together with --scan-depth."
            ),
        ),
    ] = 0,
    scan_depth: Annotated[
        int | None,
        typer.Option(
            "--scan-depth",
            help=(
                "Widen the descriptor address-index range to N per branch "
                "before rescanning (re-imports descriptors). Use this once for "
                "a wallet whose used addresses sit beyond the configured "
                "[wallet].scan_range. See the wallet scanning docs."
            ),
        ),
    ] = None,
    data_dir: Annotated[
        Path | None,
        typer.Option(
            "--data-dir",
            envvar="JOINMARKET_DATA_DIR",
            help="Data directory (default: ~/.joinmarket-ng or $JOINMARKET_DATA_DIR)",
        ),
    ] = None,
    config_file: Annotated[
        Path | None,
        typer.Option(
            "--config-file",
            envvar="JOINMARKET_CONFIG_FILE",
            help="Config file path (decoupled from data dir). Defaults to <data-dir>/config.toml",
        ),
    ] = None,
    log_level: Annotated[
        str | None,
        typer.Option("--log-level", "-l", help="Log level"),
    ] = None,
) -> None:
    """Rescan the blockchain to repair a descriptor wallet's coverage.

    Two kinds of gap can leave the wallet unaware of its own coins:

    - Time coverage: Bitcoin Core has not scanned far enough back. Plain
      `jm-wallet rescan` (optionally `--start-height H`) re-scans blocks
      against the current descriptor range.
    - Index coverage: a used address sits beyond the imported address range
      (common for wallets migrated from legacy joinmarket-clientserver). Pass
      `--scan-depth N` to widen the range to N per branch, then rescan.
      `--scan-depth` can be combined with `--start-height H` to widen the
      range and only rescan from height H (defaults to genesis).

    Rescans can take a long time on mainnet. Duration varies substantially with
    the Bitcoin node and its storage performance. Rescans are read-only and run
    server-side, so Ctrl-C only stops progress polling, not the scan; re-attach
    later with `jm-wallet info --scan-status`. See docs/technical/wallet-scanning.md.
    """
    settings = setup_cli(log_level, data_dir=data_dir, config_file=config_file)

    try:
        resolved = resolve_mnemonic(
            settings,
            mnemonic_file=mnemonic_file,
            prompt_bip39_passphrase=prompt_bip39_passphrase,
        )
        if not resolved:
            raise ValueError("No mnemonic provided")
    except (FileNotFoundError, ValueError) as e:
        logger.error(str(e))
        raise typer.Exit(1)

    backend_settings = resolve_backend_settings(
        settings,
        network=network,
        rpc_url=rpc_url,
        data_dir=data_dir,
    )

    # Rescan is a Bitcoin Core wallet operation; the Neutrino backend has
    # no analogue and trying to force it down a descriptor_wallet code
    # path would just fail later with a confusing connection error.
    if backend_settings.backend_type != "descriptor_wallet":
        logger.error(
            "jm-wallet rescan is only supported with the descriptor_wallet backend "
            f"(configured backend: {backend_settings.backend_type}). The Neutrino "
            "backend reuses its own filter cache and does not expose a rescan."
        )
        raise typer.Exit(2)

    asyncio.run(
        _run_rescan(
            mnemonic=resolved.mnemonic,
            backend_settings=backend_settings,
            bip39_passphrase=resolved.bip39_passphrase,
            start_height=start_height,
            creation_height=resolved.creation_height,
            mnemonic_file=resolved.mnemonic_file,
            scan_depth=scan_depth,
            gap_limit=settings.wallet.gap_limit,
            scan_range=settings.wallet.scan_range,
            mixdepth_count=settings.wallet.mixdepth_count,
            max_sats_freeze_reuse=settings.wallet.max_sats_freeze_reuse,
            reconstruct_history=settings.wallet.reconstruct_history,
        )
    )


async def _run_rescan(
    mnemonic: str,
    backend_settings: ResolvedBackendSettings,
    bip39_passphrase: str,
    start_height: int,
    creation_height: int | None,
    scan_depth: int | None = None,
    gap_limit: int = 20,
    scan_range: int = 1000,
    mixdepth_count: int = 5,
    max_sats_freeze_reuse: int = -1,
    reconstruct_history: bool = True,
    mnemonic_file: Path | None = None,
) -> None:
    """Implementation of ``jm-wallet rescan``.

    When ``scan_depth`` is set, descriptors are first re-imported at the
    wider range without scanning (index-coverage repair), then a block
    rescan from ``start_height`` is run so a user-supplied ``--start-height``
    is honored (it defaults to 0 = genesis). Otherwise a plain block rescan
    from ``start_height`` is run against the current descriptor range
    (time-coverage repair).
    """
    from jmwallet.backends.descriptor_wallet import (
        DescriptorWalletBackend,
        generate_wallet_name,
        get_mnemonic_fingerprint,
    )
    from jmwallet.wallet.service import WalletService

    fingerprint = get_mnemonic_fingerprint(mnemonic, bip39_passphrase or "")
    wallet_name = generate_wallet_name(fingerprint, backend_settings.network)
    backend = DescriptorWalletBackend(
        rpc_url=backend_settings.rpc_url,
        rpc_user=backend_settings.rpc_user,
        rpc_password=backend_settings.rpc_password,
        wallet_name=wallet_name,
        scan_start_height=backend_settings.scan_start_height,
        scan_lookback_blocks=backend_settings.scan_lookback_blocks,
    )
    if creation_height is not None:
        backend.set_wallet_creation_height(creation_height)

    def make_wallet(effective_scan_range: int) -> WalletService:
        return WalletService(
            mnemonic=mnemonic,
            backend=backend,
            network=backend_settings.network,
            mixdepth_count=mixdepth_count,
            gap_limit=gap_limit,
            scan_range=effective_scan_range,
            passphrase=bip39_passphrase,
            data_dir=backend_settings.data_dir,
            max_sats_freeze_reuse=max_sats_freeze_reuse,
            reconstruct_history=reconstruct_history,
            mnemonic_file=mnemonic_file,
        )

    try:
        loaded = await backend.is_wallet_setup(expected_descriptor_count=None)
        if not loaded:
            logger.error(
                f"Wallet {wallet_name!r} is not loaded in Bitcoin Core. "
                "Run `jm-wallet info` once to set it up before rescanning."
            )
            raise typer.Exit(1)

        # Show pre-rescan status so the user can confirm coverage actually
        # changed afterward.
        pre_status = await backend.get_wallet_scan_status()
        print("Before rescan:")
        _print_scan_status(pre_status)

        # Clamp to wallet creation height when it is more recent than the
        # requested start, mirroring what setup_descriptor_wallet does.
        effective_start = max(start_height, creation_height or 0)

        if scan_depth is not None:
            # Index-coverage repair: re-import descriptors at the wider range,
            # then rescan. This is the path for wallets whose used addresses
            # sit beyond the imported range (e.g. migrated from legacy
            # joinmarket-clientserver).
            #
            # The widening import itself uses rescan=False (timestamp="now"),
            # so it only registers the new addresses without scanning. The
            # actual rescan is then driven from ``effective_start`` so that a
            # user-supplied ``--start-height`` is honored (it was previously
            # ignored, forcing a full genesis scan). Without ``--start-height``
            # this still scans from genesis (start_height defaults to 0).
            from jmwallet.wallet.constants import MAX_DESCRIPTOR_RANGE

            # Bitcoin Core rejects descriptor ranges spanning more than
            # MAX_DESCRIPTOR_RANGE indices with "Range is too large". Cap the
            # requested depth so the import succeeds instead of failing wholesale
            # and leaving the wallet without coverage.
            if scan_depth > MAX_DESCRIPTOR_RANGE:
                logger.warning(
                    f"--scan-depth {scan_depth} exceeds Bitcoin Core's "
                    f"per-descriptor range limit of {MAX_DESCRIPTOR_RANGE}; "
                    f"capping to {MAX_DESCRIPTOR_RANGE}. Addresses beyond index "
                    f"{MAX_DESCRIPTOR_RANGE - 1} cannot be tracked in a single "
                    "descriptor. See docs/technical/wallet-scanning.md."
                )
                scan_depth = MAX_DESCRIPTOR_RANGE

            if effective_start != start_height:
                print(
                    f"\nUsing wallet creation height {effective_start} "
                    f"(requested {start_height}) as the rescan floor."
                )
            start_desc = "genesis" if effective_start == 0 else f"height {effective_start}"
            print(
                f"\nWidening descriptor range to [0, {scan_depth - 1}] per branch "
                f"and rescanning from {start_desc}. This can take a long time on "
                "mainnet. Duration varies substantially with the Bitcoin node and its "
                "storage performance."
            )
            wallet = make_wallet(scan_depth)
            # Register the wider range without scanning (rescan=False), then
            # run an explicit block rescan from the requested height below.
            await wallet.setup_descriptor_wallet(
                scan_range=scan_depth,
                rescan=False,
                check_existing=False,
                smart_scan=False,
                background_full_rescan=False,
            )
            await backend.start_background_rescan(start_height=effective_start)
            try:
                await _await_rescan_completion(backend)
            except KeyboardInterrupt:
                print(
                    "\nPolling interrupted. The rescan continues in Bitcoin Core; "
                    "check status with `jm-wallet info --scan-status`."
                )
                return
            post_status = await backend.get_wallet_scan_status()
            print("\nAfter rescan:")
            _print_scan_status(post_status)
            await wallet.sync_with_registered_bonds()
            return

        # Time-coverage repair: plain block rescan against the current range.
        if effective_start != start_height:
            print(
                f"\nUsing wallet creation height {effective_start} "
                f"(requested {start_height}) as the rescan floor."
            )

        print(f"\nRescanning from height {effective_start}. This can take a while...")
        # Trigger the server-side rescan and poll for progress. The rescan
        # is owned by Bitcoin Core (not this process), so Ctrl-C is safe:
        # it ends polling without stopping the scan itself.
        await backend.start_background_rescan(start_height=effective_start)
        try:
            await _await_rescan_completion(backend)
        except KeyboardInterrupt:
            print(
                "\nPolling interrupted. The rescan continues in Bitcoin Core; "
                "check status with `jm-wallet info --scan-status`."
            )
            return
        post_status = await backend.get_wallet_scan_status()
        print("\nAfter rescan:")
        _print_scan_status(post_status)
        await make_wallet(scan_range).sync_with_registered_bonds()
    finally:
        await backend.close()


async def _await_rescan_completion(
    backend: Any,
    poll_interval_seconds: float = 5.0,
    progress_callback: Callable[[float, float], None] | None = None,
) -> None:
    """Poll until Core is idle, without claiming the scan succeeded.

    Bitcoin Core's ``rescanblockchain`` runs server-side and is not bound to
    the lifetime of the originating RPC call: even if our HTTP client times
    out, the rescan keeps going. By polling ``getwalletinfo.scanning`` we
    sidestep client-side timeouts entirely while still surfacing live
    progress to the user.

    Args:
        backend: ``DescriptorWalletBackend`` with an in-flight rescan.
        poll_interval_seconds: Sleep between successive status checks.
        progress_callback: Optional sink for ``(progress_fraction, duration_s)``;
            primarily a test seam.
    """
    last_pct = -1
    # Brief grace period so Bitcoin Core actually flips ``scanning`` on.
    await asyncio.sleep(min(poll_interval_seconds, 2.0))
    while True:
        try:
            status = await backend.get_rescan_status()
        except Exception as exc:
            logger.warning(f"Failed to poll rescan status: {exc}; retrying...")
            await asyncio.sleep(poll_interval_seconds)
            continue

        if status is None or type(status.get("in_progress")) is not bool:
            logger.warning("Rescan status unavailable; retrying...")
            await asyncio.sleep(poll_interval_seconds)
            continue
        if status["in_progress"] is False:
            print("\nBitcoin Core is no longer scanning. Background scan outcome is unverified.")
            return

        progress = float(status.get("progress", 0.0) or 0.0)
        duration = float(status.get("duration", 0) or 0)
        if progress_callback is not None:
            progress_callback(progress, duration)

        pct = int(progress * 100)
        if pct != last_pct:
            print(
                f"  Rescan progress: {pct:>3}%  (elapsed {int(duration)}s)",
                end="\r",
                flush=True,
            )
            last_pct = pct

        await asyncio.sleep(poll_interval_seconds)
