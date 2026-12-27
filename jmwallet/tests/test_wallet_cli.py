"""
E2E tests for jm-wallet CLI commands.
"""

from __future__ import annotations

import csv
import io
import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from textwrap import dedent
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import click
import pytest
import typer
from jmcore.bitcoin import parse_transaction
from jmcore.cli_common import ResolvedBackendSettings
from mnemonic import Mnemonic
from typer.testing import CliRunner

from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend
from jmwallet.cli import app
from jmwallet.cli.address import _AddressContext

runner = CliRunner()

# Captured before the autouse fixture below replaces the module attribute, so
# the direct unit test for the tip lookup can call the real implementation.
from jmwallet.cli.wallet import (  # noqa: E402
    _fetch_current_block_height as _real_fetch_current_block_height,
)


@pytest.fixture(autouse=True)
def _offline_creation_height_fetch(monkeypatch):
    """Keep unit tests hermetic: ``generate`` performs a best-effort chain
    tip lookup to record the wallet creation height (issue #472). Simulate
    an unreachable backend by default so no RPC call is ever attempted;
    tests that exercise the success path re-patch this explicitly."""

    async def _unreachable(*args, **kwargs):
        raise ConnectionError("test: backend unreachable")

    monkeypatch.setattr("jmwallet.cli.wallet._fetch_current_block_height", _unreachable)


def _stub_backend_class(mock_obj: MagicMock) -> type:
    """Build a real subclass of ``DescriptorWalletBackend`` whose instantiation
    returns ``mock_obj``. Reassigning ``mock_obj.__class__`` to the stub keeps
    ``isinstance(mock_obj, DescriptorWalletBackend)`` (and ``isinstance`` against
    the patched name) True without invoking the real ``__init__``."""
    cls = type(
        "StubDescriptorWalletBackend",
        (DescriptorWalletBackend,),
        {"__new__": staticmethod(lambda *a, **k: mock_obj), "__init__": lambda self, *a, **k: None},
    )
    mock_obj.__class__ = cls  # type: ignore[assignment]
    return cls


@contextmanager
def _patch_wallet_sync_noop():
    """Short-circuit ``WalletService`` descriptor-wallet sync helpers so CLI
    tests using a mocked ``DescriptorWalletBackend`` don't exercise the real
    RPC-backed setup/sync code paths."""
    from jmwallet.wallet.service import WalletService

    with (
        patch.object(WalletService, "is_descriptor_wallet_ready", AsyncMock(return_value=True)),
        patch.object(WalletService, "sync_with_descriptor_wallet", AsyncMock(return_value=[])),
        patch.object(WalletService, "sync_with_registered_bonds", AsyncMock(return_value={})),
    ):
        yield


def test_root_help_shows_completion_options() -> None:
    """Wallet CLI should expose Typer shell completion options."""
    result = runner.invoke(app, ["--help"], prog_name="jm-wallet")
    output = click.unstyle(result.stdout)

    assert result.exit_code == 0
    assert "--install-completion" in output
    assert "--show-completion" in output


def test_root_help_without_curses() -> None:
    """Noninteractive wallet commands must start without optional curses support."""
    script = dedent(
        """
        import sys

        sys.modules["curses"] = None
        sys.modules["_curses"] = None

        from jmwallet.cli import main

        sys.argv = ["jm-wallet", "--help"]
        main()
        """
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join(path for path in sys.path if path)
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=environment,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "JoinMarket Wallet Management" in result.stdout


def test_help_output_is_alphabetically_sorted() -> None:
    """Subcommands and options (including the address sub-app) must be listed
    alphabetically in --help."""
    from jmcore.cli_help import find_unsorted_help

    assert find_unsorted_help(app) == []


def test_address_new_help_does_not_require_a_configured_mnemonic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested help must render before address commands resolve wallet state."""
    monkeypatch.setenv("JOINMARKET_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("JOINMARKET_CONFIG_FILE", raising=False)
    monkeypatch.delenv("MNEMONIC_FILE", raising=False)
    monkeypatch.delenv("MNEMONIC", raising=False)

    result = runner.invoke(app, ["address", "new", "--help"], prog_name="jm-wallet")
    output = click.unstyle(result.stdout)

    assert result.exit_code == 0, output
    assert "Generate a fresh deposit address" in output
    assert "No mnemonic provided" not in output


def test_address_new_execution_still_requires_a_mnemonic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deferring setup for help must not weaken normal command validation."""
    monkeypatch.setenv("JOINMARKET_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("JOINMARKET_CONFIG_FILE", raising=False)
    monkeypatch.delenv("MNEMONIC_FILE", raising=False)
    monkeypatch.delenv("MNEMONIC", raising=False)

    result = runner.invoke(app, ["address", "new"], prog_name="jm-wallet")

    assert result.exit_code == 1
    assert "No mnemonic provided" in result.stderr


_CONFIGURED_MIXDEPTH_MNEMONIC = "abandon " * 11 + "about"


def _write_mixdepth_config(tmp_path: Path) -> Path:
    config_file = tmp_path / "config.toml"
    config_file.write_text('[wallet]\nmixdepth_count = 3\n\n[network]\nnetwork = "regtest"\n')
    return config_file


@pytest.mark.parametrize(
    ("command", "helper_path"),
    [
        (
            [
                "send",
                "bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
                "--amount",
                "1",
                "--fee-rate",
                "1",
                "--network",
                "regtest",
            ],
            "jmwallet.cli.send._send_transaction",
        ),
        (["info"], "jmwallet.cli.wallet._show_wallet_info"),
        (["rescan", "--scan-depth", "100"], "jmwallet.cli.wallet._run_rescan"),
        (["sync-bonds"], "jmwallet.cli.bonds._sync_bonds_async"),
        (["recover-bonds"], "jmwallet.cli.bonds._recover_bonds_async"),
        (["freeze"], "jmwallet.cli.freeze._freeze_utxos"),
    ],
)
def test_cli_passes_configured_mixdepth_count_to_runtime_helper(
    tmp_path: Path, command: list[str], helper_path: str
) -> None:
    """CLI settings must reach every WalletService-owning command helper."""
    from jmcore.settings import reset_settings

    config_file = _write_mixdepth_config(tmp_path)

    reset_settings()
    previous_config_file = os.environ.get("JOINMARKET_CONFIG_FILE")
    try:
        with patch(helper_path, new=AsyncMock()) as helper:
            result = runner.invoke(
                app,
                [*command, "--config-file", str(config_file), "--data-dir", str(tmp_path)],
                env={"MNEMONIC": _CONFIGURED_MIXDEPTH_MNEMONIC},
            )
    finally:
        if previous_config_file is None:
            os.environ.pop("JOINMARKET_CONFIG_FILE", None)
        else:
            os.environ["JOINMARKET_CONFIG_FILE"] = previous_config_file
        reset_settings()

    assert result.exit_code == 0, result.output
    assert helper.await_args is not None
    assert helper.await_args.kwargs["mixdepth_count"] == 3


@pytest.mark.parametrize(
    ("command", "handler_path"),
    [
        (["address", "new", "0"], "jmwallet.cli.address._address_new"),
        (["address", "label", "bcrt1qexample", "label"], "jmwallet.cli.address._address_label"),
        (["address", "release", "bcrt1qexample"], "jmwallet.cli.address._address_release"),
        (["address", "list"], "jmwallet.cli.address._address_list"),
    ],
)
def test_address_cli_passes_configured_mixdepth_count_to_runtime_context(
    tmp_path: Path, command: list[str], handler_path: str
) -> None:
    """Every address subcommand resolves the configured count before building a wallet."""
    from jmcore.settings import reset_settings

    config_file = _write_mixdepth_config(tmp_path)

    reset_settings()
    previous_config_file = os.environ.get("JOINMARKET_CONFIG_FILE")
    try:
        with patch(handler_path, new=AsyncMock()) as handler:
            result = runner.invoke(
                app,
                [
                    command[0],
                    "--config-file",
                    str(config_file),
                    "--data-dir",
                    str(tmp_path),
                    *command[1:],
                ],
                env={"MNEMONIC": _CONFIGURED_MIXDEPTH_MNEMONIC},
            )
    finally:
        if previous_config_file is None:
            os.environ.pop("JOINMARKET_CONFIG_FILE", None)
        else:
            os.environ["JOINMARKET_CONFIG_FILE"] = previous_config_file
        reset_settings()

    assert result.exit_code == 0, result.output
    assert handler.await_args is not None
    context = handler.await_args.args[0]
    assert context.mixdepth_count == 3


@pytest.mark.asyncio
async def test_address_wallet_construction_uses_context_mixdepth_count(tmp_path: Path) -> None:
    """The address runtime forwards its resolved count to WalletService."""
    from jmwallet.cli.address import _AddressContext, _build_wallet

    backend_settings = ResolvedBackendSettings(
        network="regtest",
        bitcoin_network="regtest",
        backend_type="descriptor_wallet",
        rpc_url="http://127.0.0.1:18443",
        rpc_user="user",
        rpc_password="pass",
        neutrino_url="",
        neutrino_add_peers=[],
        data_dir=tmp_path,
    )
    context = _AddressContext(
        mnemonic=_CONFIGURED_MIXDEPTH_MNEMONIC,
        bip39_passphrase="",
        backend_settings=backend_settings,
        creation_height=None,
        mnemonic_file=None,
        mixdepth_count=3,
        gap_limit=20,
        scan_range=1000,
        max_sats_freeze_reuse=-1,
        reconstruct_history=True,
    )

    with (
        patch("jmwallet.backends.descriptor_wallet.DescriptorWalletBackend"),
        patch("jmwallet.backends.descriptor_wallet.generate_wallet_name", return_value="wallet"),
        patch(
            "jmwallet.backends.descriptor_wallet.get_mnemonic_fingerprint",
            return_value="deadbeef",
        ),
        patch("jmwallet.wallet.service.WalletService") as wallet_service,
    ):
        await _build_wallet(context)

    assert wallet_service.call_args is not None
    assert wallet_service.call_args.kwargs["mixdepth_count"] == 3


def test_address_new_help_does_not_unlock_a_configured_wallet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nested help must not prompt for an encrypted configured mnemonic."""
    from jmwallet.cli.mnemonic import save_mnemonic_file

    mnemonic_file = tmp_path / "configured.mnemonic"
    save_mnemonic_file("abandon " * 11 + "about", mnemonic_file, "test-password")
    config_file = tmp_path / "config.toml"
    config_file.write_text(f'[wallet]\nmnemonic_file = "{mnemonic_file}"\n')

    monkeypatch.setenv("JOINMARKET_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("JOINMARKET_CONFIG_FILE", raising=False)
    monkeypatch.delenv("MNEMONIC_FILE", raising=False)
    monkeypatch.delenv("MNEMONIC", raising=False)
    monkeypatch.delenv("MNEMONIC_PASSWORD", raising=False)

    result = runner.invoke(app, ["address", "new", "--help"], prog_name="jm-wallet")
    output = click.unstyle(result.stdout)

    assert result.exit_code == 0, output
    assert "Generate a fresh deposit address" in output
    assert "Enter password for wallet" not in output


class _ReservedListStubWallet:
    """Minimal wallet stand-in for ``_address_list`` output tests."""

    def __init__(self, reserved: dict[str, str], paths: dict[str, tuple[int, int, int]]) -> None:
        self._reserved = reserved
        self._paths = paths

    def get_reserved_addresses(self) -> dict[str, str]:
        return dict(self._reserved)

    def _find_address_path(self, address: str) -> tuple[int, int, int] | None:
        return self._paths.get(address)

    async def close(self) -> None:
        pass


def _build_address_list_context(tmp_path: Path) -> _AddressContext:
    backend_settings = ResolvedBackendSettings(
        network="regtest",
        bitcoin_network="regtest",
        backend_type="descriptor_wallet",
        rpc_url="http://127.0.0.1:18443",
        rpc_user="user",
        rpc_password="pass",
        neutrino_url="",
        neutrino_add_peers=[],
        data_dir=tmp_path,
    )
    return _AddressContext(
        mnemonic="abandon " * 11 + "about",
        bip39_passphrase="",
        backend_settings=backend_settings,
        creation_height=None,
        mnemonic_file=None,
        mixdepth_count=5,
        gap_limit=20,
        scan_range=1000,
        max_sats_freeze_reuse=-1,
        reconstruct_history=True,
    )


@pytest.mark.asyncio
async def test_address_list_groups_by_mixdepth(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Reserved addresses are grouped by mixdepth, not sorted by address string."""
    from jmwallet.cli.address import _address_list

    # Address strings are chosen so that lexicographic order differs from
    # path order: a plain string sort would put md2 first, the fix must not.
    reserved = {
        "bcrt1qaaa": "payer two",
        "bcrt1qbbb": "",
        "bcrt1qccc": "payer one",
        "bcrt1qzzz": "",
    }
    paths = {
        "bcrt1qaaa": (2, 0, 0),
        "bcrt1qbbb": (0, 0, 1),
        "bcrt1qccc": (1, 0, 0),
    }
    wallet = _ReservedListStubWallet(reserved, paths)
    with patch(
        "jmwallet.cli.address._build_wallet",
        new=AsyncMock(return_value=(wallet, "descriptor_wallet")),
    ):
        await _address_list(_build_address_list_context(tmp_path))

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "Reserved addresses (4):"
    assert [line.split()[0] for line in lines[1:]] == ["md0", "md1", "md2", "md?"]
    assert '"payer one"' in lines[2]


@pytest.mark.asyncio
async def test_address_list_empty_reports_no_reserved(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An empty reservation map keeps the dedicated empty-state message."""
    from jmwallet.cli.address import _address_list

    wallet = _ReservedListStubWallet({}, {})
    with patch(
        "jmwallet.cli.address._build_wallet",
        new=AsyncMock(return_value=(wallet, "descriptor_wallet")),
    ):
        await _address_list(_build_address_list_context(tmp_path))

    assert capsys.readouterr().out.strip() == "No reserved addresses."


class _ReleaseStubWallet:
    """Wallet stand-in recording conditional releases for ``_address_release``."""

    def __init__(self, released: bool) -> None:
        self.released = released
        self.calls: list[tuple[str, str | None]] = []

    def unreserve_address(self, address: str, expected_label: str | None = None) -> bool:
        self.calls.append((address, expected_label))
        return self.released

    async def close(self) -> None:
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("released", [True, False])
async def test_address_release_expect_label_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], released: bool
) -> None:
    """A conditional release exits 1 unless the expected reservation was removed."""
    import typer

    from jmwallet.cli.address import _address_release

    wallet = _ReleaseStubWallet(released)
    with patch(
        "jmwallet.cli.address._build_wallet",
        new=AsyncMock(return_value=(wallet, "descriptor_wallet")),
    ):
        if released:
            await _address_release(_build_address_list_context(tmp_path), "bcrt1qa", "")
        else:
            with pytest.raises(typer.Exit) as exc_info:
                await _address_release(_build_address_list_context(tmp_path), "bcrt1qa", "")
            assert exc_info.value.exit_code == 1

    assert wallet.calls == [("bcrt1qa", "")]
    out = capsys.readouterr().out
    assert ("Released reservation for bcrt1qa." in out) is released


class TestExtendedInfoColorGating:
    """The extended wallet-info view must only emit ANSI colors on a TTY.

    Regression guard: emitting raw escape codes unconditionally corrupts
    piped/redirected output (e.g. ``jm-wallet info --extended > file`` or in CI
    logs) and broke the plain-text ``Mixdepth 0\\t`` contract that downstream
    consumers and tests rely on.
    """

    def test_colorize_suppressed_when_not_a_tty(self) -> None:
        from jmwallet.cli import ansi

        with patch("sys.stdout.isatty", return_value=False):
            out = ansi.colorize("Mixdepth 0", ansi.ANSI_BOLD_CYAN)
        assert out == "Mixdepth 0"
        assert "\033[" not in out

    def test_colorize_emitted_on_a_tty(self) -> None:
        from jmwallet.cli import ansi

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NO_COLOR", None)
            with patch("sys.stdout.isatty", return_value=True):
                out = ansi.colorize("Mixdepth 0", ansi.ANSI_BOLD_CYAN)
        assert out.startswith(ansi.ANSI_BOLD_CYAN)
        assert out.endswith(ansi.ANSI_RESET)
        assert "Mixdepth 0" in out

    def test_no_color_env_disables_colors_even_on_tty(self) -> None:
        from jmwallet.cli import ansi

        with patch.dict(os.environ, {"NO_COLOR": "1"}, clear=False):
            with patch("sys.stdout.isatty", return_value=True):
                out = ansi.colorize("Mixdepth 0", ansi.ANSI_BOLD_CYAN)
        assert out == "Mixdepth 0"


@pytest.mark.parametrize(
    ("passphrase", "fingerprint", "address"),
    [
        ("", "5525def6", "bcrt1q6rz28mcfaxtmd6v789l9rrlrusdprr9pz3cppk"),
        ("test-extension", "9ec71ec9", "bcrt1qt88uz6q090x4cp43q9w09lpz7882amdt3t7evj"),
    ],
)
def test_info_without_hashlib_ripemd160(
    tmp_path: Path, passphrase: str, fingerprint: str, address: str
) -> None:
    """Cold imports must select the HASH160 fallback before real CLI key derivation."""
    script = dedent(
        """\
        import hashlib
        import sys
        from pathlib import Path
        from unittest.mock import AsyncMock, MagicMock, patch

        original_new = hashlib.new

        def without_ripemd160(name, *args, **kwargs):
            if name.lower() == "ripemd160":
                raise ValueError("unsupported hash type ripemd160")
            return original_new(name, *args, **kwargs)

        # bitcointx probes RIPEMD160 once at import time, so block it first.
        hashlib.new = without_ripemd160

        from jmcore.bitcoin import hash160
        from jmwallet.wallet.bip32 import HDKey
        from test_wallet_cli import _patch_wallet_sync_noop, _stub_backend_class
        from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend
        from jmwallet.cli import app
        from typer.testing import CliRunner

        assert hash160(b"").hex() == "b472a266d0bd89c13706a4132ccfb16f7c3b9fcb"
        master = HDKey.from_seed(bytes(range(16)))
        child = master.derive("m/0'")
        assert master.fingerprint.hex() == "3442193e"
        assert child.fingerprint.hex() == "5c1bd648"
        assert child.parent_fingerprint == master.fingerprint
        assert child.get_xpub("testnet") == (
            "tpubD8eQVK4Kdxg3gHrF62jGP7dKVCoYiEB8dFSpuTawkL5YxTus5j5pf83vaKnii"
            "4bc6v2NVEy81P2gYrJczYne3QNNwMTS53p5uzDyHvnw2jm"
        )

        data_dir = Path(sys.argv[1])
        mnemonic_file = data_dir / "recovered.mnemonic"
        mnemonic_file.write_text("abandon " * 11 + "about")
        backend = MagicMock(spec=DescriptorWalletBackend)
        backend.get_utxos = AsyncMock(return_value=[])
        backend.close = AsyncMock()
        backend.address_has_history = AsyncMock(return_value=False)
        backend.supports_watch_address = False
        backend.supports_descriptor_scan = False

        with (
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(backend),
            ),
            _patch_wallet_sync_noop(),
        ):
            result = CliRunner().invoke(
                app,
                [
                    "info", "--mnemonic-file", str(mnemonic_file),
                    "--prompt-bip39-passphrase", "--network", "regtest",
                    "--backend", "descriptor_wallet", "--extended", "--gap", "1",
                    "--data-dir", str(data_dir),
                    "--config-file", str(data_dir / "config.toml"),
                ],
                input=sys.argv[2] + "\\ny\\n",
            )
        assert result.exit_code == 0, (result.output, result.exception)
        assert "Wallet fingerprint: " + sys.argv[3] in result.stdout, result.stdout
        assert sys.argv[4] in result.stdout, result.stdout
        assert "m/84'/1'/0'/0/0" in result.stdout, result.stdout
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), passphrase, fingerprint, address],
        cwd=Path(__file__).parent,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_bip39_import_with_passphrase_zpub_and_address():
    """
    E2E test: Import a BIP39 mnemonic with passphrase via CLI and verify zpub and address.

    Uses the actual 'jm-wallet info --extended' command with a mock backend.

    Verifies:
    - zpub for m/84'/0'/0' matches expected value
    - First address (m/84'/0'/0'/0/0) matches expected value
    - Derivation path is correct
    """
    # 24-word mnemonic
    mnemonic = (
        "actress inmate filter october eagle floor conduct issue rail nominee mixture kid "
        "tunnel thought list tower lobster route ghost cigar bundle oak fiscal pulse"
    )
    passphrase = "test"

    # Expected values
    expected_zpub = (
        "zpub6s3NLrmr3UN8Z5oWuFMozCWGHNKYPvHNB15pmjaVvHhniwa8fxoBwZmtEGro74sk8affDh"
        "hrehteRWW48DXBTZbUDsutkmTXsGru1TTuNy1"
    )
    expected_first_address = "bc1qw90s2z6etu728elvs0hxh6tda35p465phy9qz4"
    expected_first_path = "m/84'/0'/0'/0/0"

    # Create a temporary mnemonic file
    with tempfile.TemporaryDirectory() as tmpdir:
        mnemonic_file = Path(tmpdir) / "test.mnemonic"
        mnemonic_file.write_text(mnemonic)

        # Test the 'validate' command first
        result = runner.invoke(app, ["validate", "--mnemonic-file", str(mnemonic_file)])
        assert result.exit_code == 0, f"validate failed: {result.stdout}"
        assert "Mnemonic is VALID" in result.stdout
        assert "Word count: 24" in result.stdout

        # Create a mock backend that returns empty UTXOs (no balance)
        mock_backend = MagicMock(spec=DescriptorWalletBackend)
        mock_backend.get_utxos = AsyncMock(return_value=[])
        mock_backend.close = AsyncMock()
        mock_backend.address_has_history = AsyncMock(return_value=False)
        mock_backend.supports_watch_address = False
        mock_backend.supports_descriptor_scan = False

        # Mock the DescriptorWalletBackend class (imported inside _show_wallet_info)
        with (
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            _patch_wallet_sync_noop(),
        ):
            # Run 'info --extended' command to see zpub and first address
            # Note: explicitly use descriptor_wallet backend since descriptor_wallet is default
            # Use BIP39_PASSPHRASE env var (--bip39-passphrase removed for security)
            result = runner.invoke(
                app,
                [
                    "info",
                    "--mnemonic-file",
                    str(mnemonic_file),
                    "--network",
                    "mainnet",
                    "--backend",
                    "descriptor_wallet",  # Use descriptor_wallet to match the mocked backend
                    "--extended",
                    "--gap",
                    "1",  # Only show first address
                ],
                env={"BIP39_PASSPHRASE": passphrase},
            )

            # Debug output
            if result.exit_code != 0:
                print("STDOUT:", result.stdout)
                if result.exception:
                    print("EXCEPTION:", result.exception)
                    import traceback

                    traceback.print_exception(
                        type(result.exception), result.exception, result.exception.__traceback__
                    )

            assert result.exit_code == 0, f"info command failed: {result.stdout}"

            # Verify zpub appears in output
            assert expected_zpub in result.stdout, f"zpub not found in output:\n{result.stdout}"

            # Verify first address appears in output
            assert expected_first_address in result.stdout, (
                f"First address not found in output:\n{result.stdout}"
            )

            # Verify the derivation path appears
            assert expected_first_path in result.stdout, (
                f"Derivation path not found in output:\n{result.stdout}"
            )

            # Verify it shows mixdepth 0
            assert "Mixdepth 0\t" in result.stdout, "mixdepth 0 header not found"

            # Verify external addresses section
            assert "external addresses\tm/84'/0'/0'/0" in result.stdout, "external path not found"


