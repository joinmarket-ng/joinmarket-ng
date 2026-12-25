"""Tests for the spend-bond CLI command."""

from __future__ import annotations

import base64
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from jmcore.bitcoin import TxInput, TxOutput, get_txid, serialize_transaction
from typer.testing import CliRunner

from jmwallet.cli import app
from jmwallet.wallet.bond_registry import (
    BondRegistry,
    FidelityBondInfo,
    save_registry,
)

runner = CliRunner()

# Deterministic test data -- uses a valid compressed pubkey so btc_script works
TEST_PUBKEY_HEX = "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
# Locktime in the past so the bond is spendable
TEST_LOCKTIME = 1672531200  # 2023-01-01 00:00:00 UTC
TEST_NETWORK = "regtest"


def _write_funding_transaction(data_dir: Path, witness_script: bytes) -> str:
    from jmcore.bitcoin import script_to_p2wsh_scriptpubkey

    raw = serialize_transaction(
        2,
        [TxInput.from_hex("aa" * 32, 0)],
        [TxOutput(100_000, script_to_p2wsh_scriptpubkey(witness_script))],
        0,
    )
    (data_dir / "funding.hex").write_text(raw.hex())
    return get_txid(raw.hex())


def _create_funded_bond(
    data_dir: Path,
    *,
    path: str = "external",
    signer_master_fingerprint: str | None = None,
) -> str:
    """Create a funded bond in the registry and return its address."""
    from jmcore.btc_script import mk_freeze_script

    from jmwallet.wallet.address import script_to_p2wsh_address

    witness_script = mk_freeze_script(TEST_PUBKEY_HEX, TEST_LOCKTIME)
    address = script_to_p2wsh_address(witness_script, TEST_NETWORK)

    bond = FidelityBondInfo(
        address=address,
        locktime=TEST_LOCKTIME,
        locktime_human="2023-01-01 00:00:00",
        index=0,
        path=path,
        pubkey=TEST_PUBKEY_HEX,
        witness_script_hex=witness_script.hex(),
        network=TEST_NETWORK,
        created_at="2025-01-01T00:00:00",
        txid=_write_funding_transaction(data_dir, witness_script),
        vout=0,
        value=100_000,
        confirmations=1000,
        signer_master_fingerprint=signer_master_fingerprint,
    )

    registry = BondRegistry(bonds=[bond])
    save_registry(registry, data_dir, "deadbeef")
    return address


def _create_unfunded_bond(data_dir: Path) -> str:
    """Create an unfunded bond in the registry and return its address."""
    from jmcore.btc_script import mk_freeze_script

    from jmwallet.wallet.address import script_to_p2wsh_address

    witness_script = mk_freeze_script(TEST_PUBKEY_HEX, TEST_LOCKTIME)
    address = script_to_p2wsh_address(witness_script, TEST_NETWORK)

    bond = FidelityBondInfo(
        address=address,
        locktime=TEST_LOCKTIME,
        locktime_human="2023-01-01 00:00:00",
        index=0,
        path="external",
        pubkey=TEST_PUBKEY_HEX,
        witness_script_hex=witness_script.hex(),
        network=TEST_NETWORK,
        created_at="2025-01-01T00:00:00",
        # No UTXO info -> unfunded
    )

    registry = BondRegistry(bonds=[bond])
    save_registry(registry, data_dir, "deadbeef")
    return address


# A valid regtest P2WPKH destination address (derived from 2*G on secp256k1)
DEST_ADDRESS = "bcrt1qq6hag67dl53wl99vzg42z8eyzfz2xlkvwk6f7m"


