from __future__ import annotations

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
S6_ROOT = REPO_ROOT / "jmwalletd" / "rootfs" / "etc" / "s6-overlay"


def test_oneshot_up_files_are_execline() -> None:
    """s6-rc parses a oneshot's `up` as execline and ignores any shebang: a shell
    script there is reduced to an `echo` of its own source and returns at once."""
    up_files = sorted(S6_ROOT.glob("s6-rc.d/*/up"))
    assert up_files

    for up in up_files:
        lines = [line for line in up.read_text().splitlines() if line.strip()]
        assert not lines[0].startswith("#!"), f"{up} is a script, not execline"
        assert len(lines) == 1, f"{up}: call a script from /etc/s6-overlay/scripts"

        script = S6_ROOT / Path(lines[0].split()[0]).relative_to("/etc/s6-overlay")
        assert script.is_file(), f"{up} calls missing {script}"
        assert os.access(script, os.X_OK), f"{script} is not executable"