def test_generate_and_validate_mnemonic():
    """Test generating and validating a new mnemonic via CLI."""
    with tempfile.TemporaryDirectory() as tmpdir:
        output_file = Path(tmpdir) / "new.mnemonic"

        # Generate a new 24-word mnemonic and save it (no password for test simplicity)
        result = runner.invoke(
            app,
            [
                "generate",
                "--words",
                "24",
                "--output",
                str(output_file),
                "--no-prompt-password",
            ],
        )

        assert result.exit_code == 0, f"generate failed: {result.stdout}"
        assert "GENERATED MNEMONIC" in result.stdout
        assert output_file.exists(), "Mnemonic file was not created"

        # Validate the generated mnemonic
        result = runner.invoke(app, ["validate", "--mnemonic-file", str(output_file)])
        assert result.exit_code == 0, f"validate failed: {result.stdout}"
        assert "Mnemonic is VALID" in result.stdout


def test_validate_accepts_supported_non_english_mnemonic() -> None:
    mnemonic = Mnemonic("spanish").to_mnemonic(bytes(16))

    result = runner.invoke(app, ["validate"], env={"MNEMONIC": mnemonic})

    assert result.exit_code == 0, result.stdout
    assert "Mnemonic is VALID" in result.stdout


def test_validate_prompt_hides_input(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MNEMONIC", raising=False)
    prompt_calls: list[dict[str, Any]] = []

    def fake_prompt(text: str, **kwargs: Any) -> str:
        prompt_calls.append(kwargs)
        return "abandon " * 11 + "about"

    monkeypatch.setattr("typer.prompt", fake_prompt)

    result = runner.invoke(app, ["validate"])

    assert result.exit_code == 0, result.output
    assert "Mnemonic is VALID" in result.stdout
    assert prompt_calls == [{"hide_input": True}]


def test_validate_invalid_mnemonic():
    """Test validating an invalid mnemonic via CLI."""
    invalid_mnemonic = "invalid mnemonic phrase with random words that are not valid"

    # Use MNEMONIC env var since positional arg was removed for security
    result = runner.invoke(app, ["validate"], env={"MNEMONIC": invalid_mnemonic})
    assert result.exit_code == 1, "Should fail for invalid mnemonic"
    assert "Mnemonic is INVALID" in result.stdout


def test_generate_mnemonic_12_words():
    """Test generating a 12-word mnemonic."""
    result = runner.invoke(app, ["generate", "--words", "12", "--no-save"])

    assert result.exit_code == 0, f"generate failed: {result.stdout}"
    assert "GENERATED MNEMONIC" in result.stdout

    # Extract the mnemonic from the output
    lines = result.stdout.split("\n")
    mnemonic_line = None
    for i, line in enumerate(lines):
        if "GENERATED MNEMONIC" in line:
            # Mnemonic should be a few lines after
            mnemonic_line = lines[i + 3].strip()
            break

    assert mnemonic_line is not None, "Could not find mnemonic in output"

    # Verify it's 12 words
    words = mnemonic_line.split()
    assert len(words) == 12, f"Expected 12 words, got {len(words)}"


def test_encrypted_mnemonic_file():
    """Test saving and loading an encrypted mnemonic file via CLI."""
    password = "test_password_123"

    with tempfile.TemporaryDirectory() as tmpdir:
        output_file = Path(tmpdir) / "encrypted.mnemonic"

        # Generate and save encrypted mnemonic using CLI
        # Password is now provided via interactive prompt (--password removed for security)
        with patch.object(typer, "prompt", side_effect=[password, password]):
            result = runner.invoke(
                app,
                [
                    "generate",
                    "--words",
                    "12",
                    "--output",
                    str(output_file),
                ],
            )

        assert result.exit_code == 0, f"generate failed: {result.stdout}"
        assert "GENERATED MNEMONIC" in result.stdout
        assert output_file.exists(), "Encrypted mnemonic file was not created"

        # Validate the encrypted file — load_mnemonic_file will prompt for password
        with patch.object(typer, "prompt", return_value=password):
            result = runner.invoke(app, ["validate", "--mnemonic-file", str(output_file)])
        assert result.exit_code == 0, f"validate failed: {result.stdout}"
        assert "Mnemonic is VALID" in result.stdout


def test_bip39_prompt_passphrase():
    """Test that --prompt-bip39-passphrase works correctly via CLI."""
    # 24-word mnemonic
    mnemonic = (
        "actress inmate filter october eagle floor conduct issue rail nominee mixture kid "
        "tunnel thought list tower lobster route ghost cigar bundle oak fiscal pulse"
    )
    passphrase = "test"

    # Expected values
    expected_zpub = (
        "zpub6s3NLrmr3UN8Z5oWuFMozCWGHNKYPvHNB15pmjaVvHhniwa8fxoBwZmtEGro74sk8affDh"
        "hrehteRWW48DXBTZbUDsutkmTXsGru1TTuNy1"
    )
    expected_first_address = "bc1qw90s2z6etu728elvs0hxh6tda35p465phy9qz4"

    # Create a temporary mnemonic file
    with tempfile.TemporaryDirectory() as tmpdir:
        mnemonic_file = Path(tmpdir) / "test.mnemonic"
        mnemonic_file.write_text(mnemonic)

        # Create a mock backend that returns empty UTXOs (no balance)
        mock_backend = MagicMock(spec=DescriptorWalletBackend)
        mock_backend.get_utxos = AsyncMock(return_value=[])
        mock_backend.close = AsyncMock()
        mock_backend.address_has_history = AsyncMock(return_value=False)
        mock_backend.supports_watch_address = False
        mock_backend.supports_descriptor_scan = False

        # Mock typer.prompt to return the passphrase
        with (
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            patch.object(typer, "prompt", return_value=passphrase) as mock_prompt,
            _patch_wallet_sync_noop(),
        ):
            # Run 'info --extended --prompt-bip39-passphrase' command
            # Note: explicitly use descriptor_wallet backend since descriptor_wallet is default
            result = runner.invoke(
                app,
                [
                    "info",
                    "--mnemonic-file",
                    str(mnemonic_file),
                    "--prompt-bip39-passphrase",
                    "--network",
                    "mainnet",
                    "--backend",
                    "descriptor_wallet",  # Use descriptor_wallet to match the mocked backend
                    "--extended",
                    "--gap",
                    "1",  # Only show first address
                ],
                input="y\n",
            )

            # Debug output
            if result.exit_code != 0:
                print("STDOUT:", result.stdout)
                if result.exception:
                    print("EXCEPTION:", result.exception)
                    import traceback

                    traceback.print_exception(
                        type(result.exception), result.exception, result.exception.__traceback__
                    )

            assert result.exit_code == 0, f"info command failed: {result.stdout}"

            # Verify typer.prompt was called with hide_input=True
            mock_prompt.assert_called_once()
            call_args = mock_prompt.call_args
            call_kwargs = call_args.kwargs

            # Check that hide_input=True was passed
            assert call_kwargs.get("hide_input") is True, "Should prompt with hide_input=True"

            # Check that the first positional argument (the prompt text) mentions BIP39
            assert len(call_args.args) > 0, "Should have at least one positional argument"
            prompt_text = call_args.args[0]
            assert "BIP39 passphrase" in prompt_text, (
                f"Prompt text should mention BIP39, got: {prompt_text}"
            )

            # Verify zpub appears in output (confirms passphrase was used)
            assert expected_zpub in result.stdout, f"zpub not found in output:\n{result.stdout}"

            # Verify first address appears in output
            assert expected_first_address in result.stdout, (
                f"First address not found in output:\n{result.stdout}"
            )


def test_send_respects_config_block_target():
    """
    Test that 'send' command uses the configured default_fee_block_target
    when no --block-target is provided via CLI.
    """
    # Mock backend
    mock_backend = MagicMock(spec=DescriptorWalletBackend)
    mock_backend.estimate_fee = AsyncMock(return_value=1.0)  # 1 sat/vB
    mock_backend.get_balance = AsyncMock(return_value=100000)
    mock_backend.get_utxos = AsyncMock(return_value=[])  # Empty to stop execution early
    mock_backend.close = AsyncMock()

    # We expect the configured value (6) to be used, not the default (3)
    expected_target = 6

    # Set environment variable to override config
    env = os.environ.copy()
    env["WALLET__DEFAULT_FEE_BLOCK_TARGET"] = str(expected_target)

    with patch.dict(os.environ, env):
        with (
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            _patch_wallet_sync_noop(),
        ):
            # Mock WalletService to avoid initialization issues
            mock_wallet = MagicMock()
            mock_wallet.get_balance = AsyncMock(return_value=100000)
            mock_wallet.get_utxos = AsyncMock(
                return_value=[]
            )  # Return empty to trigger "No UTXOs available" and exit
            mock_wallet.close = AsyncMock()
            mock_wallet.sync_all = AsyncMock()
            mock_wallet.sync_with_registered_bonds = AsyncMock(return_value={})
            mock_wallet.is_descriptor_wallet_ready = AsyncMock(return_value=True)

            # Patch where it is defined, so the local import gets the mock
            with patch("jmwallet.wallet.service.WalletService", return_value=mock_wallet):
                # Run send command
                # We expect it to fail with "No UTXOs available" but that's fine,
                # we just want to check estimate_fee call
                # Use MNEMONIC env var instead of --mnemonic CLI arg (removed for security)
                runner.invoke(
                    app,
                    [
                        "send",
                        "bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
                        "--amount",
                        "1000",
                        "--network",
                        "regtest",
                        "--backend",
                        "descriptor_wallet",
                    ],
                    env={
                        "MNEMONIC": "abandon abandon abandon abandon abandon abandon "
                        "abandon abandon abandon abandon abandon about",
                        "WALLET__DEFAULT_FEE_BLOCK_TARGET": str(expected_target),
                    },
                )

                # It should have called estimate_fee
                # If the bug is present, it will be called with 3 (hardcoded default)
                # If fixed, it will be called with 6 (from env var)
                try:
                    mock_backend.estimate_fee.assert_called_with(expected_target)
                except AssertionError as e:
                    print(f"Assertion failed: {e}")
                    # Check what it was actually called with
                    if mock_backend.estimate_fee.call_args:
                        print(f"Actually called with: {mock_backend.estimate_fee.call_args}")
                    raise e


def test_send_help_exposes_no_broadcast_flag() -> None:
    """``jm-wallet send`` should expose ``--no-broadcast`` so the default-True
    ``--broadcast`` flag can be negated from the CLI (regression for #28)."""
    result = runner.invoke(app, ["send", "--help"], prog_name="jm-wallet")
    output = click.unstyle(result.stdout)

    assert result.exit_code == 0, output
    assert "--broadcast" in output
    assert "--no-broadcast" in output


def test_send_help_exposes_rbf_opt_out() -> None:
    result = runner.invoke(app, ["send", "--help"], prog_name="jm-wallet")
    output = click.unstyle(result.stdout)

    assert result.exit_code == 0, output
    assert "--rbf" in output
    assert "--no-rbf" in output


def test_send_sweep_requires_explicit_mixdepth() -> None:
    with patch("jmwallet.cli.send.resolve_mnemonic") as mock_resolve:
        result = runner.invoke(
            app,
            ["send", "bcrt1qtestdestination000000000000000000000000000", "--amount", "0"],
        )

    assert result.exit_code == 1
    mock_resolve.assert_not_called()


def test_send_rejects_excessive_manual_fee_rate():
    """send should fail fast on absurdly high manual fee rate."""
    with patch("jmwallet.cli.send.resolve_mnemonic") as mock_resolve:
        result = runner.invoke(
            app,
            [
                "send",
                "bcrt1qtestdestination000000000000000000000000000",
                "--amount",
                "1000",
                "--network",
                "regtest",
                "--backend",
                "descriptor_wallet",
                "--fee-rate",
                "2000",
            ],
            env={
                "MNEMONIC": "abandon abandon abandon abandon abandon abandon "
                "abandon abandon abandon abandon abandon about"
            },
        )

    assert result.exit_code == 1
    mock_resolve.assert_not_called()


def test_send_rejects_zero_manual_fee_rate():
    """send should reject zero manual fee rate."""
    with patch("jmwallet.cli.send.resolve_mnemonic") as mock_resolve:
        result = runner.invoke(
            app,
            [
                "send",
                "bcrt1qtestdestination000000000000000000000000000",
                "--amount",
                "1000",
                "--network",
                "regtest",
                "--backend",
                "descriptor_wallet",
                "--fee-rate",
                "0",
            ],
            env={
                "MNEMONIC": "abandon abandon abandon abandon abandon abandon "
                "abandon abandon abandon abandon abandon about"
            },
        )

    assert result.exit_code == 1
    mock_resolve.assert_not_called()


def test_send_rejects_nan_manual_fee_rate():
    """send should reject NaN manual fee rate before mnemonic resolution."""
    with patch("jmwallet.cli.send.resolve_mnemonic") as mock_resolve:
        result = runner.invoke(
            app,
            [
                "send",
                "bcrt1qtestdestination000000000000000000000000000",
                "--amount",
                "1000",
                "--network",
                "regtest",
                "--backend",
                "descriptor_wallet",
                "--fee-rate",
                "nan",
            ],
            env={
                "MNEMONIC": "abandon abandon abandon abandon abandon abandon "
                "abandon abandon abandon abandon abandon about"
            },
        )

    assert result.exit_code == 1
    mock_resolve.assert_not_called()


@pytest.mark.parametrize("backend_txid", [None, ""])
def test_send_uses_local_txid_when_backend_omits_it(backend_txid: str | None) -> None:
    from jmwallet.cli.send import _resolve_broadcast_txid

    with patch("jmwallet.wallet.spend.get_txid", return_value="local_txid") as mock_get_txid:
        txid = _resolve_broadcast_txid("signed_tx_hex", backend_txid)

    assert txid == "local_txid"
    mock_get_txid.assert_called_once_with("signed_tx_hex")


def test_send_uses_local_txid_when_backend_disagrees() -> None:
    from jmwallet.cli.send import _resolve_broadcast_txid

    with patch("jmwallet.wallet.spend.get_txid", return_value="local_txid") as mock_get_txid:
        txid = _resolve_broadcast_txid("signed_tx_hex", "backend_txid")

    assert txid == "local_txid"
    mock_get_txid.assert_called_once_with("signed_tx_hex")


def test_send_skips_finalization_when_history_append_failed(tmp_path: Path) -> None:
    from jmwallet.cli.send import _finalize_send_history_entry

    with patch("jmwallet.history.update_send_awaiting_broadcast") as mock_update:
        _finalize_send_history_entry(
            MagicMock(),
            txid="txid",
            success=True,
            failure_reason="",
            data_dir=tmp_path,
            history_persisted=False,
        )

    mock_update.assert_not_called()


def test_send_warns_when_history_row_cannot_be_finalized(tmp_path: Path) -> None:
    from jmwallet.cli.send import _finalize_send_history_entry

    with (
        patch("jmwallet.history.update_send_awaiting_broadcast", return_value=False),
        patch("jmwallet.cli.send.logger.warning") as mock_warning,
    ):
        _finalize_send_history_entry(
            MagicMock(),
            txid="txid",
            success=True,
            failure_reason="",
            data_dir=tmp_path,
            history_persisted=True,
        )

    mock_warning.assert_called_once_with(
        "Could not find pre-broadcast send history entry to finalize"
    )


@contextmanager
def _mock_send_execution(tmp_path: Path) -> Iterator[tuple[ResolvedBackendSettings, MagicMock]]:
    from jmwallet.wallet.models import UTXOInfo

    backend_settings = ResolvedBackendSettings(
        network="regtest",
        bitcoin_network="regtest",
        backend_type="descriptor_wallet",
        rpc_url="http://127.0.0.1:18443",
        rpc_user="user",
        rpc_password="pass",
        neutrino_url="",
        neutrino_add_peers=[],
        data_dir=tmp_path,
        scan_start_height=None,
    )
    utxo = UTXOInfo(
        txid="a" * 64,
        vout=0,
        value=100_000,
        address="bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
        confirmations=6,
        scriptpubkey="0014" + "11" * 20,
        path="m/84'/1'/0'/0/0",
        mixdepth=0,
    )

    mocks = MagicMock()
    mocks.backend = MagicMock(spec=DescriptorWalletBackend)
    mocks.backend.get_mempool_min_fee = AsyncMock(return_value=None)
    mocks.backend.get_block_height = AsyncMock(return_value=840_000)
    mocks.backend.broadcast_transaction = AsyncMock(return_value="backend_txid")
    mocks.backend.test_mempool_accept = AsyncMock()
    mocks.wallet = MagicMock()
    mocks.wallet.wallet_fingerprint = "wallet_fingerprint"
    mocks.wallet.sync_with_registered_bonds = AsyncMock(return_value={})
    mocks.wallet.get_balance = AsyncMock(return_value=utxo.value)
    mocks.wallet.get_utxos = AsyncMock(return_value=[utxo])
    mocks.wallet.get_locked_input_outpoints.return_value = set()
    mocks.wallet.sign_input.return_value = MagicMock(witness=[b"signature", b"pubkey"])
    mocks.wallet.close = AsyncMock()
    mocks.send_entry = MagicMock()

    with (
        patch(
            "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
            _stub_backend_class(mocks.backend),
        ),
        patch("jmwallet.wallet.service.WalletService", return_value=mocks.wallet),
        patch("jmwallet.cli.send.estimate_fee", return_value=(200, 200)),
        patch("jmwallet.history.create_send_history_entry", return_value=mocks.send_entry),
        patch("jmwallet.history.append_history_entry") as mocks.append_history,
        patch(
            "jmwallet.cli.send._resolve_broadcast_txid", return_value="resolved_txid"
        ) as mocks.resolve_txid,
        patch("jmwallet.cli.send._finalize_send_history_entry") as mocks.finalize_history,
    ):
        yield backend_settings, mocks


async def _run_mock_send(
    backend_settings: ResolvedBackendSettings,
    *,
    broadcast: bool = True,
    skip_confirmation: bool = True,
    interactive_utxo_selection: bool = False,
    rbf: bool = True,
) -> None:
    from jmwallet.cli.send import _send_transaction

    await _send_transaction(
        mnemonic="abandon " * 11 + "about",
        destination="bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
        amount=0,
        mixdepth=0,
        fee_rate=1.0,
        block_target=None,
        backend_settings=backend_settings,
        broadcast=broadcast,
        skip_confirmation=skip_confirmation,
        interactive_utxo_selection=interactive_utxo_selection,
        rbf=rbf,
    )


@pytest.mark.asyncio
async def test_send_cli_rejects_known_reused_change_before_signing(tmp_path: Path) -> None:
    from jmwallet.cli.send import _send_transaction
    from jmwallet.wallet.service import WalletService

    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        wallet = WalletService(
            mnemonic="abandon " * 11 + "about",
            backend=mocks.backend,
            network="regtest",
            data_dir=tmp_path,
        )
        change = wallet.get_address(0, 1, 0)
        wallet.addresses_with_history.add(change)
        mocks.wallet.get_new_internal_address.return_value = change
        mocks.wallet.get_key_for_address.return_value = wallet.get_key_for_address(change)
        mocks.wallet.validate_generated_outputs.side_effect = wallet.validate_generated_outputs

        with pytest.raises(typer.Exit) as exc:
            await _send_transaction(
                mnemonic="abandon " * 11 + "about",
                destination="bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
                amount=50_000,
                mixdepth=0,
                fee_rate=1.0,
                block_target=None,
                backend_settings=backend_settings,
                skip_confirmation=True,
                broadcast=True,
                interactive_utxo_selection=False,
            )

        assert exc.value.exit_code == 1
        mocks.wallet.sign_input.assert_not_called()
        mocks.backend.broadcast_transaction.assert_not_awaited()
        mocks.append_history.assert_not_called()
        assert mocks.wallet.validate_generated_outputs.call_args.args[1]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rbf", "expected_sequence"),
    [(True, 0xFFFFFFFD), (False, 0xFFFFFFFE)],
)
async def test_send_serializes_locktime_and_requested_rbf_policy(
    tmp_path: Path,
    rbf: bool,
    expected_sequence: int,
) -> None:
    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        await _run_mock_send(backend_settings, rbf=rbf)

    tx_hex = mocks.backend.broadcast_transaction.call_args.args[0]
    parsed = parse_transaction(tx_hex)
    assert parsed.version == 2
    assert 839_901 <= parsed.locktime <= 840_000
    assert {tx_input.sequence for tx_input in parsed.inputs} == {expected_sequence}


