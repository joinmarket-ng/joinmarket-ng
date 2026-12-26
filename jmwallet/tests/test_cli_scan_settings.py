"""The CLI commands must search for coins as deep as ``jm-wallet info`` does."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from _jmwallet_test_helpers import TEST_MNEMONIC
from jmcore.settings import reset_settings
from typer.testing import CliRunner

from jmwallet.cli import app


class _WalletOpenedError(Exception):
    """Stops the command once the wallet has been configured."""


@pytest.mark.parametrize(
    "command",
    [
        ["info"],
        ["send", "bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m", "--amount", "50000"],
        ["freeze"],
        ["address", "new"],
        ["sync-bonds"],
        ["recover-bonds"],
    ],
    ids=lambda command: command[0],
)
def test_configured_scan_settings_reach_the_wallet(command: list[str], tmp_path: Path) -> None:
    mnemonic_file = tmp_path / "wallet.mnemonic"
    mnemonic_file.write_text(TEST_MNEMONIC)
    mnemonic_file.chmod(0o600)
    (tmp_path / "config.toml").write_text("[wallet]\ngap_limit = 100\nscan_range = 5000\n")
    options = ["--mnemonic-file", str(mnemonic_file), "--data-dir", str(tmp_path)]
    options += ["--network", "regtest", "--backend", "neutrino"]
    # ``address`` takes the shared options before its subcommand.
    args = [command[0], *options, *command[1:]] if command[0] == "address" else [*command, *options]
    backend = MagicMock()
    backend.wait_for_sync = AsyncMock(return_value=True)
    backend.get_mempool_min_fee = AsyncMock(return_value=None)
    backend.estimate_fee = AsyncMock(return_value=1.0)

    reset_settings()
    try:
        with (
            patch("jmwallet.backends.neutrino.NeutrinoBackend", return_value=backend),
            patch(
                "jmwallet.wallet.service.WalletService", side_effect=_WalletOpenedError
            ) as wallet_service,
        ):
            result = CliRunner().invoke(app, args)
    finally:
        reset_settings()

    assert isinstance(result.exception, _WalletOpenedError), result.output
    assert wallet_service.call_args.kwargs["gap_limit"] == 100
    assert wallet_service.call_args.kwargs["scan_range"] == 5000
