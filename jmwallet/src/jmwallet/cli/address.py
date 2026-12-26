"""
Deposit-address management commands: reserve, label, release, and list.

These let CLI users (not only the jmwalletd HTTP API) hand out and set aside
deposit addresses. A reserved address is persisted in the BIP-329 metadata
store (``jm:reserved`` records), is never reissued as the next unused deposit
address, is hidden from the concise ``jm-wallet info`` view, and is shown with
its optional label in ``jm-wallet info --extended``.

Typical use case: give a distinct address to each of several payers and label
them, so none is accidentally reused.
"""

from __future__ import annotations

import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer
from jmcore.cli_common import (
    ResolvedBackendSettings,
    resolve_backend_settings,
    resolve_mnemonic,
    setup_cli,
)
from jmcore.cli_help import SortedTyper
from loguru import logger

from jmwallet.cli import app
from jmwallet.wallet.rows import path_order_key

if TYPE_CHECKING:
    from jmwallet.wallet.service import WalletService

address_app = SortedTyper(
    name="address",
    help="Manage deposit addresses: reserve, label, release, and list.",
    no_args_is_help=True,
)
app.add_typer(address_app, name="address")


@dataclass
class _AddressOptions:
    """Unresolved options shared by all ``jm-wallet address`` subcommands."""

    mnemonic_file: Path | None
    prompt_bip39_passphrase: bool
    network: str | None
    backend_type: str | None
    rpc_url: str | None
    neutrino_url: str | None
    data_dir: Path | None
    config_file: Path | None
    log_level: str | None


@dataclass
class _AddressContext:
    """Resolved options shared by all ``jm-wallet address`` subcommands."""

    mnemonic: str
    bip39_passphrase: str
    backend_settings: ResolvedBackendSettings
    creation_height: int | None
    mnemonic_file: Path | None
    mixdepth_count: int
    gap_limit: int
    scan_range: int
    max_sats_freeze_reuse: int
    reconstruct_history: bool


@address_app.callback()
def _address_main(
    ctx: typer.Context,
    mnemonic_file: Annotated[
        Path | None,
        typer.Option("--mnemonic-file", "-f", help="Path to mnemonic file", envvar="MNEMONIC_FILE"),
    ] = None,
    prompt_bip39_passphrase: Annotated[
        bool,
        typer.Option("--prompt-bip39-passphrase", help="Prompt for BIP39 passphrase interactively"),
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
            help="Config file path (defaults to <data-dir>/config.toml)",
        ),
    ] = None,
    log_level: Annotated[str | None, typer.Option("--log-level", "-l", help="Log level")] = None,
) -> None:
    """Capture shared options without resolving wallet state during nested help."""
    ctx.obj = _AddressOptions(
        mnemonic_file=mnemonic_file,
        prompt_bip39_passphrase=prompt_bip39_passphrase,
        network=network,
        backend_type=backend_type,
        rpc_url=rpc_url,
        neutrino_url=neutrino_url,
        data_dir=data_dir,
        config_file=config_file,
        log_level=log_level,
    )


def _resolve_address_context(options: _AddressOptions) -> _AddressContext:
    """Resolve wallet and backend settings when a subcommand executes."""
    settings = setup_cli(
        options.log_level,
        data_dir=options.data_dir,
        config_file=options.config_file,
    )

    try:
        resolved = resolve_mnemonic(
            settings,
            mnemonic_file=options.mnemonic_file,
            prompt_bip39_passphrase=options.prompt_bip39_passphrase,
        )
        if not resolved:
            raise ValueError("No mnemonic provided")
    except (FileNotFoundError, ValueError) as e:
        logger.error(str(e))
        raise typer.Exit(1)

    backend_settings = resolve_backend_settings(
        settings,
        network=options.network,
        backend_type=options.backend_type,
        rpc_url=options.rpc_url,
        neutrino_url=options.neutrino_url,
        data_dir=options.data_dir,
    )

    return _AddressContext(
        mnemonic=resolved.mnemonic,
        bip39_passphrase=resolved.bip39_passphrase,
        backend_settings=backend_settings,
        creation_height=resolved.creation_height,
        mnemonic_file=resolved.mnemonic_file,
        mixdepth_count=settings.wallet.mixdepth_count,
        gap_limit=settings.wallet.gap_limit,
        scan_range=settings.wallet.scan_range,
        max_sats_freeze_reuse=settings.wallet.max_sats_freeze_reuse,
        reconstruct_history=settings.wallet.reconstruct_history,
    )