@pytest.mark.asyncio
async def test_send_exits_one_when_interactive_utxo_selection_is_cancelled(
    tmp_path: Path,
) -> None:
    """Cancelling UTXO selection must not sign or broadcast a transaction."""
    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        mocks.wallet.mixdepth_count = 1
        mocks.wallet.get_utxo_label_from_wallet.return_value = "deposit"
        with patch("jmwallet.utxo_selector.select_utxos_interactive", return_value=[]) as selector:
            with pytest.raises(typer.Exit) as exc_info:
                await _run_mock_send(backend_settings, interactive_utxo_selection=True)

    assert exc_info.value.exit_code == 1
    selector.assert_called_once()
    mocks.wallet.sign_input.assert_not_called()
    mocks.backend.broadcast_transaction.assert_not_awaited()
    mocks.wallet.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_interactive_selection_marks_leased_inputs_unavailable(tmp_path: Path) -> None:
    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        mocks.wallet.mixdepth_count = 1
        locked_outpoints = {("a" * 64, 0)}
        mocks.wallet.get_locked_input_outpoints.return_value = locked_outpoints
        with patch("jmwallet.utxo_selector.select_utxos_interactive", return_value=[]) as selector:
            with pytest.raises(typer.Exit):
                await _run_mock_send(backend_settings, interactive_utxo_selection=True)

    assert selector.call_args.kwargs["excluded_outpoints"] == locked_outpoints
    mocks.wallet.sign_input.assert_not_called()


@pytest.mark.asyncio
async def test_send_sweep_does_not_spend_leased_input(tmp_path: Path) -> None:
    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        mocks.wallet.get_locked_input_outpoints.return_value = {("a" * 64, 0)}

        with pytest.raises(typer.Exit):
            await _run_mock_send(backend_settings)

    mocks.wallet.sign_input.assert_not_called()
    mocks.backend.broadcast_transaction.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_rechecks_lease_immediately_before_signing(tmp_path: Path) -> None:
    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        mocks.wallet.get_locked_input_outpoints.side_effect = [set(), {("a" * 64, 0)}]

        with pytest.raises(typer.Exit):
            await _run_mock_send(backend_settings)

    mocks.wallet.sign_input.assert_not_called()
    mocks.backend.broadcast_transaction.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_exits_one_when_transaction_confirmation_is_declined(
    tmp_path: Path,
) -> None:
    """Declining confirmation must not sign or broadcast a transaction."""
    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        with patch(
            "jmcore.confirmation.confirm_transaction", return_value=False
        ) as mock_confirm_transaction:
            with pytest.raises(typer.Exit) as exc_info:
                await _run_mock_send(backend_settings, skip_confirmation=False)

    assert exc_info.value.exit_code == 1
    mock_confirm_transaction.assert_called_once()
    mocks.wallet.sign_input.assert_not_called()
    mocks.backend.broadcast_transaction.assert_not_awaited()
    mocks.wallet.close.assert_awaited_once()


def test_send_cli_preserves_async_cancellation_exit_code(tmp_path: Path) -> None:
    """Typer must preserve the cancellation exit code raised by asyncio.run."""
    settings = MagicMock()
    settings.wallet.max_fee_rate_sat_vb = 1_000.0
    resolved_mnemonic = MagicMock(
        mnemonic="abandon " * 11 + "about",
        bip39_passphrase="",
        creation_height=None,
    )

    with _mock_send_execution(tmp_path) as (backend_settings, _mocks):
        with (
            patch("jmwallet.cli.send.setup_cli", return_value=settings),
            patch("jmwallet.cli.send.resolve_mnemonic", return_value=resolved_mnemonic),
            patch("jmwallet.cli.send.resolve_backend_settings", return_value=backend_settings),
            patch(
                "jmwallet.cli.send._send_transaction",
                new=AsyncMock(side_effect=typer.Exit(1)),
            ),
        ):
            result = runner.invoke(
                app,
                [
                    "send",
                    "bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
                    "--amount",
                    "1",
                    "--fee-rate",
                    "1",
                    "--network",
                    "regtest",
                    "--backend",
                    "descriptor_wallet",
                ],
            )

    assert result.exit_code == 1


@pytest.mark.parametrize(
    ("destination", "network"),
    [
        ("bc1qxxx", "mainnet"),
        ("bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7q", "regtest"),
        ("bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m", "testnet"),
    ],
)
def test_send_rejects_invalid_destination_before_mnemonic(destination: str, network: str) -> None:
    settings = MagicMock()
    settings.wallet.max_fee_rate_sat_vb = 1_000.0
    backend_settings = MagicMock(network=network)

    with (
        patch("jmwallet.cli.send.setup_cli", return_value=settings),
        patch("jmwallet.cli.send.resolve_backend_settings", return_value=backend_settings),
        patch("jmwallet.cli.send.resolve_mnemonic") as resolve_mnemonic,
        patch("jmwallet.cli.send._send_transaction", new_callable=AsyncMock) as send_transaction,
        patch("jmwallet.cli.send.logger") as send_logger,
    ):
        result = runner.invoke(
            app,
            ["send", "--select-utxos", "--prompt-bip39-passphrase", destination],
        )

    assert result.exit_code == 1
    send_logger.error.assert_called_once_with(
        "Invalid address (bad checksum, format, or wrong network)"
    )
    resolve_mnemonic.assert_not_called()
    send_transaction.assert_not_called()


