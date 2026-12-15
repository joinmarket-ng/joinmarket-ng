from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

generate_completions = importlib.import_module("generate_completions")


def _command_params(cli_name: str, command: str) -> dict[str, Any]:
    cli = generate_completions.introspect_cli(
        cli_name, generate_completions.CLI_APPS[cli_name]
    )
    cmd = next(c for c in cli.commands if c.name == command)
    return {p.opts[0]: p for p in cmd.params}


def test_introspection_preserves_choices_paths_and_flags() -> None:
    params = _command_params("jm-taker", "coinjoin")

    network = params["--network"]
    assert network.choices == ["mainnet", "testnet", "signet", "regtest"]
    assert not network.is_flag

    mnemonic_file = params["--mnemonic-file"]
    assert mnemonic_file.is_path
    assert not mnemonic_file.is_dir
    assert mnemonic_file.choices == []

    assert params["--yes"].is_flag
    assert not params["--amount"].is_path


def test_main_fails_when_a_cli_cannot_be_introspected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        generate_completions,
        "CLI_APPS",
        {"jm-taker": "taker.cli:app", "jm-missing": "jm_missing_module.cli:app"},
    )
    monkeypatch.setattr(
        sys, "argv", ["generate_completions.py", "--out-dir", str(tmp_path)]
    )

    assert generate_completions.main() == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "jm-taker.bash",
        "jm-taker.zsh",
    ]