async def _build_wallet(c: _AddressContext) -> tuple[WalletService, str]:
    """Construct a ``WalletService`` (offline; caller syncs if needed)."""
    from jmwallet.backends.descriptor_wallet import (
        DescriptorWalletBackend,
        generate_wallet_name,
        get_mnemonic_fingerprint,
    )
    from jmwallet.backends.neutrino import NeutrinoBackend
    from jmwallet.wallet.service import WalletService

    bs = c.backend_settings
    wallet_fingerprint = get_mnemonic_fingerprint(c.mnemonic, c.bip39_passphrase or "")

    backend: DescriptorWalletBackend | NeutrinoBackend
    if bs.backend_type == "neutrino":
        backend = NeutrinoBackend(
            neutrino_url=bs.neutrino_url,
            network=bs.network,
            scan_start_height=bs.scan_start_height,
            add_peers=bs.neutrino_add_peers,
            tls_cert_path=bs.neutrino_tls_cert,
            auth_token=bs.neutrino_auth_token,
        )
    elif bs.backend_type == "descriptor_wallet":
        backend = DescriptorWalletBackend(
            rpc_url=bs.rpc_url,
            rpc_user=bs.rpc_user,
            rpc_password=bs.rpc_password,
            wallet_name=generate_wallet_name(wallet_fingerprint, bs.network),
            scan_start_height=bs.scan_start_height,
            scan_lookback_blocks=bs.scan_lookback_blocks,
        )
    else:
        raise ValueError(f"Unknown backend type: {bs.backend_type}")

    if c.creation_height is not None:
        backend.set_wallet_creation_height(c.creation_height)

    wallet = WalletService(
        mnemonic=c.mnemonic,
        backend=backend,
        network=bs.network,
        mixdepth_count=c.mixdepth_count,
        gap_limit=c.gap_limit,
        scan_range=c.scan_range,
        passphrase=c.bip39_passphrase,
        data_dir=bs.data_dir,
        max_sats_freeze_reuse=c.max_sats_freeze_reuse,
        reconstruct_history=c.reconstruct_history,
        mnemonic_file=c.mnemonic_file,
    )
    return wallet, bs.backend_type


async def _sync_wallet(wallet: WalletService, backend_type: str) -> None:
    """Sync the wallet against the backend (needed to pick a fresh address)."""
    if backend_type == "neutrino":
        logger.info("Waiting for neutrino to sync...")
        if not await wallet.backend.wait_for_sync(timeout=300.0):
            logger.error("Neutrino sync timeout")
            raise typer.Exit(1)
    await wallet.sync_with_registered_bonds()


def _require_owned(wallet: WalletService, address: str) -> int:
    """Return the mixdepth of ``address`` or exit if it is not ours."""
    path = wallet._find_address_path(address)
    if path is None:
        logger.error("Address does not belong to this wallet")
        logger.bind(sensitive=True).error(f"Address does not belong to this wallet: {address}")
        raise typer.Exit(1)
    return path[0]


@address_app.command("new")
def address_new(
    ctx: typer.Context,
    mixdepth: Annotated[int, typer.Argument(help="Configured mixdepth")] = 0,
    label: Annotated[
        str, typer.Option("--label", "-l", help="Optional label to reserve the address under")
    ] = "",
) -> None:
    """Generate a fresh deposit address, reserve it, and optionally label it.

    The address is verified against the backend, persisted so it is never
    reissued, and (with --label) shown with its label in ``info --extended``.
    """
    asyncio.run(_address_new(_resolve_address_context(ctx.obj), mixdepth, label))