@pytest.mark.parametrize(
    ("configured_network", "cli_network"),
    [("regtest", None), ("signet", "regtest")],
)
def test_send_validates_destination_with_effective_network(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured_network: str,
    cli_network: str | None,
) -> None:
    from jmcore.settings import reset_settings

    config_file = tmp_path / "config.toml"
    config_file.write_text(f'[network_config]\nnetwork = "{configured_network}"\n')
    monkeypatch.setenv("JOINMARKET_CONFIG_FILE", str(config_file))
    monkeypatch.setenv("JOINMARKET_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("NETWORK_CONFIG__NETWORK", raising=False)
    command = [
        "send",
        "bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
        "--select-utxos",
    ]
    if cli_network is not None:
        command.extend(["--network", cli_network])

    reset_settings()
    try:
        with (
            patch("jmwallet.cli.send.resolve_mnemonic", return_value=MagicMock()),
            patch(
                "jmwallet.cli.send._send_transaction", new_callable=AsyncMock
            ) as send_transaction,
        ):
            result = runner.invoke(app, command)
    finally:
        reset_settings()

    assert result.exit_code == 0, result.output
    send_transaction.assert_awaited_once()
    assert send_transaction.await_args is not None
    assert send_transaction.await_args.args[6].network == "regtest"


def test_send_select_utxos_does_not_require_amount_or_mixdepth() -> None:
    settings = MagicMock()
    settings.wallet.max_fee_rate_sat_vb = 1_000.0
    settings.wallet.default_fee_block_target = 3
    settings.wallet.mixdepth_count = 5
    settings.wallet.max_sats_freeze_reuse = -1
    settings.wallet.reconstruct_history = True
    resolved_mnemonic = MagicMock(
        mnemonic="abandon " * 11 + "about",
        bip39_passphrase="",
        creation_height=None,
    )
    backend_settings = MagicMock(network="regtest")

    with (
        patch("jmwallet.cli.send.setup_cli", return_value=settings),
        patch("jmwallet.cli.send.resolve_mnemonic", return_value=resolved_mnemonic),
        patch("jmwallet.cli.send.resolve_backend_settings", return_value=backend_settings),
        patch("jmwallet.cli.send._send_transaction", new_callable=AsyncMock) as mock_send,
    ):
        result = runner.invoke(
            app,
            [
                "send",
                "bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
                "--select-utxos",
            ],
        )

    assert result.exit_code == 0, result.output
    assert mock_send.await_args is not None
    assert mock_send.await_args.args[2] == 0
    assert mock_send.await_args.args[3] is None
    assert mock_send.await_args.args[9] is True


@pytest.mark.asyncio
async def test_send_finalizes_with_resolved_txid(tmp_path: Path) -> None:
    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        mocks.backend.broadcast_transaction.return_value = None

        await _run_mock_send(backend_settings)

    tx_hex = mocks.backend.broadcast_transaction.await_args.args[0]
    mocks.resolve_txid.assert_called_once_with(tx_hex, None)
    mocks.finalize_history.assert_called_once_with(
        mocks.send_entry,
        txid="resolved_txid",
        success=True,
        failure_reason="",
        data_dir=tmp_path,
        history_persisted=True,
    )
    mocks.wallet.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_aborts_before_broadcast_when_history_append_fails(tmp_path: Path) -> None:
    from jmwallet.history import HistoryWriteError

    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        mocks.append_history.side_effect = HistoryWriteError("history unavailable")

        with pytest.raises(HistoryWriteError, match="history unavailable"):
            await _run_mock_send(backend_settings)

    mocks.backend.broadcast_transaction.assert_not_awaited()
    mocks.finalize_history.assert_not_called()


@pytest.mark.asyncio
async def test_send_finalizes_and_reraises_broadcast_failure(tmp_path: Path) -> None:
    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        broadcast_error = RuntimeError("broadcast failed")
        mocks.backend.broadcast_transaction.side_effect = broadcast_error

        with pytest.raises(RuntimeError, match="broadcast failed"):
            await _run_mock_send(backend_settings)

    mocks.resolve_txid.assert_not_called()
    mocks.finalize_history.assert_called_once_with(
        mocks.send_entry,
        txid="",
        success=False,
        failure_reason="broadcast failed",
        data_dir=tmp_path,
        history_persisted=True,
    )
    mocks.wallet.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_without_broadcast_keeps_pending_history(tmp_path: Path) -> None:
    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        await _run_mock_send(backend_settings, broadcast=False)

    mocks.append_history.assert_called_once_with(mocks.send_entry, data_dir=tmp_path)
    mocks.backend.broadcast_transaction.assert_not_awaited()
    mocks.resolve_txid.assert_not_called()
    mocks.finalize_history.assert_not_called()
    mocks.wallet.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_rejects_mempool_floor_above_fee_cap():
    from jmcore.cli_common import ResolvedBackendSettings

    from jmwallet.cli.send import _send_transaction

    with tempfile.TemporaryDirectory() as tmpdir:
        backend_settings = ResolvedBackendSettings(
            network="regtest",
            bitcoin_network="regtest",
            backend_type="descriptor_wallet",
            rpc_url="http://127.0.0.1:18443",
            rpc_user="user",
            rpc_password="pass",
            neutrino_url="",
            neutrino_add_peers=[],
            data_dir=Path(tmpdir),
        )
        mock_backend = MagicMock(spec=DescriptorWalletBackend)
        mock_backend.get_mempool_min_fee = AsyncMock(return_value=2_000.0)

        with (
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            patch("jmwallet.wallet.service.WalletService") as mock_wallet_service,
            pytest.raises(typer.Exit) as exc_info,
        ):
            await _send_transaction(
                mnemonic="abandon " * 11 + "about",
                destination="bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
                amount=10_000,
                mixdepth=0,
                fee_rate=1.0,
                block_target=None,
                backend_settings=backend_settings,
                broadcast=False,
                skip_confirmation=True,
                interactive_utxo_selection=False,
                max_fee_rate_sat_vb=1_000.0,
            )

        assert exc_info.value.exit_code == 1
        mock_wallet_service.assert_not_called()


@pytest.mark.asyncio
async def test_send_fails_when_change_key_unavailable():
    """_send_transaction should fail fast when change key derivation fails."""
    from jmcore.cli_common import ResolvedBackendSettings

    from jmwallet.cli.send import _send_transaction
    from jmwallet.wallet.models import UTXOInfo

    with tempfile.TemporaryDirectory() as tmpdir:
        backend_settings = ResolvedBackendSettings(
            network="regtest",
            bitcoin_network="regtest",
            backend_type="descriptor_wallet",
            rpc_url="http://127.0.0.1:18443",
            rpc_user="user",
            rpc_password="pass",
            neutrino_url="",
            neutrino_add_peers=[],
            data_dir=Path(tmpdir),
            scan_start_height=None,
        )

        mock_backend = MagicMock(spec=DescriptorWalletBackend)
        mock_backend.get_mempool_min_fee = AsyncMock(return_value=None)
        mock_backend.estimate_fee = AsyncMock(return_value=1.0)

        input_addr = "bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m"
        change_addr = "bcrt1q0f3u4n4h3g6l6e5f8x4v8z5m6k7n8p9r0t6y"
        utxo = UTXOInfo(
            txid="a" * 64,
            vout=0,
            value=100_000,
            address=input_addr,
            confirmations=6,
            scriptpubkey="0014" + "11" * 20,
            path="m/84'/1'/0'/0/0",
            mixdepth=0,
        )

        mock_wallet = MagicMock()
        mock_wallet.sync_all = AsyncMock()
        mock_wallet.sync_with_registered_bonds = AsyncMock(return_value={})
        mock_wallet.is_descriptor_wallet_ready = AsyncMock(return_value=True)
        mock_wallet.sync_with_descriptor_wallet = AsyncMock(return_value=[utxo])
        mock_wallet.get_balance = AsyncMock(return_value=100_000)
        mock_wallet.get_utxos = AsyncMock(return_value=[utxo])
        mock_wallet.close = AsyncMock()
        mock_wallet.get_new_internal_address.return_value = change_addr
        mock_wallet.get_key_for_address.side_effect = lambda address: (
            None if address == change_addr else MagicMock()
        )

        with (
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            patch("jmwallet.wallet.service.WalletService", return_value=mock_wallet),
        ):
            with pytest.raises(typer.Exit) as exc_info:
                await _send_transaction(
                    mnemonic="abandon " * 11 + "about",
                    destination="bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
                    amount=10_000,
                    mixdepth=0,
                    fee_rate=1.0,
                    block_target=None,
                    backend_settings=backend_settings,
                    broadcast=False,
                    skip_confirmation=True,
                    interactive_utxo_selection=False,
                    bip39_passphrase="",
                )

        assert exc_info.value.exit_code == 1
        mock_wallet.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_send_reports_dust_change_as_actual_fee():
    """The displayed fee must equal inputs minus outputs when change is omitted."""
    from jmcore.cli_common import ResolvedBackendSettings

    from jmwallet.cli.send import _send_transaction
    from jmwallet.wallet.models import UTXOInfo

    class StopAfterConfirmationError(Exception):
        pass

    with tempfile.TemporaryDirectory() as tmpdir:
        backend_settings = ResolvedBackendSettings(
            network="regtest",
            bitcoin_network="regtest",
            backend_type="descriptor_wallet",
            rpc_url="http://127.0.0.1:18443",
            rpc_user="user",
            rpc_password="pass",
            neutrino_url="",
            neutrino_add_peers=[],
            data_dir=Path(tmpdir),
            scan_start_height=None,
        )
        mock_backend = MagicMock(spec=DescriptorWalletBackend)
        mock_backend.get_mempool_min_fee = AsyncMock(return_value=None)
        utxo = UTXOInfo(
            txid="a" * 64,
            vout=0,
            value=10_500,
            address="bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
            confirmations=6,
            scriptpubkey="0014" + "11" * 20,
            path="m/84'/1'/0'/0/0",
            mixdepth=0,
        )
        mock_wallet = MagicMock()
        mock_wallet.sync_with_registered_bonds = AsyncMock(return_value={})
        mock_wallet.get_balance = AsyncMock(return_value=utxo.value)
        mock_wallet.get_utxos = AsyncMock(return_value=[utxo])
        mock_wallet.close = AsyncMock()

        def assert_confirmation_fee(*args: object, **kwargs: object) -> None:
            assert kwargs["mining_fee"] == 500
            raise StopAfterConfirmationError

        with (
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            patch("jmwallet.wallet.service.WalletService", return_value=mock_wallet),
            patch("jmwallet.cli.send.estimate_fee", return_value=(200, 200)),
            patch(
                "jmcore.confirmation.confirm_transaction",
                side_effect=assert_confirmation_fee,
            ),
            pytest.raises(StopAfterConfirmationError),
        ):
            await _send_transaction(
                mnemonic="abandon " * 11 + "about",
                destination="bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
                amount=10_000,
                mixdepth=0,
                fee_rate=1.0,
                block_target=None,
                backend_settings=backend_settings,
                broadcast=False,
                skip_confirmation=True,
                interactive_utxo_selection=False,
            )

        mock_wallet.close.assert_awaited_once()


def test_history_command_status_display(monkeypatch):
    """Test status display for pending, failed, timed-out, and successful transactions."""
    from jmwallet.history import (
        MONITORING_TIMEOUT_REASON_PREFIX,
        append_history_entry,
        create_taker_history_entry,
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        data_dir = Path(tmpdir)
        # Isolate from the host's configured/default wallet so the active-
        # wallet scoping (issue #523) does not hide these untagged rows.
        monkeypatch.setenv("JOINMARKET_DATA_DIR", str(data_dir))
        monkeypatch.delenv("MNEMONIC_FILE", raising=False)
        monkeypatch.delenv("MNEMONIC", raising=False)

        # Create a pending transaction (broadcast but awaiting confirmation)
        # Note: create_taker_history_entry defaults to "Awaiting transaction",
        # but after broadcast it becomes "Pending confirmation"
        pending_entry = create_taker_history_entry(
            maker_nicks=["J5maker1"],
            cj_amount=100000,
            total_maker_fees=500,
            mining_fee=100,
            destination="bc1qpending...",
            change_address="bc1qpendingchange...",
            source_mixdepth=0,
            selected_utxos=[("utxo1", 0)],
            txid="a" * 64,
            failure_reason="Pending confirmation",  # After broadcast, waiting for confirmation
        )
        append_history_entry(pending_entry, data_dir)

        # Create a successful transaction
        success_entry = create_taker_history_entry(
            maker_nicks=["J5maker2"],
            cj_amount=200000,
            total_maker_fees=600,
            mining_fee=150,
            destination="bc1qsuccess...",
            change_address="bc1qsuccesschange...",
            source_mixdepth=0,
            selected_utxos=[("utxo2", 0)],
            txid="b" * 64,
            success=True,
        )
        success_entry.confirmations = 3  # Mark as confirmed
        success_entry.failure_reason = ""  # Clear failure reason
        append_history_entry(success_entry, data_dir)

        # Create an actually failed transaction (different failure reason)
        failed_entry = create_taker_history_entry(
            maker_nicks=["J5maker3"],
            cj_amount=150000,
            total_maker_fees=550,
            mining_fee=120,
            destination="bc1qfailed...",
            change_address="bc1qfailedchange...",
            source_mixdepth=0,
            selected_utxos=[("utxo3", 0)],
            txid="c" * 64,
            success=False,
            failure_reason="Maker timeout",
        )
        append_history_entry(failed_entry, data_dir)

        timed_out_entry = create_taker_history_entry(
            maker_nicks=["J5maker4"],
            cj_amount=175000,
            total_maker_fees=575,
            mining_fee=125,
            destination="bc1qtimedout...",
            change_address="bc1qtimedoutchange...",
            source_mixdepth=0,
            selected_utxos=[("utxo4", 0)],
            txid="d" * 64,
            success=False,
            failure_reason=(
                f"{MONITORING_TIMEOUT_REASON_PREFIX} confirmation deadline of 60 minutes elapsed"
            ),
        )
        append_history_entry(timed_out_entry, data_dir)

        # Run the history command
        result = runner.invoke(app, ["history", "--data-dir", str(data_dir)])

        assert result.exit_code == 0, f"history command failed: {result.stdout}"

        # Verify status labels
        assert "[PENDING]" in result.stdout, "Pending transaction should show [PENDING]"
        assert "[FAILED]" in result.stdout, "Failed transaction should show [FAILED]"
        assert "[TIMED OUT]" in result.stdout, "Timed-out transaction should show [TIMED OUT]"

        # Count occurrences to ensure the successful transaction doesn't have a status label
        lines = result.stdout.split("\n")
        status_lines = [
            line for line in lines if "aa" in line or "bb" in line or "cc" in line or "dd" in line
        ]

        # Verify specific txids have correct status
        pending_line = next((line for line in status_lines if "aa" in line), None)
        success_line = next((line for line in status_lines if "bb" in line), None)
        failed_line = next((line for line in status_lines if "cc" in line), None)
        timed_out_line = next((line for line in status_lines if "dd" in line), None)

        assert pending_line and "[PENDING]" in pending_line, "Pending tx should have [PENDING]"
        assert (
            success_line and "[PENDING]" not in success_line and "[FAILED]" not in success_line
        ), "Success tx should have no status label"
        assert failed_line and "[FAILED]" in failed_line, "Failed tx should have [FAILED]"
        assert timed_out_line and "[TIMED OUT]" in timed_out_line, (
            "Timed-out tx should have [TIMED OUT]"
        )


def test_history_stats_marks_reconstructed_estimates() -> None:
    """Aggregate output must not present inferred on-chain fees as exact."""
    from jmwallet.history import TransactionHistoryEntry, append_history_entry

    with tempfile.TemporaryDirectory() as tmpdir:
        data_dir = Path(tmpdir)
        append_history_entry(
            TransactionHistoryEntry(
                timestamp="2024-01-01T00:00:00",
                role="maker",
                txid="ab" * 32,
                cj_amount=100_000,
                fee_received=500,
                net_fee=450,
                source="onchain",
            ),
            data_dir,
        )

        result = runner.invoke(
            app,
            ["history", "--stats", "--all-wallets", "--data-dir", str(data_dir)],
        )

        assert result.exit_code == 0, result.stdout
        assert "Statistics include reconstructed role and fee estimates" in result.stdout


def test_history_stats_honors_role_filter(tmp_path: Path) -> None:
    """Statistics for one role must leave out the other role's CoinJoins."""
    from jmwallet.history import TransactionHistoryEntry, append_history_entry

    append_history_entry(
        TransactionHistoryEntry(
            timestamp="2024-01-01T00:00:00",
            role="maker",
            success=True,
            txid="ab" * 32,
            cj_amount=1_000_000,
        ),
        tmp_path,
    )
    append_history_entry(
        TransactionHistoryEntry(
            timestamp="2024-01-02T00:00:00",
            role="taker",
            txid="cd" * 32,
            cj_amount=3_000_000,
            source="onchain",
        ),
        tmp_path,
    )

    result = runner.invoke(
        app,
        ["history", "--stats", "--role", "maker", "--all-wallets", "--data-dir", str(tmp_path)],
    )

    assert result.exit_code == 0, result.stdout
    stats = " ".join(result.stdout.split())
    assert "Total CoinJoins: 1 As Maker: 1 As Taker: 0 Success Rate: 100.0%" in stats
    assert "Total Volume: 1,000,000 sats" in stats
    assert "Statistics include reconstructed" not in stats


def test_history_command_renders_in_chronological_order(monkeypatch):
    """The rendered history table must show entries oldest-first.

    Users scroll downward and expect the latest transaction to appear at the
    bottom of the table -- matching how a log file reads. The on-disk CSV is
    already chronological (append-only); the CLI used to reverse rows and
    print newest-first, which made tailing the recent activity awkward.
    """
    from jmwallet.history import TransactionHistoryEntry, append_history_entry

    with tempfile.TemporaryDirectory() as tmpdir:
        data_dir = Path(tmpdir)
        # Isolate from the host's configured/default wallet so the active-
        # wallet scoping (issue #523) does not hide these untagged rows.
        monkeypatch.setenv("JOINMARKET_DATA_DIR", str(data_dir))
        monkeypatch.delenv("MNEMONIC_FILE", raising=False)
        monkeypatch.delenv("MNEMONIC", raising=False)

        # Append three entries with strictly increasing timestamps.
        for i, ts in enumerate(
            ["2024-01-01T00:00:00", "2024-01-02T00:00:00", "2024-01-03T00:00:00"]
        ):
            append_history_entry(
                TransactionHistoryEntry(
                    timestamp=ts,
                    txid=f"{chr(ord('a') + i)}" * 64,
                    cj_amount=(i + 1) * 100_000,
                    role="taker",
                ),
                data_dir,
            )

        result = runner.invoke(app, ["history", "--data-dir", str(data_dir)])
        assert result.exit_code == 0, f"history command failed: {result.stdout}"

        # Locate each timestamp in the rendered output. The most recent
        # timestamp must appear AFTER the oldest one (i.e. further down the
        # screen), confirming chronological / oldest-first ordering.
        out = result.stdout
        idx_oldest = out.find("2024-01-01")
        idx_middle = out.find("2024-01-02")
        idx_newest = out.find("2024-01-03")
        assert idx_oldest != -1 and idx_middle != -1 and idx_newest != -1
        assert idx_oldest < idx_middle < idx_newest, (
            "history table should render oldest-first / newest-last;"
            f" got positions oldest={idx_oldest}, middle={idx_middle},"
            f" newest={idx_newest}"
        )


def test_history_command_uses_neutral_amount_for_send() -> None:
    from jmwallet.history import append_history_entry, create_send_history_entry

    with tempfile.TemporaryDirectory() as tmpdir:
        data_dir = Path(tmpdir)
        entry = create_send_history_entry(
            destination="bcrt1qdestination",
            change_address="bcrt1qchange",
            amount=666,
            mining_fee=12,
            source_mixdepth=0,
            selected_utxos=[("ab" * 32, 0)],
            txid="cd" * 32,
        )
        append_history_entry(entry, data_dir)

        table = runner.invoke(
            app,
            ["history", "--all-wallets", "--data-dir", str(data_dir)],
        )
        assert table.exit_code == 0, table.stdout
        send_line = next(line for line in table.stdout.splitlines() if entry.txid in line)
        assert "666" in send_line

        csv_result = runner.invoke(
            app,
            ["history", "--csv", "--all-wallets", "--data-dir", str(data_dir)],
        )
        assert csv_result.exit_code == 0, csv_result.stdout
        rows = list(csv.DictReader(io.StringIO(csv_result.stdout)))
        assert len(rows) == 1
        assert rows[0]["amount"] == "666"
        assert rows[0]["cj_amount"] == "0"


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="requires time.tzset")
def test_history_table_shows_local_time_and_csv_shows_utc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jmwallet.history import TransactionHistoryEntry, append_history_entry

    append_history_entry(
        TransactionHistoryEntry(timestamp="2026-12-20T12:10:50+00:00", txid="cd" * 32), tmp_path
    )
    args = ["history", "--all-wallets", "--data-dir", str(tmp_path)]

    try:
        with monkeypatch.context() as patched:
            patched.setenv("TZ", "Asia/Kolkata")
            time.tzset()
            table = runner.invoke(app, args)
            csv_result = runner.invoke(app, [*args, "--csv"])
    finally:
        time.tzset()

    assert "Timestamp (local)" in table.stdout
    assert "2026-12-20T17:40:50 " in table.stdout
    rows = list(csv.DictReader(io.StringIO(csv_result.stdout)))
    assert rows[0]["timestamp"] == "2026-12-20T12:10:50+00:00"


def test_generate_with_output_auto_saves():
    """Test that --output automatically saves the file."""
    with tempfile.TemporaryDirectory() as tmpdir:
        output_file = Path(tmpdir) / "auto-save.mnemonic"

        # Generate with --output (saves by default now)
        result = runner.invoke(
            app,
            [
                "generate",
                "--output",
                str(output_file),
                "--no-prompt-password",
            ],
        )

        assert result.exit_code == 0, f"generate failed: {result.stdout}"
        assert "GENERATED MNEMONIC" in result.stdout
        assert output_file.exists(), "File should be saved when --output is specified"


def test_generate_with_save_uses_default_path(monkeypatch):
    """Test that default behavior saves to default path."""
    # Ensure no leaked JOINMARKET_DATA_DIR env var overrides Path.home() resolution.
    # Typer's ``envvar="JOINMARKET_DATA_DIR"`` on ``--data-dir`` would otherwise
    # bypass the ``Path.home`` patch below and resolve to a stale directory.
    monkeypatch.delenv("JOINMARKET_DATA_DIR", raising=False)

    with tempfile.TemporaryDirectory() as tmpdir:
        # Override home directory for this test
        with patch.object(Path, "home", return_value=Path(tmpdir)):
            # Generate with defaults (should save to default path with password prompt)
            # Mock the password prompt
            with patch.object(typer, "prompt", side_effect=["testpass", "testpass"]):
                result = runner.invoke(
                    app,
                    [
                        "generate",
                    ],
                )

                assert result.exit_code == 0, f"generate failed: {result.stdout}"
                assert "GENERATED MNEMONIC" in result.stdout

                # Check default path was used
                default_path = Path(tmpdir) / ".joinmarket-ng" / "wallets" / "default.mnemonic"
                assert default_path.exists(), f"Default wallet file not found at {default_path}"


def test_generate_overwrite_protection():
    """Test that generating a wallet with an existing file prompts for confirmation."""
    with tempfile.TemporaryDirectory() as tmpdir:
        output_file = Path(tmpdir) / "existing.mnemonic"

        # Create an existing file
        output_file.parent.mkdir(parents=True, exist_ok=True)
        output_file.write_text("existing mnemonic")

        # Try to generate to existing file (decline overwrite)
        result = runner.invoke(
            app,
            [
                "generate",
                "--output",
                str(output_file),
                "--no-prompt-password",  # Skip password to simplify test
            ],
            input="n\n",  # Decline overwrite
        )

        # Should exit with code 1 (cancelled by user choice, signals no wallet created)
        assert result.exit_code == 1, (
            f"Expected exit 1, got {result.exit_code}. Output: {result.stdout}"
        )
        assert "Overwrite existing wallet file?" in result.stdout
        assert "Wallet generation cancelled" in result.stdout

        # File should still contain original content
        assert output_file.read_text() == "existing mnemonic"

        # Seed should NOT have been shown before the overwrite prompt
        assert "GENERATED MNEMONIC" not in result.stdout

        # Try again with confirmation
        result = runner.invoke(
            app,
            [
                "generate",
                "--output",
                str(output_file),
                "--no-prompt-password",
            ],
            input="y\n",  # Accept overwrite
        )

        assert result.exit_code == 0
        assert "GENERATED MNEMONIC" in result.stdout

        # File should be overwritten
        assert output_file.read_text() != "existing mnemonic"


def test_generate_force_overwrite():
    """Test that --force flag skips overwrite confirmation on generate."""
    with tempfile.TemporaryDirectory() as tmpdir:
        output_file = Path(tmpdir) / "existing.mnemonic"
        output_file.write_text("old content")
        from jmwallet.cli.mnemonic import load_mnemonic_meta, save_mnemonic_meta

        save_mnemonic_meta(
            output_file,
            creation_height=900_000,
            fingerprint="aabbccdd",
        )

        # Generate with --force should overwrite without prompting
        result = runner.invoke(
            app,
            [
                "generate",
                "--output",
                str(output_file),
                "--no-prompt-password",
                "--force",
            ],
        )

        assert result.exit_code == 0, f"generate --force failed: {result.stdout}"
        assert "GENERATED MNEMONIC" in result.stdout
        # File should be overwritten (no longer contains "old content")
        assert output_file.read_text() != "old content"
        # Should NOT show overwrite prompt
        assert "Overwrite existing wallet file?" not in result.stdout
        # Stale fields from the overwritten wallet are gone; the only fingerprint
        # is the new wallet's passphrase-free hint, confirmed on first unlock.
        from jmcore.cli_common import load_mnemonic_from_file

        from jmwallet.backends.descriptor_wallet import get_mnemonic_fingerprint

        new_fingerprint = get_mnemonic_fingerprint(load_mnemonic_from_file(output_file, None))
        assert new_fingerprint != "aabbccdd"
        assert load_mnemonic_meta(output_file) == {
            "fidelity_bond_recovery": "not_required",
            "fingerprint": new_fingerprint,
        }


def test_generate_records_creation_height(monkeypatch):
    """Issue #472: ``generate`` records the current chain tip height in the
    ``.meta`` sidecar so the first sync skips blocks that predate the wallet
    (a brand-new mnemonic cannot have history)."""
    from jmwallet.cli.mnemonic import load_mnemonic_meta

    with tempfile.TemporaryDirectory() as tmpdir:
        monkeypatch.setenv("JOINMARKET_DATA_DIR", tmpdir)
        output_file = Path(tmpdir) / "wallets" / "new.mnemonic"

        with patch(
            "jmwallet.cli.wallet._fetch_current_block_height",
            AsyncMock(return_value=880_123),
        ):
            result = runner.invoke(
                app,
                ["generate", "--output", str(output_file), "--no-prompt-password"],
            )

        assert result.exit_code == 0, f"generate failed: {result.stdout}"
        assert "Recorded wallet creation height 880123" in result.stdout

        meta = load_mnemonic_meta(output_file)
        assert meta.get("creation_height") == 880_123
        assert meta.get("fidelity_bond_recovery") == "not_required"


def test_generate_succeeds_when_backend_unreachable(monkeypatch):
    """The creation-height lookup is best-effort: wallet generation must
    succeed (without metadata) when no backend is reachable."""
    from jmwallet.cli.mnemonic import load_mnemonic_meta

    with tempfile.TemporaryDirectory() as tmpdir:
        monkeypatch.setenv("JOINMARKET_DATA_DIR", tmpdir)
        output_file = Path(tmpdir) / "wallets" / "new.mnemonic"

        # The module-level autouse fixture already patches the tip lookup to
        # raise ConnectionError.
        result = runner.invoke(
            app,
            ["generate", "--output", str(output_file), "--no-prompt-password"],
        )

        assert result.exit_code == 0, f"generate failed: {result.stdout}"
        assert output_file.exists()
        meta = load_mnemonic_meta(output_file)
        assert "creation_height" not in meta
        assert meta.get("fidelity_bond_recovery") == "not_required"


def test_generate_invalid_height_not_recorded(monkeypatch):
    """A non-positive tip height (unsynced/broken backend) is not recorded."""
    from jmwallet.cli.mnemonic import load_mnemonic_meta

    with tempfile.TemporaryDirectory() as tmpdir:
        monkeypatch.setenv("JOINMARKET_DATA_DIR", tmpdir)
        output_file = Path(tmpdir) / "wallets" / "new.mnemonic"

        with patch(
            "jmwallet.cli.wallet._fetch_current_block_height",
            AsyncMock(return_value=0),
        ):
            result = runner.invoke(
                app,
                ["generate", "--output", str(output_file), "--no-prompt-password"],
            )

        assert result.exit_code == 0, f"generate failed: {result.stdout}"
        assert "creation_height" not in load_mnemonic_meta(output_file)


def test_fetch_current_block_height_uses_descriptor_backend():
    """The tip lookup instantiates the configured backend and closes it."""
    import asyncio as _asyncio

    from jmcore.cli_common import ResolvedBackendSettings

    backend_settings = ResolvedBackendSettings(
        network="mainnet",
        bitcoin_network="mainnet",
        backend_type="descriptor_wallet",
        rpc_url="http://127.0.0.1:8332",
        rpc_user="user",
        rpc_password="pass",
        neutrino_url="http://127.0.0.1:8334",
        neutrino_add_peers=[],
        data_dir=Path("/tmp"),
        scan_start_height=None,
        neutrino_tls_cert=None,
        neutrino_auth_token=None,
    )

    with (
        patch.object(
            DescriptorWalletBackend, "get_block_height", AsyncMock(return_value=900_000)
        ) as mock_height,
        patch.object(DescriptorWalletBackend, "close", AsyncMock()) as mock_close,
    ):
        height = _asyncio.run(_real_fetch_current_block_height(backend_settings))

    assert height == 900_000
    mock_height.assert_awaited_once()
    mock_close.assert_awaited_once()


def test_info_uses_default_wallet(monkeypatch):
    """Test that info command can use default wallet path."""
    # Ensure no leaked JOINMARKET_DATA_DIR env var overrides Path.home() resolution.
    monkeypatch.delenv("JOINMARKET_DATA_DIR", raising=False)

    with tempfile.TemporaryDirectory() as tmpdir:
        # Create default wallet
        default_wallet = Path(tmpdir) / ".joinmarket-ng" / "wallets" / "default.mnemonic"
        default_wallet.parent.mkdir(parents=True, exist_ok=True)

        # Generate and save a valid mnemonic
        from jmwallet.cli import generate_mnemonic_secure, save_mnemonic_file

        mnemonic = generate_mnemonic_secure()
        save_mnemonic_file(mnemonic, default_wallet, None)

        # Mock backend
        mock_backend = MagicMock(spec=DescriptorWalletBackend)
        mock_backend.get_utxos = AsyncMock(return_value=[])
        mock_backend.close = AsyncMock()
        mock_backend.address_has_history = AsyncMock(return_value=False)
        mock_backend.supports_watch_address = False
        mock_backend.supports_descriptor_scan = False

        # Override home directory for this test
        with (
            patch.object(Path, "home", return_value=Path(tmpdir)),
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            _patch_wallet_sync_noop(),
        ):
            # Run info without --mnemonic-file (should use default)
            result = runner.invoke(
                app,
                [
                    "info",
                    "--backend",
                    "descriptor_wallet",
                ],
            )

            assert result.exit_code == 0, f"info command failed: {result.stdout}"
            assert "Total Wallet Balance" in result.stdout
            assert "Total Spendable Balance" in result.stdout


def test_balance_footer_plain_wallet():
    """No frozen coins or bonds: total equals spendable, no deduction lines."""
    from jmwallet.cli.wallet import _balance_footer_lines

    lines = _balance_footer_lines(
        spendable_balance=100_000,
        total_frozen=0,
        fb_balance=0,
        bond_locked_total=0,
        expired_frozen=0,
    )
    text = "\n".join(lines)
    assert lines[1] == "Wallet balance calculation"
    assert lines[2].endswith("100,000 sats  Total Wallet Balance")
    assert lines[3].endswith("100,000 sats  Total Spendable Balance")
    assert "Frozen UTXOs" not in text
    assert "fidelity bonds" not in text
    assert "thereof" not in text


def test_balance_footer_frozen_utxos_deducted():
    """Frozen non-bond UTXOs appear as their own deduction line."""
    from jmwallet.cli.wallet import _balance_footer_lines

    lines = _balance_footer_lines(
        spendable_balance=97_000,
        total_frozen=3_000,
        fb_balance=0,
        bond_locked_total=0,
        expired_frozen=0,
    )
    text = "\n".join(lines)
    assert lines[2].endswith("100,000 sats  Total Wallet Balance")
    assert lines[3].startswith("- ")
    assert lines[3].endswith("3,000 sats  Frozen UTXOs")
    assert lines[4].startswith("= ")
    assert lines[4].endswith("97,000 sats  Total Spendable Balance")
    assert "thereof" not in text


def test_balance_footer_expired_bonds_count_as_spendable():
    """Expired, non-frozen bonds stay in the spendable total and are split
    out as explicit-selection-only."""
    from jmwallet.cli.wallet import _balance_footer_lines

    lines = _balance_footer_lines(
        spendable_balance=162_623,
        total_frozen=0,
        fb_balance=44_467,
        bond_locked_total=24_865,
        expired_frozen=0,
    )
    text = "\n".join(lines)
    # total = 162,623 + 44,467
    assert lines[2].endswith("207,090 sats  Total Wallet Balance")
    assert lines[3].endswith("24,865 sats  fidelity bonds time-locked")
    # spendable total = 162,623 + 19,602 expired bonds
    assert lines[4].endswith("182,225 sats  Total Spendable Balance")
    assert lines[5].endswith("162,623 sats  thereof auto-selectable")
    assert lines[6].endswith(
        "19,602 sats  thereof expired fidelity bonds (explicit selection or bond-only sweep)"
    )
    # markers: deduction vs. total vs. unmarked thereof rows
    assert lines[3].startswith("- ")
    assert lines[4].startswith("= ")
    assert lines[5].startswith("  ")
    # expired bonds are not deducted like unspendable funds anymore
    assert "fidelity bonds expired (frozen)" not in text


def test_balance_footer_frozen_expired_bonds_deducted():
    """Frozen expired bonds are excluded from every transaction and shown as
    their own deduction; only the non-frozen expired part is explicit-only."""
    from jmwallet.cli.wallet import _balance_footer_lines

    lines = _balance_footer_lines(
        spendable_balance=162_623,
        total_frozen=0,
        fb_balance=44_467,
        bond_locked_total=24_865,
        expired_frozen=2_000,
    )
    assert lines[3].endswith("24,865 sats  fidelity bonds time-locked")
    assert lines[4].endswith("2,000 sats  fidelity bonds expired (frozen)")
    # spendable total = 162,623 + (19,602 - 2,000)
    assert lines[5].endswith("180,225 sats  Total Spendable Balance")
    assert lines[6].endswith("162,623 sats  thereof auto-selectable")
    assert lines[7].endswith(
        "17,602 sats  thereof expired fidelity bonds (explicit selection or bond-only sweep)"
    )


def test_balance_footer_all_expired_bonds_frozen():
    """When every expired bond is frozen there is no explicit-only part and
    the thereof split disappears."""
    from jmwallet.cli.wallet import _balance_footer_lines

    lines = _balance_footer_lines(
        spendable_balance=100_000,
        total_frozen=0,
        fb_balance=19_602,
        bond_locked_total=0,
        expired_frozen=19_602,
    )
    text = "\n".join(lines)
    # total = 119,602; spendable total = 100,000
    assert lines[2].endswith("119,602 sats  Total Wallet Balance")
    assert lines[3].endswith("19,602 sats  fidelity bonds expired (frozen)")
    assert lines[4].endswith("100,000 sats  Total Spendable Balance")
    assert "thereof" not in text


def test_balance_footer_compact_shortens_thereof_line():
    """``compact=True`` reduces the thereof line to a terse ``thereof expired
    bonds`` -- the footer stays a pure calculation, the legend carries the
    spendability semantics -- so the 80-column compact view stays in budget
    even for huge balances."""
    from jmwallet.cli.wallet import _balance_footer_lines

    lines = _balance_footer_lines(
        spendable_balance=1_234_568_288_435,
        total_frozen=24_309,
        fb_balance=1_081_202,
        bond_locked_total=1_065_602,
        expired_frozen=0,
        compact=True,
    )
    text = "\n".join(lines)
    # spendable total = 1,234,568,288,435 + 15,600 expired bonds
    assert lines[5].endswith("1,234,568,304,035 sats  Total Spendable Balance")
    assert lines[6].endswith("1,234,568,288,435 sats  thereof auto-selectable")
    assert lines[7].endswith("15,600 sats  thereof expired bonds")
    assert "explicit selection" not in text
    # even trillion-sats amounts keep every footer line within 80 columns
    assert all(len(line) <= 80 for line in lines)


# ============================================================================
# Import Command Tests
# ============================================================================


def test_import_warns_recovery_is_unverified(tmp_path: Path) -> None:
    """Saving a seed does not establish historical address coverage (#646)."""
    result = runner.invoke(
        app,
        ["import", "--output", str(tmp_path / "imported.mnemonic"), "--no-prompt-password"],
        env={"MNEMONIC": "abandon " * 11 + "about"},
    )

    assert result.exit_code == 0, result.output
    assert "Wallet recovery is not yet verified" in result.stdout
    assert "Previously spent addresses may still appear unused" in result.stdout
    assert "compare known addresses and balances" in result.stdout
    assert "idle scan does not prove complete recovery" in result.stdout
    assert "You can now use" not in result.stdout
    assert "about one year" not in result.stdout


def test_import_summary_does_not_echo_mnemonic_words(tmp_path: Path) -> None:
    mnemonic = "legal winner thank year wave sausage worth useful legal winner thank yellow"

    result = runner.invoke(
        app,
        ["import", "--output", str(tmp_path / "imported.mnemonic"), "--no-prompt-password"],
        env={"MNEMONIC": mnemonic},
    )

    assert result.exit_code == 0, result.output
    assert "Word count: 12" in result.stdout
    for word in ("legal", "yellow"):
        assert word not in result.stdout


def test_import_with_mnemonic_argument():
    """Test importing a mnemonic passed via MNEMONIC environment variable."""
    mnemonic = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon about"
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        output_file = Path(tmpdir) / "imported.mnemonic"

        # Use MNEMONIC env var instead of --mnemonic CLI arg (removed for security)
        result = runner.invoke(
            app,
            [
                "import",
                "--output",
                str(output_file),
                "--no-prompt-password",
            ],
            env={"MNEMONIC": mnemonic},
        )

        assert result.exit_code == 0, f"import failed: {result.stdout}"
        assert "IMPORTED MNEMONIC" in result.stdout
        assert output_file.exists(), "Mnemonic file was not created"

        from jmwallet.cli.mnemonic import load_mnemonic_meta

        assert load_mnemonic_meta(output_file).get("fidelity_bond_recovery") == "pending"

        # Verify the saved mnemonic matches
        saved_mnemonic = output_file.read_text().strip()
        assert saved_mnemonic == mnemonic


def test_import_with_encryption():
    """Test importing a mnemonic with password encryption."""
    mnemonic = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon about"
    )
    password = "test_password_123"

    with tempfile.TemporaryDirectory() as tmpdir:
        output_file = Path(tmpdir) / "encrypted_import.mnemonic"

        # Use MNEMONIC env var and mock password prompt
        # (--mnemonic and --password removed for security)
        with patch.object(typer, "prompt", side_effect=[password, password]):
            result = runner.invoke(
                app,
                [
                    "import",
                    "--output",
                    str(output_file),
                ],
                env={"MNEMONIC": mnemonic},
            )

        assert result.exit_code == 0, f"import failed: {result.stdout}"
        assert "IMPORTED MNEMONIC" in result.stdout
        assert "File is encrypted" in result.stdout
        assert output_file.exists()

        # Validate the encrypted file — validate auto-prompts for password
        with patch.object(typer, "prompt", return_value=password):
            result = runner.invoke(app, ["validate", "--mnemonic-file", str(output_file)])
        assert result.exit_code == 0, f"validate failed: {result.stdout}"
        assert "Mnemonic is VALID" in result.stdout


