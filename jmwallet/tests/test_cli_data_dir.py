"""Commands must use ``data_dir`` from config.toml, as the maker and taker do."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from _jmwallet_test_helpers import TEST_MNEMONIC
from jmcore.settings import reset_settings
from test_cold_wallet_cli import SEEDSIGNER_REGISTRATION
from typer.testing import CliRunner

from jmwallet.cli import app
from jmwallet.history import append_history_entry, create_send_history_entry

FINGERPRINT = "73c5da0a"
PUBKEY = "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
BOND = "bc1qul0q45njptsadnymdtv34at7karyva3v7k2vj8qc7m2702rnvddq0z20u5"

runner = CliRunner()


class _RegistryOpenedError(Exception):
    """Stops the command once it has picked a bond registry."""


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A data directory that is only named in config.toml."""
    configured = tmp_path / "configured"
    config_file = tmp_path / "config.toml"
    config_file.write_text(f'data_dir = "{configured}"\n')
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("JOINMARKET_CONFIG_FILE", str(config_file))
    reset_settings()
    yield configured
    reset_settings()


@pytest.mark.parametrize("command", ["generate", "import"])
def test_new_wallet_is_saved_in_configured_data_dir(
    command: str, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if command == "import":
        monkeypatch.setenv("MNEMONIC", TEST_MNEMONIC)

    with patch("jmwallet.cli.wallet._record_wallet_creation_height"):
        result = runner.invoke(app, [command, "--no-prompt-password"])

    assert result.exit_code == 0, result.output
    assert (data_dir / "wallets" / "default.mnemonic").is_file()
    assert (data_dir / "cmtdata" / "commitments.json").is_file() == (command == "generate")


@pytest.mark.parametrize(
    "command",
    [
        ["create-bond-address", PUBKEY, "--locktime-date", "2040-01"],
        ["import-bond-registration", SEEDSIGNER_REGISTRATION],
        ["generate-hot-keypair", "--bond-address", BOND],
        ["prepare-certificate-message", BOND],
        ["import-certificate", BOND, "--cert-signature", "AA=="],
        ["spend-bond", BOND, BOND],
    ],
    ids=lambda command: command[0],
)
def test_cold_wallet_command_uses_configured_data_dir(command: list[str], data_dir: Path) -> None:
    with patch(
        "jmwallet.wallet.bond_registry.load_registry", side_effect=_RegistryOpenedError
    ) as load_registry:
        result = runner.invoke(app, [*command, "--wallet-fingerprint", FINGERPRINT])

    assert isinstance(result.exception, _RegistryOpenedError), result.output
    assert load_registry.call_args.args[0] == data_dir


def test_bond_saved_by_an_older_version_is_pointed_to(
    data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Older versions ignored data_dir, so the bond can still be in the default directory."""
    default = tmp_path / "home" / ".joinmarket-ng"
    scope = ["--wallet-fingerprint", FINGERPRINT]
    created = runner.invoke(
        app,
        ["import-bond-registration", SEEDSIGNER_REGISTRATION, *scope, "--data-dir", str(default)],
    )
    assert created.exit_code == 0, created.output
    registry = json.loads((default / f"fidelity_bonds_{FINGERPRINT}.json").read_text())
    address = registry["bonds"][0]["address"]
    reset_settings()
    monkeypatch.delenv("JOINMARKET_DATA_DIR")

    missing = runner.invoke(app, ["spend-bond", address, BOND, *scope])

    assert missing.exit_code == 1
    assert f"--data-dir {default}" in missing.output


@pytest.mark.parametrize("options", [[], ["--all-wallets"]], ids=["one-wallet", "all-wallets"])
def test_history_reads_configured_data_dir(options: list[str], data_dir: Path) -> None:
    entry = create_send_history_entry(
        destination=BOND,
        change_address="",
        amount=50_000,
        mining_fee=200,
        source_mixdepth=0,
        selected_utxos=[],
        txid="ab" * 32,
        wallet_fingerprint=FINGERPRINT,
    )
    append_history_entry(entry, data_dir)

    result = runner.invoke(app, ["history", *options])

    assert result.exit_code == 0, result.output
    assert entry.txid in result.output
