"""A user's explicit word authorizes one recovered wallet without losing commitments."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jmcore.paths import create_commitment_history
from jmwallet.commitment_history import (
    initialize_commitment_history_for_new_wallet,
    is_first_wallet_in_data_dir,
)

from taker.podle_manager import (
    CommitmentHistoryError,
    InvalidCommitmentImportError,
    PoDLEManager,
    commitment_history_status,
    confirm_commitment_history,
    initialize_commitment_history,
)

_GENERATED = "legal winner thank year wave sausage worth useful legal winner thank yellow"
_RECOVERED = "abandon " * 11 + "about"
_OTHER = "zoo " * 11 + "wrong"
_OUTPOINT = "ab" * 32 + ":0"


def _history_path(data_dir: Path) -> Path:
    return data_dir / "cmtdata" / "commitments.json"


def _external(nonce: str = "aa", outpoint: str = _OUTPOINT) -> dict[str, object]:
    return {outpoint: {"P": "02", "reveal": {"0": {"P2": "03", "s": nonce, "e": "bb"}}}}


def _export(used: list[str], external: dict[str, object] | None = None) -> str:
    return json.dumps({"used": used, "external": external or {}})


def _generate(data_dir: Path, mnemonic: str = _GENERATED) -> None:
    wallet = data_dir / "wallets" / "generated.jmdat"
    first = is_first_wallet_in_data_dir(data_dir, wallet)
    wallet.parent.mkdir(exist_ok=True)
    wallet.write_bytes(b"wallet")
    initialize_commitment_history_for_new_wallet(
        data_dir, mnemonic=mnemonic, wallet_file=wallet, first_wallet=first
    )


def _status(data_dir: Path, mnemonic: str = _RECOVERED, passphrase: str = "") -> str:
    return commitment_history_status(data_dir, mnemonic=mnemonic, passphrase=passphrase)


@pytest.mark.parametrize("history_json", [None, _export(["AB"])])
def test_recovery_into_empty_directory_then_generation(
    tmp_path: Path, history_json: str | None
) -> None:
    assert _status(tmp_path) == "missing"
    confirm_commitment_history(tmp_path, mnemonic=_RECOVERED, history_json=history_json)
    _generate(tmp_path)

    assert _status(tmp_path) == "ready"
    assert _status(tmp_path, _GENERATED) == "ready"
    assert _status(tmp_path, _OTHER) == "unauthorized"
    used = PoDLEManager(tmp_path, mnemonic=_RECOVERED).used_commitments
    assert used == (set() if history_json is None else {"ab"})


@pytest.mark.parametrize("history_json", [None, _export(["CD"], _external())])
def test_recovery_after_generation_keeps_existing_commitments(
    tmp_path: Path, history_json: str | None
) -> None:
    _generate(tmp_path)
    manager = PoDLEManager(tmp_path, mnemonic=_GENERATED)
    manager.used_commitments.add("ab")
    manager._save()
    assert _status(tmp_path) == "unauthorized"

    confirm_commitment_history(tmp_path, mnemonic=_RECOVERED, history_json=history_json)

    assert _status(tmp_path) == "ready"
    assert _status(tmp_path, _GENERATED) == "ready"
    assert _status(tmp_path, _OTHER) == "unauthorized"
    saved = PoDLEManager(tmp_path, mnemonic=_RECOVERED)
    assert saved.used_commitments == ({"ab"} if history_json is None else {"ab", "cd"})
    assert saved.external_commitments == ({} if history_json is None else _external())


def test_confirmation_covers_one_passphrase_identity(tmp_path: Path) -> None:
    confirm_commitment_history(tmp_path, mnemonic=_RECOVERED, passphrase="one")
    assert _status(tmp_path, passphrase="one") == "ready"
    assert _status(tmp_path, passphrase="two") == "unauthorized"
    assert _status(tmp_path) == "unauthorized"


def test_confirmed_wallet_stays_isolated_after_reference_client_rewrite(tmp_path: Path) -> None:
    confirm_commitment_history(tmp_path, mnemonic=_RECOVERED)
    _history_path(tmp_path).write_text(_export(["ab"]))
    assert _status(tmp_path) == "ready"
    assert _status(tmp_path, _OTHER) == "unauthorized"
    # Earlier releases recognize only this directory as a restriction.
    assert (tmp_path / "cmtdata" / "generated-wallets").is_dir()


def test_running_taker_keeps_imported_commitments(tmp_path: Path) -> None:
    _generate(tmp_path)
    running = PoDLEManager(tmp_path, mnemonic=_GENERATED)
    confirm_commitment_history(tmp_path, mnemonic=_RECOVERED, history_json=_export(["cd"]))
    running.used_commitments.add("ab")
    running._save()
    assert PoDLEManager(tmp_path, mnemonic=_RECOVERED).used_commitments == {"ab", "cd"}


def test_unrestricted_history_stays_usable_by_every_wallet(tmp_path: Path) -> None:
    create_commitment_history(tmp_path)
    original = _history_path(tmp_path).read_bytes()
    confirm_commitment_history(tmp_path, mnemonic=_RECOVERED)
    assert _history_path(tmp_path).read_bytes() == original

    confirm_commitment_history(tmp_path, mnemonic=_RECOVERED, history_json=_export(["ab"]))
    assert PoDLEManager(tmp_path, mnemonic=_OTHER).used_commitments == {"ab"}


@pytest.mark.parametrize(
    "history_json",
    [
        "",
        "[]",
        '{"used": []}',
        '{"used": ["zz"], "external": {}}',
        '{"used": ["ab"], "used": [], "external": {}}',
        "[" * 200_000,
    ],
)
def test_invalid_import_changes_nothing(tmp_path: Path, history_json: str) -> None:
    with pytest.raises(InvalidCommitmentImportError):
        confirm_commitment_history(tmp_path, mnemonic=_RECOVERED, history_json=history_json)
    assert _status(tmp_path) == "missing"


@pytest.mark.parametrize("alias", [_OUTPOINT, "AB" * 32 + ":00"])
def test_conflicting_external_commitment_is_refused(tmp_path: Path, alias: str) -> None:
    _generate(tmp_path)
    confirm_commitment_history(
        tmp_path, mnemonic=_GENERATED, history_json=_export(["ab"], _external("aa"))
    )
    before = _history_path(tmp_path).read_bytes()
    with pytest.raises(InvalidCommitmentImportError, match="conflicts"):
        confirm_commitment_history(
            tmp_path, mnemonic=_RECOVERED, history_json=_export(["cd"], _external("cc", alias))
        )
    assert _history_path(tmp_path).read_bytes() == before
    assert _status(tmp_path) == "unauthorized"


@pytest.mark.parametrize("history_json", [None, _export(["ab"])])
def test_damaged_history_is_never_replaced(tmp_path: Path, history_json: str | None) -> None:
    path = _history_path(tmp_path)
    path.parent.mkdir()
    path.write_bytes(b'{"used": [')
    with pytest.raises(CommitmentHistoryError, match="Could not load"):
        confirm_commitment_history(tmp_path, mnemonic=_RECOVERED, history_json=history_json)
    assert path.read_bytes() == b'{"used": ['
    assert _status(tmp_path) == "invalid"


@pytest.mark.parametrize("history_json", [None, _export(["ab"])])
def test_lost_history_of_an_authorized_wallet_is_never_restarted(
    tmp_path: Path, history_json: str | None
) -> None:
    _generate(tmp_path)
    _history_path(tmp_path).unlink()
    with pytest.raises(CommitmentHistoryError, match="previous commitment history"):
        confirm_commitment_history(tmp_path, mnemonic=_RECOVERED, history_json=history_json)
    assert _status(tmp_path, _GENERATED) == "missing"


def test_empty_initialization_cannot_restart_a_confirmed_wallet(tmp_path: Path) -> None:
    confirm_commitment_history(tmp_path, mnemonic=_RECOVERED, history_json=_export(["ab"]))
    _history_path(tmp_path).unlink()
    with pytest.raises(CommitmentHistoryError, match="already confirmed wallet"):
        initialize_commitment_history(tmp_path)
    assert _status(tmp_path) == "missing"


def test_leftover_backup_requires_an_import(tmp_path: Path) -> None:
    backup = tmp_path / "cmtdata" / "commitments.json.corrupt.1"
    backup.parent.mkdir()
    backup.write_bytes(b"evidence")
    with pytest.raises(CommitmentHistoryError, match="previous commitment history"):
        confirm_commitment_history(tmp_path, mnemonic=_RECOVERED)
    confirm_commitment_history(tmp_path, mnemonic=_RECOVERED, history_json=_export(["ab"]))
    assert _status(tmp_path) == "ready"
    assert backup.read_bytes() == b"evidence"


def test_maker_blacklist_does_not_block_confirmation(tmp_path: Path) -> None:
    (tmp_path / "cmtdata").mkdir()
    (tmp_path / "cmtdata" / "commitmentlist").write_text("ab\n")
    confirm_commitment_history(tmp_path, mnemonic=_RECOVERED)
    assert _status(tmp_path) == "ready"


@pytest.mark.parametrize("history_json", [None, _export(["ab"])])
@pytest.mark.parametrize("failing", ["atomic_write_sensitive_file", "record_wallet_confirmation"])
def test_interrupted_confirmation_grants_nothing_and_can_be_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str, history_json: str | None
) -> None:
    def fail(*_args: object) -> None:
        raise OSError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr(f"taker.podle_manager.{failing}", fail)
        with pytest.raises(CommitmentHistoryError, match="Could not save"):
            confirm_commitment_history(tmp_path, mnemonic=_RECOVERED, history_json=history_json)
    assert _status(tmp_path) != "ready"
    confirm_commitment_history(tmp_path, mnemonic=_RECOVERED, history_json=history_json)
    assert _status(tmp_path) == "ready"