def test_import_24_word_mnemonic():
    """Test importing a 24-word mnemonic."""
    mnemonic = (
        "actress inmate filter october eagle floor conduct issue rail nominee mixture kid "
        "tunnel thought list tower lobster route ghost cigar bundle oak fiscal pulse"
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        output_file = Path(tmpdir) / "imported24.mnemonic"

        # Use MNEMONIC env var instead of --mnemonic CLI arg (removed for security)
        result = runner.invoke(
            app,
            [
                "import",
                "--words",
                "24",
                "--output",
                str(output_file),
                "--no-prompt-password",
            ],
            env={"MNEMONIC": mnemonic},
        )

        assert result.exit_code == 0, f"import failed: {result.stdout}"
        assert "Word count: 24" in result.stdout


def test_import_invalid_mnemonic_warns():
    """Test that importing an invalid mnemonic shows a warning."""
    # Valid BIP39 words but invalid checksum
    invalid_mnemonic = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon abandon"
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        output_file = Path(tmpdir) / "invalid.mnemonic"

        # Should prompt for confirmation - say no
        # Use MNEMONIC env var instead of --mnemonic CLI arg (removed for security)
        result = runner.invoke(
            app,
            [
                "import",
                "--output",
                str(output_file),
                "--no-prompt-password",
            ],
            input="n\n",  # Say no to "Continue anyway?"
            env={"MNEMONIC": invalid_mnemonic},
        )

        # Should exit without creating file
        assert result.exit_code == 1
        assert not output_file.exists()


def test_import_overwrite_protection():
    """Test that import command asks before overwriting existing file."""
    mnemonic = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon about"
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        output_file = Path(tmpdir) / "existing.mnemonic"
        output_file.write_text("existing content")

        # Try to import without --force, say no to overwrite
        # Use MNEMONIC env var instead of --mnemonic CLI arg (removed for security)
        result = runner.invoke(
            app,
            [
                "import",
                "--output",
                str(output_file),
                "--no-prompt-password",
            ],
            input="n\n",  # Say no to overwrite
            env={"MNEMONIC": mnemonic},
        )

        assert "Import cancelled" in result.stdout
        assert output_file.read_text() == "existing content"


def test_import_force_overwrite():
    """Test that --force flag skips overwrite confirmation."""
    mnemonic = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon about"
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        output_file = Path(tmpdir) / "existing.mnemonic"
        output_file.write_text("old content")
        from jmwallet.cli.mnemonic import load_mnemonic_meta, save_mnemonic_meta

        save_mnemonic_meta(
            output_file,
            creation_height=900_000,
            fingerprint="aabbccdd",
        )

        # Use MNEMONIC env var instead of --mnemonic CLI arg (removed for security)
        result = runner.invoke(
            app,
            [
                "import",
                "--output",
                str(output_file),
                "--no-prompt-password",
                "--force",
            ],
            env={"MNEMONIC": mnemonic},
        )

        assert result.exit_code == 0
        assert output_file.read_text().strip() == mnemonic
        # Stale fields from the overwritten wallet are gone; the only fingerprint
        # is the new wallet's passphrase-free hint, confirmed on first unlock.
        from jmwallet.backends.descriptor_wallet import get_mnemonic_fingerprint

        assert get_mnemonic_fingerprint(mnemonic) != "aabbccdd"
        assert load_mnemonic_meta(output_file) == {
            "fidelity_bond_recovery": "pending",
            "fingerprint": get_mnemonic_fingerprint(mnemonic),
        }


def test_import_invalid_word_count():
    """Test that invalid word count is rejected."""
    # Use MNEMONIC env var instead of --mnemonic CLI arg (removed for security)
    result = runner.invoke(
        app,
        [
            "import",
            "--words",
            "13",  # Invalid word count
        ],
        env={"MNEMONIC": "test"},
    )

    assert result.exit_code == 1


# ============================================================================
# Interactive Mnemonic Input Tests
# ============================================================================


def test_interactive_mnemonic_input_paste_all_words():
    """Test that pasting all words at once works correctly."""
    from unittest.mock import patch

    from jmwallet.cli import interactive_mnemonic_input

    # 12-word valid mnemonic
    mnemonic = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon about"
    )

    # Mock input to paste all words at once
    with patch("builtins.input", return_value=mnemonic):
        result = interactive_mnemonic_input(word_count=12)

    assert result == mnemonic


def test_interactive_mnemonic_input_paste_partial_words():
    """Test that pasting partial words works (e.g., first 6 words, then next 6)."""
    from unittest.mock import patch

    from jmwallet.cli import interactive_mnemonic_input

    # 12-word valid mnemonic split into two parts
    first_part = "abandon abandon abandon abandon abandon abandon"
    second_part = "abandon abandon abandon abandon abandon about"
    full_mnemonic = f"{first_part} {second_part}"

    call_count = 0
    responses = [first_part, second_part]

    def mock_input(prompt: str) -> str:
        nonlocal call_count
        result = responses[call_count]
        call_count += 1
        return result

    with patch("builtins.input", side_effect=mock_input):
        result = interactive_mnemonic_input(word_count=12)

    assert result == full_mnemonic


def test_interactive_mnemonic_input_paste_invalid_words():
    """Test that pasting invalid words shows an error."""
    from unittest.mock import patch

    from jmwallet.cli import interactive_mnemonic_input

    # Mix of valid and invalid words
    invalid_paste = "abandon invalid notaword abandon"
    valid_mnemonic = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon about"
    )

    call_count = 0
    responses = [invalid_paste, valid_mnemonic]

    def mock_input(prompt: str) -> str:
        nonlocal call_count
        result = responses[call_count]
        call_count += 1
        return result

    with patch("builtins.input", side_effect=mock_input):
        result = interactive_mnemonic_input(word_count=12)

    # Should accept the valid mnemonic on second attempt
    assert result == valid_mnemonic


def test_interactive_mnemonic_input_paste_too_many_words():
    """Test that pasting too many words shows an error."""
    from unittest.mock import patch

    from jmwallet.cli import interactive_mnemonic_input

    # 24 valid words when only 12 expected
    too_many = "abandon " * 24
    valid_mnemonic = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon about"
    )

    call_count = 0
    responses = [too_many.strip(), valid_mnemonic]

    def mock_input(prompt: str) -> str:
        nonlocal call_count
        result = responses[call_count]
        call_count += 1
        return result

    with patch("builtins.input", side_effect=mock_input):
        result = interactive_mnemonic_input(word_count=12)

    # Should accept the valid mnemonic on second attempt
    assert result == valid_mnemonic


def test_interactive_mnemonic_input_paste_comma_separated():
    """Test that pasting comma-separated words works correctly."""
    from unittest.mock import patch

    from jmwallet.cli import interactive_mnemonic_input

    # 12-word valid mnemonic with commas
    mnemonic_commas = (
        "abandon,abandon,abandon,abandon,abandon,abandon,"
        "abandon,abandon,abandon,abandon,abandon,about"
    )
    expected = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon about"
    )

    with patch("builtins.input", return_value=mnemonic_commas):
        result = interactive_mnemonic_input(word_count=12)

    assert result == expected


