"""Flatpak bundle header policy (scripts/flatpak-bundle-commit.py).

Release manifests attest the OSTree commit a bundle installs, not the bundle
bytes, so the helper must reject header fields outside that commit that change
what `flatpak install` does. The fixtures are tiny real bundles of a one-file
app made with `flatpak build-bundle` (clean, --repo-url, --runtime-repo,
--gpg-keys, another app ID), plus GLib-built variants of the clean one with a
duplicate ref, an unknown key, a header metadata that differs from the commit,
and a target checksum that does not match the embedded commit.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from functools import cache
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HELPER = REPO_ROOT / "scripts" / "flatpak-bundle-commit.py"
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "flatpak_bundles"
CLEAN_COMMIT = "5c1216656709e3a35fb98be9b7d73d3f90b1c0723bd529ed1dd9c5b2a65f4358"


@cache
def _python_with_gi() -> str | None:
    for candidate in (sys.executable, shutil.which("python3"), "/usr/bin/python3"):
        if candidate and Path(candidate).exists():
            probe = subprocess.run(
                [candidate, "-c", "import gi; gi.require_version('GLib', '2.0')"],
                capture_output=True,
                check=False,
            )
            if probe.returncode == 0:
                return candidate
    return None


def _run_helper(bundle: Path) -> subprocess.CompletedProcess[str]:
    python = _python_with_gi()
    if python is None:
        pytest.skip("needs python3 with PyGObject (python3-gi)")
    return subprocess.run(
        [python, str(HELPER), str(bundle)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_clean_bundle_prints_its_commit() -> None:
    result = _run_helper(FIXTURES / "clean.flatpak")

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{CLEAN_COMMIT}\n"


@pytest.mark.parametrize(
    ("fixture", "reason"),
    [
        ("origin.flatpak", "unexpected header key 'origin'"),
        ("runtime-repo.flatpak", "unexpected header key 'runtime-repo'"),
        ("gpg-keys.flatpak", "unexpected header key 'gpg-keys'"),
        ("other-app.flatpak", "unexpected header value for 'ref'"),
        ("duplicate-ref.flatpak", "duplicate header key 'ref'"),
        ("unknown-key.flatpak", "unexpected header key 'xa.extra'"),
        ("metadata-mismatch.flatpak", "unexpected header value for 'metadata'"),
        ("wrong-target.flatpak", "embedded commit does not match the target commit"),
    ],
)
def test_rejects_headers_outside_policy(fixture: str, reason: str) -> None:
    result = _run_helper(FIXTURES / fixture)

    assert result.returncode == 1
    assert result.stdout == ""
    assert reason in result.stderr


def test_rejects_truncated_bundle(tmp_path: Path) -> None:
    truncated = tmp_path / "truncated.flatpak"
    truncated.write_bytes((FIXTURES / "clean.flatpak").read_bytes()[:-200])

    result = _run_helper(truncated)

    assert result.returncode == 1
    assert result.stdout == ""


def test_reports_missing_pygobject(tmp_path: Path) -> None:
    shadow = tmp_path / "gi"
    shadow.mkdir()
    (shadow / "__init__.py").write_text("raise ImportError('no gi here')\n")

    result = subprocess.run(
        [sys.executable, str(HELPER), str(FIXTURES / "clean.flatpak")],
        capture_output=True,
        text=True,
        check=False,
        env={"PYTHONPATH": str(tmp_path)},
    )

    assert result.returncode == 3
    assert "PyGObject" in result.stderr