@pytest.mark.parametrize("source", ["file", "fetch", "missing", "malformed", "wrong-parent"])
def test_export_authenticates_funding_without_implicit_network_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    from jmwallet.wallet.psbt import parse_psbt

    address = _create_funded_bond(tmp_path)
    funding_file = tmp_path / "funding.hex"
    parent = bytes.fromhex(funding_file.read_text())
    backend = SimpleNamespace(
        get_transaction=AsyncMock(return_value=SimpleNamespace(raw=parent.hex())),
        close=AsyncMock(),
    )
    factory = Mock(return_value=backend)
    monkeypatch.setattr("jmcore.cli_common.create_backend", factory)
    args = [
        "spend-bond",
        address,
        DEST_ADDRESS,
        "--data-dir",
        str(tmp_path),
        "--wallet-fingerprint",
        "deadbeef",
    ]
    if source == "fetch":
        args.append("--fetch-funding-tx")
    elif source != "missing":
        args += ["--funding-tx-file", str(funding_file)]
        if source == "malformed":
            funding_file.write_text("not transaction hex")
        elif source == "wrong-parent":
            funding_file.write_text((parent[:-4] + b"\x01\x00\x00\x00").hex())
    result = runner.invoke(app, args)
    if source in ("file", "fetch"):
        assert result.exit_code == 0, result.output
        exported = _extract_psbt_from_output(result.stdout.splitlines())
        assert exported is not None
        parsed = parse_psbt(base64.b64decode(exported))
        assert next(r.value for r in parsed.input_maps[0].records if r.key == b"\x00") == parent
        assert parsed.transaction.inputs[0].txid == get_txid(parent.hex())
    else:
        assert result.exit_code == 1, result.output
        assert _extract_psbt_from_output(result.stdout.splitlines()) is None
    if source == "fetch":
        factory.assert_called_once()
        backend.get_transaction.assert_awaited_once_with(get_txid(parent.hex()))
        backend.close.assert_awaited_once()
    else:
        factory.assert_not_called()