def test_interactive_mnemonic_input_paste_semicolon_separated():
    """Test that pasting semicolon-separated words works correctly."""
    from unittest.mock import patch

    from jmwallet.cli import interactive_mnemonic_input

    # 12-word valid mnemonic with semicolons
    mnemonic_semicolons = (
        "abandon;abandon;abandon;abandon;abandon;abandon;"
        "abandon;abandon;abandon;abandon;abandon;about"
    )
    expected = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon about"
    )

    with patch("builtins.input", return_value=mnemonic_semicolons):
        result = interactive_mnemonic_input(word_count=12)

    assert result == expected


def test_supports_raw_terminal_returns_false_when_not_tty():
    """Test that _supports_raw_terminal returns False when stdin is not a tty."""
    from unittest.mock import patch

    from jmwallet.cli import _supports_raw_terminal

    with patch("sys.stdin.isatty", return_value=False):
        assert _supports_raw_terminal() is False


# ============================================================================
# BIP39 Wordlist Helper Tests
# ============================================================================


def test_get_bip39_wordlist():
    """Test that BIP39 wordlist is loaded correctly."""
    from jmwallet.cli import get_bip39_wordlist

    wordlist = get_bip39_wordlist()

    assert len(wordlist) == 2048
    assert "abandon" in wordlist
    assert "zoo" in wordlist
    assert wordlist[0] == "abandon"  # First word alphabetically
    assert wordlist[-1] == "zoo"  # Last word alphabetically


def test_get_word_completions():
    """Test word completion matching."""
    from jmwallet.cli import get_word_completions

    wordlist = ["abandon", "ability", "able", "about", "above", "absent", "zoo"]

    # Single letter prefix
    assert get_word_completions("a", wordlist) == [
        "abandon",
        "ability",
        "able",
        "about",
        "above",
        "absent",
    ]

    # Two letter prefix
    assert get_word_completions("ab", wordlist) == [
        "abandon",
        "ability",
        "able",
        "about",
        "above",
        "absent",
    ]

    # More specific prefix
    assert get_word_completions("abo", wordlist) == ["about", "above"]

    # Unique match
    assert get_word_completions("aband", wordlist) == ["abandon"]

    # No match
    assert get_word_completions("xyz", wordlist) == []

    # Case insensitive
    assert get_word_completions("ABO", wordlist) == ["about", "above"]


def test_get_word_completions_real_wordlist():
    """Test word completion with the actual BIP39 wordlist."""
    from jmwallet.cli import get_bip39_wordlist, get_word_completions

    wordlist = get_bip39_wordlist()

    # Test common prefixes
    zoo_matches = get_word_completions("zoo", wordlist)
    assert zoo_matches == ["zoo"]

    # "aban" should uniquely match "abandon"
    aban_matches = get_word_completions("aban", wordlist)
    assert aban_matches == ["abandon"]

    # "ab" should match multiple words
    ab_matches = get_word_completions("ab", wordlist)
    assert len(ab_matches) > 1
    assert all(w.startswith("ab") for w in ab_matches)


def test_format_word_suggestions():
    """Test suggestion formatting."""
    from jmwallet.cli import format_word_suggestions

    # Few words - show all
    assert format_word_suggestions(["a", "b", "c"]) == "a, b, c"

    # Exactly max_display
    words = ["a", "b", "c", "d", "e", "f", "g", "h"]
    assert format_word_suggestions(words, max_display=8) == "a, b, c, d, e, f, g, h"

    # More than max_display
    words = ["a", "b", "c", "d", "e", "f", "g", "h", "i", "j"]
    result = format_word_suggestions(words, max_display=8)
    assert result == "a, b, c, d, e, f, g, h, ... (+2 more)"


def test_password_confirmation_retry_on_mismatch():
    """Test that password confirmation retries when passwords don't match."""
    from jmwallet.cli import prompt_password_with_confirmation

    # Track call count
    call_count = 0
    responses = [
        "password1",  # First password
        "wrong_confirm",  # First confirm - mismatch
        "password2",  # Second password
        "password2",  # Second confirm - match
    ]

    def mock_prompt(*args, **kwargs):
        nonlocal call_count
        result = responses[call_count]
        call_count += 1
        return result

    with patch.object(typer, "prompt", side_effect=mock_prompt):
        result = prompt_password_with_confirmation(max_attempts=3)

    assert result == "password2"
    assert call_count == 4  # 2 prompts for first attempt + 2 for second


def test_password_confirmation_success_first_try():
    """Test that password confirmation succeeds on first try."""
    from jmwallet.cli import prompt_password_with_confirmation

    call_count = 0
    responses = ["mypassword", "mypassword"]

    def mock_prompt(*args, **kwargs):
        nonlocal call_count
        result = responses[call_count]
        call_count += 1
        return result

    with patch.object(typer, "prompt", side_effect=mock_prompt):
        result = prompt_password_with_confirmation(max_attempts=3)

    assert result == "mypassword"
    assert call_count == 2


def test_password_confirmation_fails_after_max_attempts():
    """Test that password confirmation exits after max attempts."""
    # Use typer.Exit (typer 0.26+ vendors click; click.exceptions.Exit is no
    # longer the class actually raised by typer.Exit).
    from typer import Exit

    from jmwallet.cli import prompt_password_with_confirmation

    responses = [
        "pass1",
        "wrong1",
        "pass2",
        "wrong2",
        "pass3",
        "wrong3",
    ]

    def mock_prompt(*args, **kwargs):
        return responses.pop(0)

    with patch.object(typer, "prompt", side_effect=mock_prompt):
        import pytest

        with pytest.raises(Exit) as exc_info:
            prompt_password_with_confirmation(max_attempts=3)
        assert exc_info.value.exit_code == 1


def test_password_confirmation_empty_password_accepted():
    """Test that empty password is accepted after confirmation."""
    from jmwallet.cli import prompt_password_with_confirmation

    def mock_prompt(*args, **kwargs):
        return ""

    with (
        patch.object(typer, "prompt", side_effect=mock_prompt),
        patch.object(typer, "confirm", return_value=True),
    ):
        result = prompt_password_with_confirmation(max_attempts=3)

    assert result == ""


def test_password_confirmation_empty_password_declined():
    """Test that declining empty password lets user retry."""
    from jmwallet.cli import prompt_password_with_confirmation

    call_count = 0
    prompt_responses = ["", "securepass", "securepass"]
    confirm_responses = [False]  # Decline empty password

    def mock_prompt(*args, **kwargs):
        nonlocal call_count
        result = prompt_responses[call_count]
        call_count += 1
        return result

    with (
        patch.object(typer, "prompt", side_effect=mock_prompt),
        patch.object(typer, "confirm", side_effect=confirm_responses),
    ):
        result = prompt_password_with_confirmation(max_attempts=3)

    assert result == "securepass"


def test_import_mnemonic_password_retry():
    """Test that import command uses password retry on mismatch."""
    mnemonic = "abandon " * 11 + "about"

    with tempfile.TemporaryDirectory() as tmpdir:
        output_file = Path(tmpdir) / "test.mnemonic"

        # Mock prompts: first password mismatch, then match
        responses = iter(
            [
                # Password prompts
                "password1",
                "wrong_confirm",
                "password2",
                "password2",
            ]
        )

        def mock_prompt(*args, **kwargs):
            return next(responses)

        # Use MNEMONIC env var instead of --mnemonic CLI arg (removed for security)
        with patch.object(typer, "prompt", side_effect=mock_prompt):
            result = runner.invoke(
                app,
                [
                    "import",
                    "--output",
                    str(output_file),
                ],
                env={"MNEMONIC": mnemonic},
            )

        assert result.exit_code == 0, f"import failed: {result.stdout}"
        assert output_file.exists()
        assert "Passwords do not match" in result.stdout


def test_generate_mnemonic_password_retry():
    """Test that generate command uses password retry on mismatch."""
    with tempfile.TemporaryDirectory() as tmpdir:
        output_file = Path(tmpdir) / "test.mnemonic"

        # Mock prompts: first password mismatch, then match
        responses = iter(
            [
                "password1",
                "wrong_confirm",
                "password2",
                "password2",
            ]
        )

        def mock_prompt(*args, **kwargs):
            return next(responses)

        with patch.object(typer, "prompt", side_effect=mock_prompt):
            result = runner.invoke(
                app,
                [
                    "generate",
                    "--words",
                    "12",
                    "--output",
                    str(output_file),
                ],
            )

        assert result.exit_code == 0, f"generate failed: {result.stdout}"
        assert output_file.exists()
        assert "Passwords do not match" in result.stdout


# ============================================================================
# verify-password subcommand (issue #452 support)
# ============================================================================


def _make_encrypted_wallet(tmpdir: str, password: str) -> Path:
    """Create an encrypted mnemonic file on disk, return its path."""
    from jmwallet.cli.mnemonic import encrypt_mnemonic

    mnemonic = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon about"
    )
    out = Path(tmpdir) / "wallet.mnemonic"
    out.write_bytes(encrypt_mnemonic(mnemonic, password))
    return out


def test_verify_password_correct_password_exits_zero() -> None:
    password = "correct_horse_battery_staple"
    with tempfile.TemporaryDirectory() as tmpdir:
        wallet = _make_encrypted_wallet(tmpdir, password)
        result = runner.invoke(
            app,
            ["verify-password", "-f", str(wallet), "-p", password, "--no-prompt"],
        )
        assert result.exit_code == 0, result.stdout
        assert "CORRECT" in result.stdout


def test_verify_password_wrong_password_exits_nonzero() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        wallet = _make_encrypted_wallet(tmpdir, "right_password")
        result = runner.invoke(
            app,
            ["verify-password", "-f", str(wallet), "-p", "wrong_password", "--no-prompt"],
        )
        assert result.exit_code == 1
        assert "INCORRECT" in result.stdout


def test_verify_password_missing_file_exits_nonzero() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        missing = Path(tmpdir) / "does-not-exist.mnemonic"
        result = runner.invoke(
            app,
            ["verify-password", "-f", str(missing), "-p", "x", "--no-prompt"],
        )
        assert result.exit_code == 1
        assert "not found" in result.stdout.lower()


def test_verify_password_plaintext_file_exits_code_two() -> None:
    """Plaintext wallets are not encrypted -- nothing to verify."""
    mnemonic = (
        "abandon abandon abandon abandon abandon abandon "
        "abandon abandon abandon abandon abandon about"
    )
    with tempfile.TemporaryDirectory() as tmpdir:
        out = Path(tmpdir) / "plain.mnemonic"
        out.write_text(mnemonic)
        result = runner.invoke(
            app,
            ["verify-password", "-f", str(out), "-p", "any", "--no-prompt"],
        )
        assert result.exit_code == 2
        assert "not encrypted" in result.stdout.lower()


def test_verify_password_reads_env_var() -> None:
    password = "env_password_42"
    with tempfile.TemporaryDirectory() as tmpdir:
        wallet = _make_encrypted_wallet(tmpdir, password)
        result = runner.invoke(
            app,
            ["verify-password", "-f", str(wallet), "--no-prompt"],
            env={"MNEMONIC_PASSWORD": password},
        )
        assert result.exit_code == 0, result.stdout
        assert "CORRECT" in result.stdout


def test_verify_password_no_password_no_prompt_errors() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        wallet = _make_encrypted_wallet(tmpdir, "pw")
        result = runner.invoke(
            app,
            ["verify-password", "-f", str(wallet), "--no-prompt"],
        )
        assert result.exit_code == 1
        assert "no password" in result.stdout.lower()


# ============================================================================
# _prompt_for_password shows wallet name (issue #454)
# ============================================================================


def test_prompt_for_password_includes_wallet_name() -> None:
    """_prompt_for_password must mention the wallet name when a path is given
    so the user knows which wallet they are unlocking."""
    from jmcore.cli_common import _prompt_for_password

    captured: dict[str, str] = {}

    def fake_prompt(text: str, hide_input: bool = False) -> str:  # noqa: ARG001
        captured["text"] = text
        return "unused"

    with patch.object(typer, "prompt", side_effect=fake_prompt):
        _prompt_for_password(Path("/tmp/wallets/my-wallet.mnemonic"))

    assert "my-wallet.mnemonic" in captured["text"]


def test_prompt_for_password_without_path_generic() -> None:
    """Backward-compatible generic prompt when no path is supplied."""
    from jmcore.cli_common import _prompt_for_password

    captured: dict[str, str] = {}

    def fake_prompt(text: str, hide_input: bool = False) -> str:  # noqa: ARG001
        captured["text"] = text
        return "unused"

    with patch.object(typer, "prompt", side_effect=fake_prompt):
        _prompt_for_password()

    assert "mnemonic file password" in captured["text"].lower()


# ============================================================================
# showseed subcommand (issue #474)
# ============================================================================


_SHOWSEED_MNEMONIC = (
    "abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon abandon about"
)


def test_showseed_encrypted_with_password_prints_words() -> None:
    """Encrypted wallet + correct password decrypts and prints all 12 words."""
    password = "correct_horse_battery_staple"
    with tempfile.TemporaryDirectory() as tmpdir:
        wallet = _make_encrypted_wallet(tmpdir, password)
        result = runner.invoke(
            app,
            ["showseed", "-f", str(wallet), "-p", password, "--yes"],
        )
        assert result.exit_code == 0, result.stdout
        for word in _SHOWSEED_MNEMONIC.split():
            assert word in result.stdout
        # Numbered output by default.
        assert " 1. abandon" in result.stdout
        assert "12. about" in result.stdout


def test_showseed_encrypted_wrong_password_errors() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        wallet = _make_encrypted_wallet(tmpdir, "right_password")
        result = runner.invoke(
            app,
            ["showseed", "-f", str(wallet), "-p", "wrong_password", "--yes"],
        )
        assert result.exit_code == 1
        assert "incorrect password" in result.stdout.lower()


def test_showseed_plaintext_wallet_works_without_password() -> None:
    """Plaintext mnemonic files should be readable without a password."""
    with tempfile.TemporaryDirectory() as tmpdir:
        out = Path(tmpdir) / "plain.mnemonic"
        out.write_text(_SHOWSEED_MNEMONIC)
        result = runner.invoke(
            app,
            ["showseed", "-f", str(out), "--yes", "--no-numbered"],
        )
        assert result.exit_code == 0, result.stdout
        assert _SHOWSEED_MNEMONIC in result.stdout


def test_showseed_missing_file_exits_nonzero() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        missing = Path(tmpdir) / "missing.mnemonic"
        result = runner.invoke(
            app,
            ["showseed", "-f", str(missing), "--yes"],
        )
        assert result.exit_code == 1
        assert "not found" in result.stdout.lower()


def test_showseed_aborts_without_yes_flag() -> None:
    """Without --yes, the user must confirm interactively. Sending 'n' aborts."""
    with tempfile.TemporaryDirectory() as tmpdir:
        out = Path(tmpdir) / "plain.mnemonic"
        out.write_text(_SHOWSEED_MNEMONIC)
        result = runner.invoke(
            app,
            ["showseed", "-f", str(out)],
            input="n\n",
        )
        assert result.exit_code == 1
        assert "aborted" in result.stdout.lower()
        # Seed must NOT leak when the user declines.
        assert "abandon" not in result.stdout.lower().replace("aborted", "")


def test_showseed_password_via_env_var() -> None:
    password = "env_password_42"
    with tempfile.TemporaryDirectory() as tmpdir:
        wallet = _make_encrypted_wallet(tmpdir, password)
        result = runner.invoke(
            app,
            ["showseed", "-f", str(wallet), "--yes"],
            env={"MNEMONIC_PASSWORD": password},
        )
        assert result.exit_code == 0, result.stdout
        assert "abandon" in result.stdout
        # Warning is sent to stderr; CliRunner mixes streams by default but the
        # word "WARNING" must appear somewhere in the captured output.
        assert "WARNING" in result.output


# ============================================================================
# Issue #475: scan-depth recovery for migrated wallets
# ============================================================================


def _make_default_wallet(tmpdir: str) -> Path:
    """Create a default mnemonic at ``<tmpdir>/.joinmarket-ng/wallets/default.mnemonic``."""
    default_wallet = Path(tmpdir) / ".joinmarket-ng" / "wallets" / "default.mnemonic"
    default_wallet.parent.mkdir(parents=True, exist_ok=True)
    from jmwallet.cli import generate_mnemonic_secure, save_mnemonic_file
    from jmwallet.cli.mnemonic import (
        FIDELITY_BOND_RECOVERY_NOT_REQUIRED,
        save_mnemonic_meta,
    )

    save_mnemonic_file(generate_mnemonic_secure(), default_wallet, None)
    save_mnemonic_meta(
        default_wallet,
        fidelity_bond_recovery=FIDELITY_BOND_RECOVERY_NOT_REQUIRED,
    )
    return default_wallet


def _make_descriptor_info_mock_backend() -> MagicMock:
    """Build a descriptor-backend mock that satisfies the ``info`` command path."""
    mock_backend = MagicMock(spec=DescriptorWalletBackend)
    mock_backend.get_utxos = AsyncMock(return_value=[])
    mock_backend.close = AsyncMock()
    mock_backend.address_has_history = AsyncMock(return_value=False)
    mock_backend.supports_watch_address = False
    mock_backend.supports_descriptor_scan = True
    return mock_backend


@pytest.mark.asyncio
@pytest.mark.parametrize("extended", [False, True])
@pytest.mark.parametrize("existing_reservations", [False, True])
async def test_info_does_not_issue_addresses_or_change_reservations(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extended: bool,
    existing_reservations: bool,
) -> None:
    """Repeated info calls preserve metadata and the next explicitly issued address."""
    from jmwallet.cli.wallet import _show_wallet_info
    from jmwallet.wallet.service import WalletService

    mnemonic = "abandon " * 11 + "about"
    backend = _make_descriptor_info_mock_backend()
    settings = ResolvedBackendSettings(
        network="regtest",
        bitcoin_network="regtest",
        backend_type="descriptor_wallet",
        rpc_url="http://127.0.0.1:18443",
        rpc_user="user",
        rpc_password="pass",
        neutrino_url="",
        neutrino_add_peers=[],
        data_dir=tmp_path,
    )
    wallet = WalletService(mnemonic, backend, network="regtest", data_dir=tmp_path)
    if existing_reservations:
        wallet.reserve_address(wallet.get_receive_address(0, 0))
        wallet.reserve_address(wallet.get_receive_address(0, 1), "deposit")
        wallet.get_new_internal_address(0)
    expected_next = wallet.get_receive_address(0, 2 if existing_reservations else 0)
    metadata_path = tmp_path / f"wallet_metadata_{wallet.wallet_fingerprint}.jsonl"
    metadata_before = metadata_path.read_bytes() if metadata_path.exists() else None

    async def sync_without_network(instance: WalletService) -> None:
        instance.utxo_cache = {md: [] for md in range(instance.mixdepth_count)}

    with (
        patch(
            "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
            _stub_backend_class(backend),
        ),
        patch.object(WalletService, "sync_with_registered_bonds", sync_without_network),
    ):
        for _ in range(2):
            await _show_wallet_info(
                mnemonic, settings, extended=extended, reconstruct_history=False
            )
            output = capsys.readouterr().out
            assert "Total Wallet Balance" in output
            if not extended:
                assert "jm-wallet address new <mixdepth>" in output
                assert expected_next not in output
            metadata_after = metadata_path.read_bytes() if metadata_path.exists() else None
            assert metadata_after == metadata_before

    backend.address_has_history.assert_not_awaited()
    restarted = WalletService(mnemonic, backend, network="regtest", data_dir=tmp_path)
    assert await restarted.get_new_address_verified(0) == expected_next
    await restarted.close()
    await wallet.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("destination_branch", [0, 1])
