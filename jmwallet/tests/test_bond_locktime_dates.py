"""Fidelity bond dates must not depend on the host's time zone.

Bonds unlock at midnight UTC on the 1st of a month. West of UTC that instant is
still the last day of the previous month, so a local date names the wrong month.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Iterator
from pathlib import Path

import click
import pytest
from typer.testing import CliRunner

from jmwallet.cli import app
from jmwallet.wallet.bond_registry import get_registry_path
from jmwallet.wallet.rows import fb_date_str

LOCKTIME_2099_01 = 4070908800
# The secp256k1 generator point, a well-known public key.
PUBKEY = "0279be667ef9dcbbac55a06295ce870b07029bfcdb2dce28d959f2815b16f81798"
DESTINATION = "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080"
FINGERPRINT = "aabbccdd"


@pytest.fixture(autouse=True)
def host_west_of_utc(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is not available on this platform")
    with monkeypatch.context() as patched:
        patched.setenv("TZ", "America/New_York")
        time.tzset()
        yield
    time.tzset()


def _run(tmp_path: Path, *args: str) -> str:
    result = CliRunner().invoke(
        app, [*args, "--data-dir", str(tmp_path), "--wallet-fingerprint", FINGERPRINT]
    )
    output = click.unstyle(result.output)
    assert result.exit_code == 0, output
    return output


def test_bond_commands_show_the_utc_locktime(tmp_path: Path) -> None:
    created = _run(
        tmp_path, "create-bond-address", PUBKEY, "--locktime-date", "2099-01", "-n", "regtest"
    )
    assert f"{LOCKTIME_2099_01} (2099-01-01 UTC)" in created

    registry_path = get_registry_path(tmp_path, FINGERPRINT)
    registry = json.loads(registry_path.read_text())
    bond = registry["bonds"][0]
    assert bond["locktime_human"] == "2099-01-01 00:00:00"

    # Registries written by older versions may hold the local date.
    bond["locktime_human"] = "2098-12-31 19:00:00"
    registry_path.write_text(json.dumps(registry))

    spent = _run(tmp_path, "spend-bond", bond["address"], DESTINATION, "--test-unfunded")
    assert f"{LOCKTIME_2099_01} (2099-01-01)" in spent
    assert re.search(r"broadcasting will fail until\s+2099-01-01 00:00:00 UTC", spent)

    outputs = [created, spent, _run(tmp_path, "list-bonds")]
    outputs.append(_run(tmp_path, "registry-show", bond["address"]))
    for output in outputs:
        assert "2099-01-01" in output
        assert "2098-12-31" not in output


def test_fb_date_str_uses_utc() -> None:
    assert fb_date_str(LOCKTIME_2099_01) == "99-01-01"