class TestSpendBondCommand:
    """Tests for the spend-bond CLI command."""

    @pytest.mark.parametrize("network", ["mainnet", "testnet"])
    def test_destination_on_another_network_is_refused(self, tmp_path: Path, network: str) -> None:
        from bitcointx import ChainParams
        from bitcointx.core.script import CScript
        from bitcointx.wallet import CCoinAddress
        from jmcore.bitcoin import address_to_scriptpubkey

        address = _create_funded_bond(tmp_path)
        chain = {"mainnet": "bitcoin", "testnet": "bitcoin/testnet"}[network]
        with ChainParams(chain):
            destination = str(
                CCoinAddress.from_scriptPubKey(CScript(address_to_scriptpubkey(DEST_ADDRESS)))
            )

        result = runner.invoke(
            app,
            [
                "spend-bond",
                address,
                destination,
                "--data-dir",
                str(tmp_path),
                "--wallet-fingerprint",
                "deadbeef",
                "--funding-tx-file",
                str(tmp_path / "funding.hex"),
            ],
        )

        assert result.exit_code == 1
        assert _extract_psbt_from_output(result.stdout.splitlines()) is None

    def test_basic_psbt_generation(self) -> None:
        """spend-bond should produce a valid PSBT in base64."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--funding-tx-file",
                    str(data_dir / "funding.hex"),
                    "--fee-rate",
                    "1.0",
                ],
            )
            assert result.exit_code == 0, f"Command failed: {result.stdout}"
            assert "SPEND BOND PSBT" in result.stdout
            assert "PSBT (base64)" in result.stdout

            # Extract the base64 PSBT from output
            lines = result.stdout.split("\n")
            psbt_b64 = _extract_psbt_from_output(lines)
            assert psbt_b64 is not None, "Could not find PSBT in output"

            # Verify it's valid base64 that starts with PSBT magic
            psbt_bytes = base64.b64decode(psbt_b64)
            assert psbt_bytes[:5] == b"psbt\xff"

    def test_output_file(self) -> None:
        """spend-bond --output should save PSBT to a file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)
            output_file = data_dir / "spend.psbt"

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--funding-tx-file",
                    str(data_dir / "funding.hex"),
                    "--output",
                    str(output_file),
                ],
            )
            assert result.exit_code == 0, f"Command failed: {result.stdout}"
            assert output_file.exists()

            # File should contain valid base64 PSBT
            psbt_b64 = output_file.read_text().strip()
            psbt_bytes = base64.b64decode(psbt_b64)
            assert psbt_bytes[:5] == b"psbt\xff"

    def test_bond_not_found(self) -> None:
        """spend-bond should fail gracefully when bond address is unknown."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            # Don't create any bonds

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    "bcrt1qfake_address_that_does_not_exist",
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                ],
            )
            assert result.exit_code != 0

    def test_bond_not_funded(self) -> None:
        """spend-bond should fail when bond has no UTXO info."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_unfunded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                ],
            )
            assert result.exit_code != 0

    def test_test_unfunded_mode_allows_psbt_generation(self) -> None:
        """--test-unfunded should create a dry-run PSBT for unfunded bonds."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_unfunded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--test-unfunded",
                ],
            )

            assert result.exit_code == 0
            assert "MODE:             TEST-UNFUNDED" in result.stdout
            assert "synthetic UTXO" in result.stdout
            psbt_b64 = _extract_psbt_from_output(result.stdout.split("\n"))
            assert psbt_b64 is not None
            assert base64.b64decode(psbt_b64)[:5] == b"psbt\xff"

    def test_test_unfunded_requires_positive_value(self) -> None:
        """--test-utxo-value must be positive in --test-unfunded mode."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_unfunded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--test-unfunded",
                    "--test-utxo-value",
                    "0",
                ],
            )

            assert result.exit_code != 0

    def test_invalid_destination_address(self) -> None:
        """spend-bond should fail with an invalid destination."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    "not_a_valid_address",
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                ],
            )
            assert result.exit_code != 0

    def test_zero_fee_rate(self) -> None:
        """spend-bond should reject zero or negative fee rate."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--fee-rate",
                    "0",
                ],
            )
            assert result.exit_code != 0

    def test_fee_rate_above_safety_cap_rejected(self) -> None:
        """spend-bond applies the wallet max_fee_rate_sat_vb cap like send."""
        from jmwallet.wallet.bond_registry import load_registry

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)
            registry = load_registry(data_dir, "deadbeef")
            registry.bonds[0].value = 100_000_000
            save_registry(registry, data_dir, "deadbeef")

            for fee_rate in ("1500", "nan"):
                result = runner.invoke(
                    app,
                    [
                        "spend-bond",
                        address,
                        DEST_ADDRESS,
                        "--data-dir",
                        str(data_dir),
                        "--wallet-fingerprint",
                        "deadbeef",
                        "--fee-rate",
                        fee_rate,
                    ],
                )
                assert result.exit_code == 1, result.output
                assert _extract_psbt_from_output(result.stdout.split("\n")) is None

    def test_fee_deducted_from_value(self) -> None:
        """The send amount in the PSBT should be bond value minus fee."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--funding-tx-file",
                    str(data_dir / "funding.hex"),
                    "--fee-rate",
                    "10.0",
                ],
            )
            assert result.exit_code == 0, f"Command failed: {result.stdout}"

            # Extract PSBT and verify the output amount
            lines = result.stdout.split("\n")
            psbt_b64 = _extract_psbt_from_output(lines)
            assert psbt_b64 is not None

            psbt_bytes = base64.b64decode(psbt_b64)

            # Parse the unsigned tx from the PSBT to verify amounts
            from jmcore.bitcoin import decode_varint, parse_transaction

            # Skip magic (5), key-len (1), key-type (1)
            val_len, offset = decode_varint(psbt_bytes, 7)
            unsigned_tx_hex = psbt_bytes[offset : offset + val_len].hex()
            parsed = parse_transaction(unsigned_tx_hex)

            assert len(parsed.outputs) == 1
            # Bond value is 100,000 sats, fee at 10 sat/vB for ~112 vB ≈ 1120 sats
            # So output should be less than 100,000 but more than 97,000
            assert 97_000 < parsed.outputs[0].value < 100_000

    def test_future_locktime_warning(self) -> None:
        """spend-bond should warn (but still succeed) if locktime is in the future."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)

            from jmcore.btc_script import mk_freeze_script

            from jmwallet.wallet.address import script_to_p2wsh_address

            future_locktime = int(time.time()) + 86400 * 365  # 1 year from now
            witness_script = mk_freeze_script(TEST_PUBKEY_HEX, future_locktime)
            address = script_to_p2wsh_address(witness_script, TEST_NETWORK)

            bond = FidelityBondInfo(
                address=address,
                locktime=future_locktime,
                locktime_human="2027-01-01 00:00:00",
                index=0,
                path="external",
                pubkey=TEST_PUBKEY_HEX,
                witness_script_hex=witness_script.hex(),
                network=TEST_NETWORK,
                created_at="2025-01-01T00:00:00",
                txid=_write_funding_transaction(data_dir, witness_script),
                vout=0,
                value=100_000,
                confirmations=100,
            )
            registry = BondRegistry(bonds=[bond])
            save_registry(registry, data_dir, "deadbeef")

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--funding-tx-file",
                    str(data_dir / "funding.hex"),
                ],
            )
            # Should still succeed (creates the PSBT even if locktime not expired)
            assert result.exit_code == 0
            assert "PSBT (base64)" in result.stdout
            # Should show a warning about broadcasting
            assert "NOT expired" in result.stdout or "not expired" in result.stdout.lower()

    def test_psbt_contains_correct_locktime(self) -> None:
        """The unsigned tx in the PSBT must set nLockTime to the bond locktime."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--funding-tx-file",
                    str(data_dir / "funding.hex"),
                ],
            )
            assert result.exit_code == 0

            lines = result.stdout.split("\n")
            psbt_b64 = _extract_psbt_from_output(lines)
            assert psbt_b64 is not None

            psbt_bytes = base64.b64decode(psbt_b64)

            from jmcore.bitcoin import decode_varint, parse_transaction

            val_len, offset = decode_varint(psbt_bytes, 7)
            unsigned_tx_hex = psbt_bytes[offset : offset + val_len].hex()
            parsed = parse_transaction(unsigned_tx_hex)

            assert parsed.locktime == TEST_LOCKTIME

    def test_psbt_input_sequence(self) -> None:
        """Input sequence must be 0xFFFFFFFE to enable nLockTime."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--funding-tx-file",
                    str(data_dir / "funding.hex"),
                ],
            )
            assert result.exit_code == 0

            lines = result.stdout.split("\n")
            psbt_b64 = _extract_psbt_from_output(lines)
            assert psbt_b64 is not None
            psbt_bytes = base64.b64decode(psbt_b64)

            from jmcore.bitcoin import decode_varint, parse_transaction

            val_len, offset = decode_varint(psbt_bytes, 7)
            unsigned_tx_hex = psbt_bytes[offset : offset + val_len].hex()
            parsed = parse_transaction(unsigned_tx_hex)

            assert parsed.inputs[0].sequence == 0xFFFFFFFE