@pytest.mark.parametrize("reused", [False, True])
async def test_info_preserves_pending_taker_output_roles(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], destination_branch: int, reused: bool
) -> None:
    """Taker output roles and reuse warnings survive the first confirmation."""
    from dataclasses import replace

    from jmwallet.backends.base import Transaction
    from jmwallet.cli.wallet import _show_wallet_info
    from jmwallet.history import (
        append_history_entry,
        create_taker_history_entry,
        read_history,
        update_transaction_confirmation,
    )
    from jmwallet.wallet.models import UTXOInfo
    from jmwallet.wallet.service import WalletService

    mnemonic = "abandon " * 11 + "about"
    backend = _make_descriptor_info_mock_backend()
    backend.can_get_confirmations_by_txid.return_value = True
    settings = ResolvedBackendSettings(
        network="regtest",
        bitcoin_network="regtest",
        backend_type="descriptor_wallet",
        rpc_url="http://127.0.0.1:18443",
        rpc_user="user",
        rpc_password="pass",
        neutrino_url="",
        neutrino_add_peers=[],
        data_dir=tmp_path,
    )
    wallet = WalletService(mnemonic, backend, network="regtest", data_dir=tmp_path)
    destination = wallet.get_address(1, destination_branch, 0)
    change = wallet.get_address(0, 1, 0)
    txid = "ab" * 32
    backend.get_transaction = AsyncMock(
        return_value=Transaction(txid=txid, raw="00", confirmations=0)
    )
    append_history_entry(
        create_taker_history_entry(
            maker_nicks=["J5maker"],
            cj_amount=100_000,
            total_maker_fees=100,
            mining_fee=200,
            destination=destination,
            change_address=change,
            source_mixdepth=0,
            selected_utxos=[("cd" * 32, 0)],
            txid=txid,
            failure_reason="Pending confirmation",
            network="regtest",
            wallet_fingerprint=wallet.wallet_fingerprint,
        ),
        tmp_path,
    )
    wallet.utxo_cache = {md: [] for md in range(wallet.mixdepth_count)}
    for md, address, value in ((1, destination, 100_000), (0, change, 40_000)):
        wallet.utxo_cache[md] = [
            UTXOInfo(
                txid=txid,
                vout=md,
                value=value,
                address=address,
                confirmations=0,
                scriptpubkey="0014" + "11" * 20,
                path=f"{wallet.root_path}/{md}'/{destination_branch if md == 1 else 1}/0",
                mixdepth=md,
            )
        ]
    if reused:
        wallet.utxo_cache[1].append(replace(wallet.utxo_cache[1][0], vout=2))

    with (
        patch(
            "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
            _stub_backend_class(backend),
        ),
        patch("jmwallet.wallet.service.WalletService", return_value=wallet),
        patch.object(wallet, "sync_with_registered_bonds", AsyncMock()),
    ):
        for confirmations in (0, 1):
            if confirmations:
                assert update_transaction_confirmation(
                    txid, confirmations, tmp_path, wallet_fingerprint=wallet.wallet_fingerprint
                )
                for utxos in wallet.utxo_cache.values():
                    for utxo in utxos:
                        utxo.confirmations = confirmations
            await _show_wallet_info(mnemonic, settings, extended=True, reconstruct_history=False)
            lines = capsys.readouterr().out.splitlines()
            destination_line = next(line for line in lines if destination in line)
            change_line = next(line for line in lines if change in line)
            assert "cj-out" in destination_line
            assert ("(reused)" in destination_line) is reused
            assert "cj-change" in change_line
            assert read_history(tmp_path)[0].success is bool(confirmations)