async def _address_new(c: _AddressContext, mixdepth: int, label: str) -> None:
    wallet, backend_type = await _build_wallet(c)
    try:
        await _sync_wallet(wallet, backend_type)
        if mixdepth < 0 or mixdepth >= wallet.mixdepth_count:
            logger.error(f"Mixdepth must be 0-{wallet.mixdepth_count - 1}")
            raise typer.Exit(1)
        address = await wallet.get_new_address_verified(mixdepth)
        clean_label = label.strip()
        if clean_label:
            wallet.reserve_address(address, clean_label)
        print(address)
        if clean_label:
            print(f'Reserved under label "{clean_label}".', file=sys.stderr)
    finally:
        await wallet.close()


@address_app.command("label")
def address_label(
    ctx: typer.Context,
    address: Annotated[str, typer.Argument(help="Deposit address to reserve/label")],
    label: Annotated[str, typer.Argument(help="Label to attach (use quotes for spaces)")],
) -> None:
    """Reserve an existing deposit address and attach a label to it.

    Reserving hides the address from ``jm-wallet info``, shows it with the
    label in ``info --extended``, and prevents it from being reissued.
    """
    asyncio.run(_address_label(_resolve_address_context(ctx.obj), address, label))


async def _address_label(c: _AddressContext, address: str, label: str) -> None:
    wallet, _ = await _build_wallet(c)
    try:
        md = _require_owned(wallet, address)
        wallet.reserve_address(address, label.strip())
        print(f'Reserved md{md} address {address} with label "{label.strip()}".')
    finally:
        await wallet.close()


@address_app.command("release")
def address_release(
    ctx: typer.Context,
    address: Annotated[str, typer.Argument(help="Reserved address to release")],
    expect_label: Annotated[
        str | None,
        typer.Option(
            "--expect-label",
            help=(
                "Release only if the address is still reserved under exactly this label "
                '(use "" for no label); otherwise change nothing and exit 1'
            ),
        ),
    ] = None,
) -> None:
    """Remove a reservation/label so the address is no longer set aside.

    An address that has real on-chain history is still never reissued.
    """
    asyncio.run(_address_release(_resolve_address_context(ctx.obj), address, expect_label))


async def _address_release(
    c: _AddressContext, address: str, expect_label: str | None = None
) -> None:
    wallet, _ = await _build_wallet(c)
    try:
        if expect_label is not None:
            if not wallet.unreserve_address(address, expected_label=expect_label):
                logger.error(
                    "Address is no longer reserved under the expected label; nothing changed"
                )
                raise typer.Exit(1)
            print(f"Released reservation for {address}.")
        elif wallet.unreserve_address(address):
            print(f"Released reservation for {address}.")
        else:
            print(f"Address was not reserved: {address}.")
    finally:
        await wallet.close()


@address_app.command("list")
def address_list(ctx: typer.Context) -> None:
    """List reserved deposit addresses with their mixdepth and label."""
    asyncio.run(_address_list(_resolve_address_context(ctx.obj)))


async def _address_list(c: _AddressContext) -> None:
    wallet, _ = await _build_wallet(c)
    try:
        reserved = wallet.get_reserved_addresses()
        if not reserved:
            print("No reserved addresses.")
            return
        print(f"Reserved addresses ({len(reserved)}):")
        entries = [
            (wallet._find_address_path(address), address, label)
            for address, label in reserved.items()
        ]
        for path, address, label in sorted(entries, key=lambda e: path_order_key(e[0])):
            md = f"md{path[0]}" if path else "md?"
            label_str = f'  "{label}"' if label else ""
            print(f"  {md}  {address}{label_str}")
    finally:
        await wallet.close()