class TestSpendBondBIP32Derivation:
    """Tests for BIP32 derivation info in the spend-bond PSBT."""

    def test_bip32_derivation_included_in_psbt(self) -> None:
        """PSBT should contain BIP32 derivation when fingerprint and path provided."""
        import struct

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)
            fingerprint = "aabbccdd"
            deriv_path = "m/84'/0'/0'/0/0"

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--funding-tx-file",
                    str(data_dir / "funding.hex"),
                    "--master-fingerprint",
                    fingerprint,
                    "--derivation-path",
                    deriv_path,
                ],
            )

            assert result.exit_code == 0

            # BIP32 derivation should be in the PSBT binary data
            lines = result.stdout.split("\n")
            psbt_b64 = _extract_psbt_from_output(lines)
            assert psbt_b64 is not None
            psbt_bytes = base64.b64decode(psbt_b64)

            # Verify the fingerprint is in the PSBT
            fp_bytes = bytes.fromhex(fingerprint)
            assert fp_bytes in psbt_bytes

            # Verify the derivation path indices are present
            # m/84'/0'/0'/0/0 -> [84|0x80000000, 0|0x80000000, 0|0x80000000, 0, 0]
            path_bytes = b"".join(
                struct.pack("<I", idx)
                for idx in [
                    84 | 0x80000000,
                    0 | 0x80000000,
                    0 | 0x80000000,
                    0,
                    0,
                ]
            )
            assert fp_bytes + path_bytes in psbt_bytes

    def test_imported_signer_metadata_defaults_bip32_derivation(self) -> None:
        """Imported registrations provide origin metadata without CLI flags."""
        import struct

        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(
                data_dir,
                path="m/84'/0'/0'/2/240",
                signer_master_fingerprint="73c5da0a",
            )

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--funding-tx-file",
                    str(data_dir / "funding.hex"),
                ],
            )

            assert result.exit_code == 0, result.stdout
            psbt_b64 = _extract_psbt_from_output(result.stdout.split("\n"))
            assert psbt_b64 is not None
            psbt_bytes = base64.b64decode(psbt_b64)
            path_bytes = b"".join(
                struct.pack("<I", index)
                for index in [
                    84 | 0x80000000,
                    0 | 0x80000000,
                    0 | 0x80000000,
                    2,
                    240,
                ]
            )
            assert bytes.fromhex("73c5da0a") + path_bytes in psbt_bytes

    def test_imported_metadata_does_not_complete_a_partial_explicit_pair(self) -> None:
        """An explicit origin option still requires its explicit counterpart."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(
                data_dir,
                path="m/84'/0'/0'/2/240",
                signer_master_fingerprint="73c5da0a",
            )

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--master-fingerprint",
                    "aabbccdd",
                ],
            )

            assert result.exit_code != 0

    def test_fingerprint_only_fails(self) -> None:
        """Providing --master-fingerprint without --derivation-path should fail."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--master-fingerprint",
                    "aabbccdd",
                ],
            )

            assert result.exit_code != 0

    def test_path_only_fails(self) -> None:
        """Providing --derivation-path without --master-fingerprint should fail."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--derivation-path",
                    "m/84'/0'/0'/0/0",
                ],
            )

            assert result.exit_code != 0

    def test_invalid_fingerprint_hex(self) -> None:
        """Invalid hex for master fingerprint should fail."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--master-fingerprint",
                    "not-hex",
                    "--derivation-path",
                    "m/84'/0'/0'/0/0",
                ],
            )

            assert result.exit_code != 0

    def test_invalid_fingerprint_length(self) -> None:
        """Fingerprint with wrong byte count should fail."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--master-fingerprint",
                    "aabb",  # Only 2 bytes, need 4
                    "--derivation-path",
                    "m/84'/0'/0'/0/0",
                ],
            )

            assert result.exit_code != 0

    def test_invalid_derivation_path(self) -> None:
        """Invalid derivation path should fail."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--master-fingerprint",
                    "aabbccdd",
                    "--derivation-path",
                    "m/84'/abc/0'",
                ],
            )

            assert result.exit_code != 0

    def test_hwi_limitation_shown_with_derivation(self) -> None:
        """When BIP32 derivation is provided, HW limitation warning should be shown."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--funding-tx-file",
                    str(data_dir / "funding.hex"),
                    "--master-fingerprint",
                    "aabbccdd",
                    "--derivation-path",
                    "m/84'/0'/0'/0/0",
                ],
            )

            assert result.exit_code == 0
            assert "hardware wallets" in result.stdout
            assert "CANNOT sign" in result.stdout
            assert "sign_bond_mnemonic.py" in result.stdout
            assert "Sparrow Wallet" in result.stdout
            # Ledger support depends on the Bitcoin app version (issue #552).
            assert "legacy Bitcoin app" in result.stdout

    def test_no_derivation_shows_hint(self) -> None:
        """Without BIP32 derivation, output should hint to use the flags."""
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)
            address = _create_funded_bond(data_dir)

            result = runner.invoke(
                app,
                [
                    "spend-bond",
                    address,
                    DEST_ADDRESS,
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    "deadbeef",
                    "--funding-tx-file",
                    str(data_dir / "funding.hex"),
                ],
            )

            assert result.exit_code == 0
            assert "--derivation-path" in result.stdout
            assert "sign_bond_mnemonic.py" in result.stdout


class TestDeviceCompatibilityDocVector:
    """The hardware wallet compatibility test vector published in the docs.

    docs/fidelity-bond-operations.md ("Testing device compatibility with the public
    test mnemonic") publishes a deterministic unsigned bond spend PSBT built
    from the public BIP39 test mnemonic. This test regenerates the PSBT with
    the exact documented CLI flow and asserts the docs stay accurate.
    """

    DOCS_PATH = Path(__file__).resolve().parents[2] / "docs" / "fidelity-bond-operations.md"
    SECTION_MARKER = "Testing device compatibility with the public test mnemonic"

    # Values documented in the vector (abandon x11 + about, m/84'/0'/0'/0/0)
    PUBKEY = "0330d54fd0dd420a6e5f8d3624f5f3482cae350f79d5f0753bf5beef9c2d91af3c"
    MASTER_FINGERPRINT = "73c5da0a"
    LOCKTIME = 1769904000  # 2026-02-01 00:00 UTC
    BOND_ADDRESS = "bc1qrd0yehles4ppg66tl823yylw654ksfftsy9y79d2uqk59jtlqjhqd7zpam"
    DESTINATION = "bc1qcr8te4kr609gcawutmrza0j4xv80jy8z306fyu"

    def _docs_section(self) -> str:
        text = self.DOCS_PATH.read_text()
        assert self.SECTION_MARKER in text, "compat test section missing from docs"
        return text.split(self.SECTION_MARKER, 1)[1]

    def _documented_psbt(self) -> str:
        import re

        match = re.search(r"^(cHNidP8[A-Za-z0-9+/=]+)$", self._docs_section(), re.M)
        assert match is not None, "unsigned test PSBT missing from docs section"
        return match.group(1)

    def test_docs_section_mentions_vector_values(self) -> None:
        section = self._docs_section()
        for value in (
            self.PUBKEY,
            self.MASTER_FINGERPRINT,
            str(self.LOCKTIME),
            self.BOND_ADDRESS,
            self.DESTINATION,
        ):
            assert value in section

    def test_documented_bond_address_matches_pubkey_and_locktime(self) -> None:
        from jmcore.btc_script import mk_freeze_script

        from jmwallet.wallet.address import script_to_p2wsh_address

        witness_script = mk_freeze_script(self.PUBKEY, self.LOCKTIME)
        assert script_to_p2wsh_address(witness_script, "mainnet") == self.BOND_ADDRESS

    def test_documented_psbt_regenerates_from_cli_flow(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            data_dir = Path(tmpdir)

            create_result = runner.invoke(
                app,
                [
                    "create-bond-address",
                    self.PUBKEY,
                    "--locktime-date",
                    "2026-02",
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    self.MASTER_FINGERPRINT,
                    "--allow-expired",
                ],
            )
            assert create_result.exit_code == 0, create_result.stdout
            assert self.BOND_ADDRESS in create_result.stdout

            output_file = data_dir / "unsigned-bond-test.psbt"
            spend_result = runner.invoke(
                app,
                [
                    "spend-bond",
                    self.BOND_ADDRESS,
                    self.DESTINATION,
                    "--fee-rate",
                    "1.0",
                    "--test-unfunded",
                    "--master-fingerprint",
                    self.MASTER_FINGERPRINT,
                    "--derivation-path",
                    "m/84'/0'/0'/0/0",
                    "--data-dir",
                    str(data_dir),
                    "--wallet-fingerprint",
                    self.MASTER_FINGERPRINT,
                    "--output",
                    str(output_file),
                ],
            )
            assert spend_result.exit_code == 0, spend_result.stdout

            generated = output_file.read_text().strip()
            assert generated == self._documented_psbt(), (
                "The unsigned test PSBT in docs/fidelity-bond-operations.md no longer "
                "matches the output of the documented CLI flow. Regenerate the "
                "documented vector or fix the regression."
            )
            # The intentionally minimal standalone signer accepts parent-bearing
            # exports without acquiring project dependencies or network access.
            monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "scripts"))
            from jmcore.bitcoin import parse_transaction
            from sign_bond_mnemonic import (
                derive_key_from_mnemonic,
                sign_bond_transaction,
            )
            from sign_bond_mnemonic import (
                parse_psbt as parse_standalone_psbt,
            )

            from jmwallet.wallet.signing import verify_p2wsh_signature

            parsed = parse_standalone_psbt(generated)
            private_key, pubkey = derive_key_from_mnemonic(
                "abandon " * 11 + "about", "m/84'/0'/0'/0/0"
            )
            signed = parse_transaction(
                sign_bond_transaction(
                    parsed["unsigned_tx_bytes"],
                    parsed["witness_script"],
                    parsed["witness_utxo_value"],
                    private_key,
                )
            )
            assert verify_p2wsh_signature(
                signed,
                0,
                parsed["witness_script"],
                parsed["witness_utxo_value"],
                signed.witnesses[0][0],
                pubkey,
            )


def _extract_psbt_from_output(lines: list[str]) -> str | None:
    """Extract the PSBT base64 string from CLI output.

    The PSBT is printed between two dashed separator lines:
        ----- ...
        <base64 PSBT>
        ----- ...
    """
    in_psbt_section = False
    for line in lines:
        stripped = line.strip()
        if "PSBT (base64)" in stripped:
            in_psbt_section = True
            continue
        if in_psbt_section:
            if stripped.startswith("---"):
                # Skip separator lines
                continue
            if stripped and not stripped.startswith("="):
                # This should be the PSBT base64
                return stripped
    return None