@pytest.mark.asyncio
async def test_info_keeps_old_mempool_row_pending_and_repairs_later_confirmation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Info does not age-fail a mempool row and can repair a legacy failed row."""
    from jmwallet.backends.base import Transaction
    from jmwallet.backends.descriptor_wallet import get_mnemonic_fingerprint
    from jmwallet.cli.wallet import _show_wallet_info
    from jmwallet.history import (
        TransactionHistoryEntry,
        append_history_entry,
        cleanup_stale_pending_transactions,
        read_history,
    )

    mnemonic = "abandon " * 11 + "about"
    wallet_fingerprint = get_mnemonic_fingerprint(mnemonic, "")
    txid = "4" * 64
    old_timestamp = (datetime.now() - timedelta(days=2)).isoformat()
    append_history_entry(
        TransactionHistoryEntry(
            timestamp=old_timestamp,
            role="maker",
            success=False,
            failure_reason="Pending confirmation",
            confirmations=0,
            txid=txid,
            cj_amount=1_000_000,
            destination_address="bcrt1qoldpendinghistory0000000000000000000000000",
            wallet_fingerprint=wallet_fingerprint,
            network="regtest",
        ),
        tmp_path,
    )
    backend_settings = ResolvedBackendSettings(
        network="regtest",
        bitcoin_network="regtest",
        backend_type="descriptor_wallet",
        rpc_url="http://127.0.0.1:18443",
        rpc_user="user",
        rpc_password="pass",
        neutrino_url="",
        neutrino_add_peers=[],
        data_dir=tmp_path,
    )
    mock_backend = _make_descriptor_info_mock_backend()
    mock_backend.can_get_confirmations_by_txid.return_value = True
    mock_backend.get_transaction = AsyncMock(
        side_effect=[
            Transaction(txid=txid, raw="00", confirmations=0, block_height=None),
            Transaction(txid=txid, raw="00", confirmations=2, block_height=123),
        ]
    )
    mock_wallet = MagicMock()
    mock_wallet.wallet_fingerprint = wallet_fingerprint
    mock_wallet.sync_with_registered_bonds = AsyncMock(return_value={})
    mock_wallet.get_total_balance = AsyncMock(return_value=0)
    mock_wallet.get_fidelity_bond_balance = AsyncMock(return_value=0)
    mock_wallet.get_balance = AsyncMock(return_value=0)
    mock_wallet.utxo_cache = {}
    mock_wallet.close = AsyncMock()

    with (
        patch(
            "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
            _stub_backend_class(mock_backend),
        ),
        patch("jmwallet.wallet.service.WalletService", return_value=mock_wallet),
    ):
        await _show_wallet_info(mnemonic, backend_settings, reconstruct_history=False)

        first_info_output = capsys.readouterr().out
        pending = read_history(tmp_path)[0]
        assert "Pending Transactions: 1" in first_info_output
        assert pending.success is False
        assert pending.completed_at == ""
        assert pending.failure_reason == "Pending confirmation"

        # Represent a row failed by the compatibility cleanup API in an older run.
        assert (
            cleanup_stale_pending_transactions(
                max_age_minutes=60,
                data_dir=tmp_path,
                wallet_fingerprint=wallet_fingerprint,
            )
            == 1
        )
        assert read_history(tmp_path)[0].success is False
        assert read_history(tmp_path)[0].completed_at != ""

        await _show_wallet_info(mnemonic, backend_settings, reconstruct_history=False)

    repaired = read_history(tmp_path)[0]
    assert repaired.success is True
    assert repaired.confirmations == 2
    assert repaired.failure_reason == ""
    mock_wallet.close.assert_awaited()


def _make_rescan_scan_depth_backend() -> MagicMock:
    """Descriptor backend mock for the ``rescan --scan-depth`` path."""
    mock_backend = _make_descriptor_info_mock_backend()
    mock_backend.is_wallet_setup = AsyncMock(return_value=True)
    mock_backend.set_wallet_creation_height = MagicMock()
    mock_backend.start_background_rescan = AsyncMock()
    mock_backend.get_rescan_status = AsyncMock(return_value={"in_progress": False})
    mock_backend.get_wallet_scan_status = AsyncMock(
        return_value={
            "scanning_in_progress": False,
            "scan_progress": None,
            "scan_duration_s": None,
            "oldest_descriptor_timestamp": 1_230_768_000,
            "birthtime": None,
            "txcount": 0,
        }
    )
    return mock_backend


def test_rescan_scan_depth_reimports_at_wider_range(monkeypatch) -> None:
    """``rescan --scan-depth N`` must re-import descriptors at the wider
    range via ``setup_descriptor_wallet`` (index-coverage repair) with
    ``check_existing=False``, then drive an explicit block rescan. The
    widening import uses ``rescan=False`` so it only registers the new
    addresses; the rescan is run separately so ``--start-height`` is honored.
    """
    monkeypatch.delenv("JOINMARKET_DATA_DIR", raising=False)

    setup_mock = AsyncMock()
    sync_mock = AsyncMock()

    with tempfile.TemporaryDirectory() as tmpdir:
        _make_default_wallet(tmpdir)
        mock_backend = _make_rescan_scan_depth_backend()

        from jmwallet.wallet.service import WalletService

        with (
            patch.object(Path, "home", return_value=Path(tmpdir)),
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            patch.object(WalletService, "setup_descriptor_wallet", setup_mock),
            patch.object(WalletService, "sync_with_registered_bonds", sync_mock),
        ):
            result = runner.invoke(app, ["rescan", "--scan-depth", "8000"])

        assert result.exit_code == 0, f"rescan failed: {result.stdout}"
        assert setup_mock.await_count == 1
        assert setup_mock.await_args is not None
        kwargs = setup_mock.await_args.kwargs
        assert kwargs["scan_range"] == 8000
        # Widening import does not scan; the rescan is driven separately.
        assert kwargs["rescan"] is False
        assert kwargs["check_existing"] is False
        assert kwargs["smart_scan"] is False
        assert kwargs["background_full_rescan"] is False
        # The block rescan runs from genesis when no --start-height is given.
        mock_backend.start_background_rescan.assert_awaited_once()
        assert mock_backend.start_background_rescan.await_args.kwargs["start_height"] == 0
        sync_mock.assert_awaited_once()


def test_rescan_scan_depth_honors_start_height(monkeypatch) -> None:
    """``rescan --scan-depth N --start-height H`` must widen the range and
    rescan from H, not genesis (regression: --start-height was ignored when
    combined with --scan-depth, always restarting from block 0).
    """
    monkeypatch.delenv("JOINMARKET_DATA_DIR", raising=False)

    setup_mock = AsyncMock()
    sync_mock = AsyncMock()

    with tempfile.TemporaryDirectory() as tmpdir:
        _make_default_wallet(tmpdir)
        mock_backend = _make_rescan_scan_depth_backend()

        from jmwallet.wallet.service import WalletService

        with (
            patch.object(Path, "home", return_value=Path(tmpdir)),
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            patch.object(WalletService, "setup_descriptor_wallet", setup_mock),
            patch.object(WalletService, "sync_with_registered_bonds", sync_mock),
        ):
            result = runner.invoke(
                app, ["rescan", "--scan-depth", "8000", "--start-height", "200000"]
            )

        assert result.exit_code == 0, f"rescan failed: {result.stdout}"
        assert setup_mock.await_count == 1
        # The rescan must start from the requested height, not 0.
        mock_backend.start_background_rescan.assert_awaited_once()
        assert mock_backend.start_background_rescan.await_args.kwargs["start_height"] == 200000
        sync_mock.assert_awaited_once()


def test_rescan_scan_depth_capped_at_core_limit(monkeypatch) -> None:
    """``rescan --scan-depth N`` must cap N at Bitcoin Core's per-descriptor
    range limit (1,000,000). Larger values would otherwise be rejected by
    importdescriptors with "Range is too large", failing the whole import.
    """
    monkeypatch.delenv("JOINMARKET_DATA_DIR", raising=False)

    setup_mock = AsyncMock()
    sync_mock = AsyncMock()

    with tempfile.TemporaryDirectory() as tmpdir:
        _make_default_wallet(tmpdir)
        mock_backend = _make_rescan_scan_depth_backend()

        from jmwallet.wallet.service import WalletService

        with (
            patch.object(Path, "home", return_value=Path(tmpdir)),
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            patch.object(WalletService, "setup_descriptor_wallet", setup_mock),
            patch.object(WalletService, "sync_with_registered_bonds", sync_mock),
        ):
            result = runner.invoke(app, ["rescan", "--scan-depth", "5000000"])

        assert result.exit_code == 0, f"rescan failed: {result.stdout}"
        assert setup_mock.await_count == 1
        assert setup_mock.await_args is not None
        kwargs = setup_mock.await_args.kwargs
        # Capped to Bitcoin Core's 1,000,000 limit, not the requested 5,000,000.
        assert kwargs["scan_range"] == 1_000_000
        sync_mock.assert_awaited_once()


def test_info_first_time_setup_uses_bond_aware_sync(monkeypatch) -> None:
    """``info`` first-time setup must go through the bond-aware sync.

    The bond-aware path imports the base descriptors (and any registered
    fidelity bonds) with a rescan via ``setup_descriptor_wallet``. It does not
    pass ``scan_range`` explicitly; ``setup_descriptor_wallet`` defaults it to
    the configured ``[wallet].scan_range`` (covered by
    ``test_setup_descriptor_wallet_defaults_scan_range_to_wallet_scan_range``).
    """
    monkeypatch.delenv("JOINMARKET_DATA_DIR", raising=False)

    setup_mock = AsyncMock()

    with tempfile.TemporaryDirectory() as tmpdir:
        _make_default_wallet(tmpdir)
        mock_backend = _make_descriptor_info_mock_backend()

        from jmwallet.wallet.service import WalletService

        with (
            patch.object(Path, "home", return_value=Path(tmpdir)),
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            patch.object(
                WalletService, "is_descriptor_wallet_ready", AsyncMock(return_value=False)
            ),
            patch.object(WalletService, "setup_descriptor_wallet", setup_mock),
            patch.object(WalletService, "sync_with_descriptor_wallet", AsyncMock(return_value=[])),
        ):
            result = runner.invoke(app, ["info", "--backend", "descriptor_wallet"])

        assert result.exit_code == 0, f"info failed: {result.stdout}"
        assert setup_mock.await_count == 1
        assert setup_mock.await_args is not None
        # First-time setup imports with a rescan; no explicit scan_range (the
        # configured value is applied as setup_descriptor_wallet's default).
        assert setup_mock.await_args.kwargs.get("rescan") is True
        assert "scan_range" not in setup_mock.await_args.kwargs


def test_rescan_without_scan_depth_uses_plain_block_rescan(monkeypatch) -> None:
    """Without ``--scan-depth``, ``rescan`` must use the plain block-rescan
    path (``start_background_rescan``) and never re-import descriptors via
    ``setup_descriptor_wallet`` (time-coverage repair only)."""
    monkeypatch.delenv("JOINMARKET_DATA_DIR", raising=False)

    setup_mock = AsyncMock()
    sync_mock = AsyncMock()

    with tempfile.TemporaryDirectory() as tmpdir:
        _make_default_wallet(tmpdir)
        mock_backend = _make_descriptor_info_mock_backend()
        mock_backend.is_wallet_setup = AsyncMock(return_value=True)
        mock_backend.set_wallet_creation_height = MagicMock()
        mock_backend.start_background_rescan = AsyncMock()
        mock_backend.get_rescan_status = AsyncMock(return_value={"in_progress": False})
        mock_backend.get_wallet_scan_status = AsyncMock(
            return_value={
                "scanning_in_progress": False,
                "scan_progress": None,
                "scan_duration_s": None,
                "oldest_descriptor_timestamp": 1_230_768_000,
                "birthtime": None,
                "txcount": 0,
            }
        )

        from jmwallet.wallet.service import WalletService

        with (
            patch.object(Path, "home", return_value=Path(tmpdir)),
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            patch.object(WalletService, "setup_descriptor_wallet", setup_mock),
            patch.object(WalletService, "sync_with_registered_bonds", sync_mock),
            patch("jmwallet.cli.wallet.asyncio.sleep", new=AsyncMock()),
        ):
            result = runner.invoke(app, ["rescan", "--start-height", "0"])

        assert result.exit_code == 0, f"rescan failed: {result.stdout}"
        setup_mock.assert_not_awaited()
        mock_backend.start_background_rescan.assert_awaited_once()
        sync_mock.assert_awaited_once()


def test_print_scan_status_formats_idle_run(capsys: pytest.CaptureFixture) -> None:
    """Import timestamps must not be presented as completed scan coverage."""
    from jmwallet.cli.wallet import _print_scan_status

    one_year_ago = 1_700_000_000
    _print_scan_status(
        {
            "scanning_in_progress": False,
            "scan_progress": None,
            "scan_duration_s": None,
            "oldest_descriptor_timestamp": one_year_ago,
            "birthtime": one_year_ago,
            "txcount": 42,
        }
    )
    out = capsys.readouterr().out
    assert "Bitcoin Core wallet scan status" in out
    assert "Transactions known to Core" in out
    assert "42" in out
    assert "Rescan currently running:      no" in out
    assert "Oldest descriptor timestamp" in out
    assert "Historical scan coverage: unknown" in out
    assert "Bitcoin Core has only scanned" not in out
    assert "jm-wallet rescan" not in out


def test_print_scan_status_formats_running_rescan(capsys: pytest.CaptureFixture) -> None:
    """When a rescan is in progress, the formatter reports progress and
    duration."""
    from jmwallet.cli.wallet import _print_scan_status

    _print_scan_status(
        {
            "scanning_in_progress": True,
            "scan_progress": 0.5,
            "scan_duration_s": 120,
            "oldest_descriptor_timestamp": 1_230_768_000,  # genesis -> no hint
            "birthtime": None,
            "txcount": 0,
        }
    )
    out = capsys.readouterr().out
    assert "Rescan currently running:      yes (50.0%, 120s elapsed)" in out
    # Coverage hint must NOT fire at the genesis boundary.
    assert "Bitcoin Core has only scanned" not in out


def test_print_scan_status_unavailable_is_not_idle(capsys: pytest.CaptureFixture) -> None:
    from jmwallet.cli.wallet import _print_scan_status

    _print_scan_status({"scanning_in_progress": None})
    out = capsys.readouterr().out
    assert "unknown (status unavailable)" in out
    assert "Rescan currently running:      no" not in out


@pytest.mark.asyncio
async def test_rescan_polling_unavailable_does_not_claim_completion(
    capsys: pytest.CaptureFixture,
) -> None:
    from jmwallet.cli.wallet import _await_rescan_completion

    backend = MagicMock()
    backend.get_rescan_status = AsyncMock(
        side_effect=[None, {}, {"in_progress": True, "progress": 0.5}, {"in_progress": False}]
    )
    progress = MagicMock()
    await _await_rescan_completion(backend, poll_interval_seconds=0, progress_callback=progress)
    assert backend.get_rescan_status.await_count == 4
    progress.assert_called_once_with(0.5, 0.0)
    out = capsys.readouterr().out
    assert "outcome is unverified" in out
    assert "Rescan complete" not in out


def test_info_scan_status_flag_prints_diagnostics_and_exits(monkeypatch) -> None:
    """``jm-wallet info --scan-status`` calls ``get_wallet_scan_status`` and
    exits without running the regular sync (``setup_descriptor_wallet`` /
    ``sync_with_descriptor_wallet`` must not be awaited)."""
    monkeypatch.delenv("JOINMARKET_DATA_DIR", raising=False)

    setup_mock = AsyncMock()
    sync_mock = AsyncMock(return_value=[])

    with tempfile.TemporaryDirectory() as tmpdir:
        _make_default_wallet(tmpdir)
        mock_backend = _make_descriptor_info_mock_backend()
        mock_backend.is_wallet_setup = AsyncMock(return_value=True)
        mock_backend.get_wallet_scan_status = AsyncMock(
            return_value={
                "scanning_in_progress": False,
                "scan_progress": None,
                "scan_duration_s": None,
                "oldest_descriptor_timestamp": 1_700_000_000,
                "birthtime": 1_700_000_000,
                "txcount": 99,
            }
        )

        from jmwallet.wallet.service import WalletService

        with (
            patch.object(Path, "home", return_value=Path(tmpdir)),
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            patch.object(WalletService, "setup_descriptor_wallet", setup_mock),
            patch.object(WalletService, "sync_with_descriptor_wallet", sync_mock),
        ):
            result = runner.invoke(app, ["info", "--backend", "descriptor_wallet", "--scan-status"])

        assert result.exit_code == 0, f"info --scan-status failed: {result.stdout}"
        assert "Bitcoin Core wallet scan status" in result.stdout
        assert "99" in result.stdout
        # No sync work should have happened.
        assert setup_mock.await_count == 0
        assert sync_mock.await_count == 0
        mock_backend.get_wallet_scan_status.assert_awaited_once()


@pytest.mark.asyncio
async def test_info_forwards_configured_initial_scan_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from jmcore.cli_common import resolve_backend_settings
    from jmcore.settings import JoinMarketSettings

    from jmwallet.cli.wallet import _show_wallet_info

    monkeypatch.setenv("JOINMARKET_DATA_DIR", str(tmp_path))
    settings = JoinMarketSettings(
        data_dir=tmp_path,
        bitcoin={"network": "regtest", "backend_type": "descriptor_wallet"},
        wallet={"scan_start_height": 600_000, "scan_lookback_blocks": 321},
    )
    resolved = resolve_backend_settings(settings)
    backend = _make_descriptor_info_mock_backend()
    backend.get_wallet_scan_status = AsyncMock(return_value={"scanning_in_progress": False})
    stub = _stub_backend_class(backend)
    construct = MagicMock(return_value=backend)
    with (
        patch.object(stub, "__new__", construct),
        patch("jmwallet.backends.descriptor_wallet.DescriptorWalletBackend", stub),
    ):
        await _show_wallet_info(
            "abandon " * 11 + "about", resolved, scan_status_only=True, reconstruct_history=False
        )
    assert construct.call_args.kwargs["scan_start_height"] == 600_000
    assert construct.call_args.kwargs["scan_lookback_blocks"] == 321


def test_rescan_blocking_invokes_rescan_blockchain(monkeypatch) -> None:
    """``jm-wallet rescan`` (default --wait) drives the rescan via the
    background path and polls ``get_rescan_status`` until completion.

    This avoids the 30-minute HTTP timeout that used to kill the CLI on
    long mainnet rescans even though Bitcoin Core kept scanning."""
    monkeypatch.delenv("JOINMARKET_DATA_DIR", raising=False)
    sync_mock = AsyncMock()

    with tempfile.TemporaryDirectory() as tmpdir:
        _make_default_wallet(tmpdir)
        mock_backend = _make_descriptor_info_mock_backend()
        mock_backend.is_wallet_setup = AsyncMock(return_value=True)
        mock_backend.set_wallet_creation_height = MagicMock()
        mock_backend.rescan_blockchain = AsyncMock()
        mock_backend.start_background_rescan = AsyncMock()
        mock_backend.get_rescan_status = AsyncMock(
            side_effect=[
                {"in_progress": True, "progress": 0.1, "duration": 1},
                {"in_progress": True, "progress": 0.9, "duration": 5},
                {"in_progress": False},
            ]
        )
        status_seq = [
            {
                "scanning_in_progress": False,
                "scan_progress": None,
                "scan_duration_s": None,
                "oldest_descriptor_timestamp": 1_700_000_000,
                "birthtime": None,
                "txcount": 0,
            },
            {
                "scanning_in_progress": False,
                "scan_progress": None,
                "scan_duration_s": None,
                "oldest_descriptor_timestamp": 1_700_000_000,
                "birthtime": None,
                "txcount": 5,
            },
        ]
        mock_backend.get_wallet_scan_status = AsyncMock(side_effect=status_seq)

        from jmwallet.wallet.service import WalletService

        with (
            patch.object(Path, "home", return_value=Path(tmpdir)),
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            patch.object(WalletService, "sync_with_registered_bonds", sync_mock),
            patch("jmwallet.cli.wallet.asyncio.sleep", new=AsyncMock()),
        ):
            result = runner.invoke(app, ["rescan", "--start-height", "0"])

        assert result.exit_code == 0, f"rescan failed: {result.stdout}"
        # Blocking rescan_blockchain is no longer used; we go via the
        # non-timing-out background path and poll for completion.
        mock_backend.rescan_blockchain.assert_not_awaited()
        mock_backend.start_background_rescan.assert_awaited_once()
        kwargs = mock_backend.start_background_rescan.await_args.kwargs
        assert kwargs.get("start_height") == 0
        assert mock_backend.get_rescan_status.await_count >= 2
        sync_mock.assert_awaited_once()
        assert "Before rescan" in result.stdout
        assert "After rescan" in result.stdout
        assert "Bitcoin Core has only scanned" not in result.stdout


def test_rescan_polling_interrupt_is_safe(monkeypatch) -> None:
    """If the user Ctrl-Cs the polling loop, the CLI exits cleanly with a
    note explaining the server-side rescan continues. The rescan itself
    was already triggered server-side before polling started, so we don't
    need to abort it."""
    monkeypatch.delenv("JOINMARKET_DATA_DIR", raising=False)

    with tempfile.TemporaryDirectory() as tmpdir:
        _make_default_wallet(tmpdir)
        mock_backend = _make_descriptor_info_mock_backend()
        mock_backend.is_wallet_setup = AsyncMock(return_value=True)
        mock_backend.set_wallet_creation_height = MagicMock()
        mock_backend.rescan_blockchain = AsyncMock()
        mock_backend.start_background_rescan = AsyncMock()
        mock_backend.get_rescan_status = AsyncMock(side_effect=KeyboardInterrupt())
        mock_backend.get_wallet_scan_status = AsyncMock(
            return_value={
                "scanning_in_progress": False,
                "scan_progress": None,
                "scan_duration_s": None,
                "oldest_descriptor_timestamp": 1_700_000_000,
                "birthtime": None,
                "txcount": 0,
            }
        )

        with (
            patch.object(Path, "home", return_value=Path(tmpdir)),
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
            patch("jmwallet.cli.wallet.asyncio.sleep", new=AsyncMock()),
        ):
            result = runner.invoke(app, ["rescan", "--start-height", "0"])

        assert result.exit_code == 0, f"rescan after Ctrl-C failed: {result.stdout}"
        mock_backend.start_background_rescan.assert_awaited_once()
        assert "Polling interrupted" in result.stdout


def test_rescan_errors_when_wallet_not_loaded(monkeypatch) -> None:
    """``jm-wallet rescan`` exits non-zero if the wallet has not been set
    up in Bitcoin Core yet (avoids loading state changes side-effects)."""
    monkeypatch.delenv("JOINMARKET_DATA_DIR", raising=False)

    with tempfile.TemporaryDirectory() as tmpdir:
        _make_default_wallet(tmpdir)
        mock_backend = _make_descriptor_info_mock_backend()
        mock_backend.is_wallet_setup = AsyncMock(return_value=False)
        mock_backend.set_wallet_creation_height = MagicMock()
        mock_backend.rescan_blockchain = AsyncMock()
        mock_backend.start_background_rescan = AsyncMock()

        with (
            patch.object(Path, "home", return_value=Path(tmpdir)),
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                _stub_backend_class(mock_backend),
            ),
        ):
            result = runner.invoke(app, ["rescan"])

        assert result.exit_code != 0
        mock_backend.rescan_blockchain.assert_not_called()
        mock_backend.start_background_rescan.assert_not_called()


def _write_neutrino_config(tmpdir: str) -> None:
    """Write a minimal config.toml at ``<tmpdir>/.joinmarket-ng/config.toml``
    that selects the Neutrino backend, so CLI commands resolve to it."""
    cfg_dir = Path(tmpdir) / ".joinmarket-ng"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "config.toml").write_text(
        "[bitcoin]\n"
        'backend_type = "neutrino"\n'
        'neutrino_url = "http://127.0.0.1:0"\n'
        "\n"
        "[network]\n"
        'network = "regtest"\n'
    )


def test_info_scan_status_fails_fast_on_neutrino_backend(monkeypatch) -> None:
    """``jm-wallet info --scan-status`` is a Bitcoin Core descriptor-wallet
    diagnostic with no Neutrino analogue. When the configured backend is
    Neutrino, the command must refuse up front rather than instantiate
    the Neutrino backend and wait for it to sync before erroring."""
    monkeypatch.delenv("JOINMARKET_DATA_DIR", raising=False)

    with tempfile.TemporaryDirectory() as tmpdir:
        _make_default_wallet(tmpdir)
        _write_neutrino_config(tmpdir)

        # Sentinel: if either backend gets instantiated, the test fails.
        # The early-exit guard must trip before backend construction.
        neutrino_ctor = MagicMock(side_effect=AssertionError("neutrino backend instantiated"))
        descriptor_ctor = MagicMock(side_effect=AssertionError("descriptor backend instantiated"))

        with (
            patch.object(Path, "home", return_value=Path(tmpdir)),
            patch("jmwallet.backends.neutrino.NeutrinoBackend", neutrino_ctor),
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                descriptor_ctor,
            ),
        ):
            result = runner.invoke(app, ["info", "--scan-status"])

        assert result.exit_code == 2, f"expected exit 2, got {result.exit_code}: {result.stdout}"
        neutrino_ctor.assert_not_called()
        descriptor_ctor.assert_not_called()


def test_rescan_fails_fast_on_neutrino_backend(monkeypatch) -> None:
    """``jm-wallet rescan`` is a Bitcoin Core wallet operation. When the
    configured backend is Neutrino, the command must refuse with a clear
    message instead of trying to connect to Bitcoin Core (which would
    fail with a confusing connection error)."""
    monkeypatch.delenv("JOINMARKET_DATA_DIR", raising=False)

    with tempfile.TemporaryDirectory() as tmpdir:
        _make_default_wallet(tmpdir)
        _write_neutrino_config(tmpdir)

        descriptor_ctor = MagicMock(side_effect=AssertionError("descriptor backend instantiated"))

        with (
            patch.object(Path, "home", return_value=Path(tmpdir)),
            patch(
                "jmwallet.backends.descriptor_wallet.DescriptorWalletBackend",
                descriptor_ctor,
            ),
        ):
            result = runner.invoke(app, ["rescan"])

        assert result.exit_code == 2, f"expected exit 2, got {result.exit_code}: {result.stdout}"
        descriptor_ctor.assert_not_called()


# ---------------------------------------------------------------------------
# send --input-utxo (issue #587)
# ---------------------------------------------------------------------------


def test_send_rejects_select_utxos_and_input_utxo_together():
    """--select-utxos and --input-utxo are mutually exclusive."""
    with patch("jmwallet.cli.send.resolve_mnemonic") as mock_resolve:
        result = runner.invoke(
            app,
            [
                "send",
                "bcrt1qtestdestination000000000000000000000000000",
                "--amount",
                "1000",
                "--network",
                "regtest",
                "--backend",
                "descriptor_wallet",
                "--select-utxos",
                "--input-utxo",
                f"{'aa' * 32}:0",
            ],
            env={
                "MNEMONIC": "abandon abandon abandon abandon abandon abandon "
                "abandon abandon abandon abandon abandon about"
            },
        )

    assert result.exit_code == 1
    mock_resolve.assert_not_called()


def test_send_rejects_allow_conflicts_without_named_inputs() -> None:
    with patch("jmwallet.cli.send.resolve_mnemonic") as mock_resolve:
        result = runner.invoke(
            app,
            [
                "send",
                "bcrt1qtestdestination000000000000000000000000000",
                "--allow-conflicts",
            ],
        )

    assert result.exit_code == 1
    assert "requires at least one --input-utxo" in result.stderr
    mock_resolve.assert_not_called()


def test_send_rejects_allow_conflicts_with_neutrino() -> None:
    settings = MagicMock()
    settings.wallet.max_fee_rate_sat_vb = 1_000.0
    resolved_mnemonic = MagicMock(
        mnemonic="abandon " * 11 + "about",
        bip39_passphrase="",
        creation_height=None,
    )
    backend_settings = MagicMock(backend_type="neutrino")

    with (
        patch("jmwallet.cli.send.setup_cli", return_value=settings),
        patch("jmwallet.cli.send.resolve_mnemonic", return_value=resolved_mnemonic),
        patch("jmwallet.cli.send.resolve_backend_settings", return_value=backend_settings),
        patch("jmwallet.cli.send._send_transaction") as send_transaction,
    ):
        result = runner.invoke(
            app,
            [
                "send",
                "bcrt1qtestdestination000000000000000000000000000",
                "--allow-conflicts",
                "--input-utxo",
                f"{'aa' * 32}:0",
            ],
        )

    assert result.exit_code == 1
    send_transaction.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy_result", "expected_reason"),
    [
        (
            MagicMock(
                allowed=False,
                reject_reason="txn-mempool-conflict",
                reject_details="replacement adds unconfirmed inputs",
                package_error=None,
            ),
            "replacement adds unconfirmed inputs",
        ),
        (
            MagicMock(allowed=None, reject_reason=None, reject_details=None, package_error=None),
            "Bitcoin Core testmempoolaccept did not explicitly allow the transaction",
        ),
        (
            NotImplementedError("not supported"),
            "Bitcoin Core testmempoolaccept unavailable or malformed: not supported",
        ),
        (
            ValueError("Malformed testmempoolaccept response"),
            "Bitcoin Core testmempoolaccept unavailable or malformed: "
            "Malformed testmempoolaccept response",
        ),
    ],
)
async def test_send_conflict_preflight_rejection_finalizes_without_broadcast(
    tmp_path: Path,
    policy_result: object,
    expected_reason: str,
) -> None:
    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        utxo = mocks.wallet.get_utxos.return_value[0]
        if isinstance(policy_result, Exception):
            mocks.backend.test_mempool_accept.side_effect = policy_result
        else:
            mocks.backend.test_mempool_accept.return_value = policy_result
        with patch(
            "jmwallet.wallet.spend.resolve_input_utxos",
            AsyncMock(return_value=([utxo], None)),
        ) as resolver:
            from jmwallet.cli.send import _send_transaction

            with pytest.raises(typer.Exit):
                await _send_transaction(
                    mnemonic="abandon " * 11 + "about",
                    destination="bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
                    amount=0,
                    mixdepth=0,
                    fee_rate=1.0,
                    block_target=None,
                    backend_settings=backend_settings,
                    broadcast=True,
                    skip_confirmation=True,
                    interactive_utxo_selection=False,
                    input_utxos=[utxo.outpoint],
                    allow_conflicts=True,
                )

    resolver.assert_awaited_once()
    mocks.backend.test_mempool_accept.assert_awaited_once()
    mocks.backend.broadcast_transaction.assert_not_awaited()
    mocks.finalize_history.assert_called_once_with(
        mocks.send_entry,
        txid="",
        success=False,
        failure_reason=expected_reason,
        data_dir=tmp_path,
        history_persisted=True,
    )


@pytest.mark.asyncio
async def test_send_conflict_preflight_allowed_continues_no_broadcast(tmp_path: Path) -> None:
    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        utxo = mocks.wallet.get_utxos.return_value[0]
        mocks.backend.test_mempool_accept.return_value = MagicMock(
            allowed=True,
            reject_reason=None,
            reject_details=None,
            package_error=None,
        )
        with patch(
            "jmwallet.wallet.spend.resolve_input_utxos",
            AsyncMock(return_value=([utxo], None)),
        ):
            from jmwallet.cli.send import _send_transaction

            await _send_transaction(
                mnemonic="abandon " * 11 + "about",
                destination="bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
                amount=0,
                mixdepth=0,
                fee_rate=1.0,
                block_target=None,
                backend_settings=backend_settings,
                broadcast=False,
                skip_confirmation=True,
                interactive_utxo_selection=False,
                input_utxos=[utxo.outpoint],
                allow_conflicts=True,
            )

    mocks.backend.test_mempool_accept.assert_awaited_once()
    mocks.backend.broadcast_transaction.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_output_omits_raw_tx_prefix(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with _mock_send_execution(tmp_path) as (backend_settings, _mocks):
        await _run_mock_send(backend_settings, broadcast=True)

    out = capsys.readouterr().out
    assert "Signed Transaction (" in out
    assert "a" * 16 not in out


@pytest.mark.asyncio
async def test_send_with_input_utxo_spends_only_that_utxo(tmp_path: Path) -> None:
    """--input-utxo spends exactly the named UTXO, skipping auto-selection."""
    from jmwallet.wallet.models import UTXOInfo

    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        other_utxo = UTXOInfo(
            txid="b" * 64,
            vout=1,
            value=500_000,
            address="bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
            confirmations=6,
            scriptpubkey="0014" + "22" * 20,
            path="m/84'/1'/0'/0/1",
            mixdepth=0,
        )
        existing_utxos = mocks.wallet.get_utxos.return_value
        mocks.wallet.get_utxos = AsyncMock(return_value=[*existing_utxos, other_utxo])

        from jmwallet.cli.send import _send_transaction

        await _send_transaction(
            mnemonic="abandon " * 11 + "about",
            destination="bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
            amount=0,
            mixdepth=0,
            fee_rate=1.0,
            block_target=None,
            backend_settings=backend_settings,
            broadcast=True,
            skip_confirmation=True,
            interactive_utxo_selection=False,
            input_utxos=[f"{'a' * 64}:0"],
        )

    # Only the explicitly named UTXO (value 100_000) was signed and spent;
    # the other 500_000-sat UTXO must not have been swept in.
    assert mocks.wallet.sign_input.call_count == 1
    signed_utxo = mocks.wallet.sign_input.call_args.args[2]
    assert (signed_utxo.txid, signed_utxo.vout) == ("a" * 64, 0)


@pytest.mark.asyncio
async def test_send_with_unknown_input_utxo_exits_without_broadcasting(tmp_path: Path) -> None:
    """An input UTXO that doesn't exist must fail loudly, not fall back to auto-selection."""
    with _mock_send_execution(tmp_path) as (backend_settings, mocks):
        mocks.wallet.utxo_cache = {}

        from jmwallet.cli.send import _send_transaction

        with pytest.raises(typer.Exit):
            await _send_transaction(
                mnemonic="abandon " * 11 + "about",
                destination="bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m",
                amount=0,
                mixdepth=0,
                fee_rate=1.0,
                block_target=None,
                backend_settings=backend_settings,
                broadcast=True,
                skip_confirmation=True,
                interactive_utxo_selection=False,
                input_utxos=[f"{'c' * 64}:0"],
            )

    mocks.backend.broadcast_transaction.assert_not_awaited()
    mocks.wallet.sign_input.assert_not_called()
