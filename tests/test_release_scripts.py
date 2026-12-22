from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
TEST_FINGERPRINT = "111122223333444455556666777788889999AAAA"
LAYER_DIGEST = "sha256:" + "a" * 64
CONFIG_DIGEST = "sha256:" + "c" * 64


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def image_index(
    layer: str = LAYER_DIGEST, config: str = CONFIG_DIGEST
) -> tuple[str, str]:
    """Raw index and platform manifest of a published linux/amd64 image."""
    platform = json.dumps({"config": {"digest": config}, "layers": [{"digest": layer}]})
    index = json.dumps(
        {
            "manifests": [
                {
                    "digest": f"sha256:{sha256_hex(platform)}",
                    "platform": {"os": "linux", "architecture": "amd64"},
                }
            ]
        }
    )
    return index, platform


def publish_image(registry: Path, index: str, platform: str) -> None:
    """Serve an image by digest and under the version tag from the docker mock."""
    registry.mkdir(exist_ok=True)
    for content in (index, platform):
        (registry / sha256_hex(content)).write_text(content)
    (registry / "tag").write_text(index)


def image_sections(
    layer: str = LAYER_DIGEST, config: str | None = CONFIG_DIGEST
) -> str:
    sections = f"\n### example-amd64-layers\n{layer}\n"
    if config is not None:
        sections += f"\n### example-amd64-config\n{config}\n"
    return sections


def write_executable(path: Path, content: str) -> None:
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


def make_env(bin_dir: Path) -> dict[str, str]:
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    return env


def run_git(repo_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        text=True,
        capture_output=True,
        check=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )


# Signs by writing empty signature files and accepts every verification.
FAKE_SIGNING_GPG = textwrap.dedent(
    """#!/usr/bin/env bash
set -euo pipefail
if [[ "${1:-}" == "--fingerprint" ]]; then
    cat <<'EOF'
pub   ed25519 2026-01-01 [SC]
      1111 2222 3333 4444 5555  6666 7777 8888 9999 AAAA
EOF
    exit 0
fi
if [[ "${1:-}" == "--list-secret-keys" ]]; then
    exit 0
fi
if [[ "${1:-}" == "--local-user" ]]; then
    output=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --output)
                output="$2"
                shift 2
                ;;
            *)
                shift
                ;;
        esac
    done
    : > "$output"
    exit 0
fi
if [[ "${1:-}" == "--verify" ]]; then
    exit 0
fi
exit 0
"""
)


def test_sign_release_rejects_local_manifest_from_different_commit(
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "repo"
    scripts_dir = repo_dir / "scripts"
    signatures_dir = repo_dir / "signatures"
    bin_dir = tmp_path / "bin"

    scripts_dir.mkdir(parents=True)
    signatures_dir.mkdir(parents=True)
    bin_dir.mkdir()

    (signatures_dir / "trusted-keys.txt").write_text(f"{TEST_FINGERPRINT} Test User\n")
    (scripts_dir / "sign-release.sh").write_text(
        (SCRIPTS_DIR / "sign-release.sh").read_text()
    )

    write_executable(bin_dir / "gpg", FAKE_SIGNING_GPG)
    write_executable(bin_dir / "jq", "#!/usr/bin/env bash\nexit 0\n")

    run_git(repo_dir, "init")
    (repo_dir / "README.md").write_text("first\n")
    run_git(repo_dir, "add", "README.md")
    run_git(repo_dir, "commit", "-m", "test: first commit")
    old_commit = run_git(repo_dir, "rev-parse", "HEAD").stdout.strip()

    (repo_dir / "README.md").write_text("second\n")
    run_git(repo_dir, "commit", "-am", "test: second commit")
    expected_commit = run_git(repo_dir, "rev-parse", "HEAD").stdout.strip()
    run_git(repo_dir, "tag", "1.2.3")

    manifest_path = repo_dir / "release-manifest-1.2.3.txt"
    manifest_path.write_text(
        textwrap.dedent(
            f"""# JoinMarket NG Release Manifest
## Git Commit
commit: {old_commit}
source_date_epoch: 1234567890
"""
        )
    )

    result = subprocess.run(
        [
            "bash",
            str(scripts_dir / "sign-release.sh"),
            "1.2.3",
            "--manifest",
            str(manifest_path),
            "--key",
            "TESTKEY",
            "--no-reproduce",
            "--no-push",
        ],
        cwd=repo_dir,
        text=True,
        capture_output=True,
        env=make_env(bin_dir),
        check=False,
    )

    assert result.returncode != 0
    assert "Local manifest commit does not match tag 1.2.3." in result.stdout
    assert old_commit in result.stdout
    assert expected_commit in result.stdout


@pytest.mark.parametrize(
    ("machine", "attested", "signed", "message"),
    [
        ("x86_64", "cd" * 32, True, "Flatpak reproduced successfully!"),
        ("x86_64", "ef" * 32, False, "Flatpak commit mismatch!"),
        ("aarch64", "ef" * 32, True, "Flatpak NOT reproduced"),
    ],
)
def test_sign_release_reproduce_checks_flatpak_commit(
    tmp_path: Path, machine: str, attested: str, signed: bool, message: str
) -> None:
    repo_dir = tmp_path / "repo"
    bin_dir = tmp_path / "bin"
    (repo_dir / "signatures").mkdir(parents=True)
    bin_dir.mkdir()
    (repo_dir / "signatures" / "trusted-keys.txt").write_text(
        f"{TEST_FINGERPRINT} Test User\n"
    )
    (repo_dir / "scripts").mkdir()
    write_executable(
        repo_dir / "scripts" / "sign-release.sh",
        (SCRIPTS_DIR / "sign-release.sh").read_text(),
    )
    write_executable(repo_dir / "scripts" / "build-flatpak.sh", STUB_BUILD_FLATPAK)
    (repo_dir / "install.sh").write_text("#!/bin/sh\n")
    write_executable(bin_dir / "gpg", FAKE_SIGNING_GPG)
    _write_fake_oci_docker(bin_dir, tmp_path / "docker-calls.log")
    write_executable(bin_dir / "uname", f"#!/usr/bin/env bash\necho {machine}\n")
    run_git(repo_dir, "init")
    run_git(repo_dir, "add", ".")
    run_git(repo_dir, "commit", "-m", "test: release")
    run_git(repo_dir, "tag", "1.2.3")
    commit = run_git(repo_dir, "rev-parse", "HEAD").stdout.strip()
    manifest_path = tmp_path / "release-manifest-1.2.3.txt"
    manifest_path.write_text(
        f"# JoinMarket NG Release Manifest\n# Version: 1.2.3\n## Git Commit\n"
        f"commit: {commit}\nsource_date_epoch: 1234567890\n\n"
        f"## Flatpak\nflatpak-x86_64-commit: {attested}\n"
    )

    result = subprocess.run(
        [
            "bash",
            str(repo_dir / "scripts" / "sign-release.sh"),
            "1.2.3",
            "--manifest",
            str(manifest_path),
            "--key",
            "TESTKEY",
            "--reproduce",
            "--no-push",
        ],
        cwd=repo_dir,
        text=True,
        capture_output=True,
        env=make_env(bin_dir),
        check=False,
    )

    assert message in result.stdout, result.stdout + result.stderr
    signature = repo_dir / "signatures" / "1.2.3" / f"{TEST_FINGERPRINT}.sig"
    assert (result.returncode == 0) is signed, result.stdout + result.stderr
    assert signature.exists() is signed


def test_verify_release_reports_manifest_commit_mismatch_for_local_signature(
    tmp_path: Path,
) -> None:
    repo_dir = tmp_path / "repo"
    scripts_dir = repo_dir / "scripts"
    signatures_dir = repo_dir / "signatures" / "1.2.3"
    bin_dir = tmp_path / "bin"

    scripts_dir.mkdir(parents=True)
    signatures_dir.mkdir(parents=True)
    bin_dir.mkdir()

    (repo_dir / "signatures" / "trusted-keys.txt").parent.mkdir(
        parents=True, exist_ok=True
    )
    (repo_dir / "signatures" / "trusted-keys.txt").write_text(
        f"{TEST_FINGERPRINT} Test User\n"
    )
    (scripts_dir / "verify-release.sh").write_text(
        (SCRIPTS_DIR / "verify-release.sh").read_text()
    )

    local_commit = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    ci_commit = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    local_manifest = signatures_dir / f"{TEST_FINGERPRINT}-manifest.txt"
    local_manifest.write_text(
        textwrap.dedent(
            f"""# JoinMarket NG Release Manifest
## Git Commit
commit: {local_commit}
source_date_epoch: 1234567890

## Per-Platform Layer Digests (for reproducibility verification)

### maker-amd64-layers
sha256:deadbeef
"""
        )
    )
    (signatures_dir / f"{TEST_FINGERPRINT}.sig").write_text("signature\n")
    (signatures_dir / f"{TEST_FINGERPRINT}.install.sh.sig").write_text(
        "installer signature\n"
    )

    raw_manifest = "raw-manifest\n"
    manifest_contents = textwrap.dedent(
        f"""# JoinMarket NG Release Manifest
## Git Commit
commit: {ci_commit}
source_date_epoch: 1234567890

## Docker Images
example-manifest: sha256:{hashlib.sha256(raw_manifest.encode()).hexdigest()}
"""
    )

    write_executable(
        bin_dir / "curl",
        textwrap.dedent(
            f"""#!/usr/bin/env bash
set -euo pipefail
output=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        -o)
            output="$2"
            shift 2
            ;;
        *)
            shift
            ;;
    esac
done
cat <<'EOF' > "$output"
{manifest_contents}EOF
"""
        ),
    )
    write_executable(
        bin_dir / "gpg",
        textwrap.dedent(
            f"""#!/usr/bin/env bash
set -euo pipefail
if [[ "${{1:-}}" == "--keyserver" ]]; then
    exit 0
fi
if [[ "${{@: -3:1}}" == "--verify" ]]; then
    manifest="${{@: -1}}"
    case "$manifest" in
        *release-manifest-1.2.3.txt)
            exit 1
            ;;
        *{TEST_FINGERPRINT}-manifest.txt)
            echo '[GNUPG:] VALIDSIG {TEST_FINGERPRINT} 2026-01-01 0 0 4 0 22 8 00'
            exit 0
            ;;
        *)
            exit 1
            ;;
    esac
fi
exit 0
"""
        ),
    )
    write_executable(
        bin_dir / "docker",
        textwrap.dedent(
            f"""#!/usr/bin/env bash
set -euo pipefail
if [[ "$1" == "buildx" && "$2" == "imagetools" && "$3" == "inspect" ]]; then
    printf '%s' {raw_manifest!r}
    exit 0
fi
exit 1
"""
        ),
    )
    write_executable(bin_dir / "jq", "#!/usr/bin/env bash\nexit 0\n")

    result = subprocess.run(
        ["bash", str(scripts_dir / "verify-release.sh"), "1.2.3"],
        cwd=repo_dir,
        text=True,
        capture_output=True,
        env=make_env(bin_dir),
        check=False,
    )

    assert result.returncode != 0
    assert "Manifest commit mismatch!" in result.stdout
    assert local_commit in result.stdout
    assert ci_commit in result.stdout
    assert "Insufficient valid signatures" in result.stdout
    assert (
        f"Verifying signature from {TEST_FINGERPRINT}.install.sh" not in result.stdout
    )


FLATPAK_COMMIT = "cd" * 32

# Stands in for scripts/build-flatpak.sh: records its arguments in
# scripts/build-flatpak.args, creates the bundle file and prints the commit.
STUB_BUILD_FLATPAK = f"""#!/usr/bin/env bash
printf '%s\\n' "$@" > "$(dirname "$0")/build-flatpak.args"
while [[ $# -gt 0 ]]; do
    case "$1" in
        --output-dir) output_dir="$2"; shift 2 ;;
        --version) version="$2"; shift 2 ;;
        *) shift ;;
    esac
done
echo "building flatpak" >&2
touch "$output_dir/org.joinmarketng.JamNG-$version-x86_64.flatpak"
echo {FLATPAK_COMMIT}
"""


def _install_build_release(repo_dir: Path) -> None:
    scripts = repo_dir / "scripts"
    write_executable(
        scripts / "build-release.sh", (SCRIPTS_DIR / "build-release.sh").read_text()
    )
    write_executable(scripts / "build-flatpak.sh", STUB_BUILD_FLATPAK)


def _write_fake_oci_docker(bin_dir: Path, capture_log: Path) -> None:
    # Capture every docker invocation to a log file so we can assert on the
    # buildx args that would be passed for the real build.
    write_executable(
        bin_dir / "docker",
        textwrap.dedent(
            f"""#!/usr/bin/env bash
# Log all args (newline-separated to survive embedded spaces) and synthesize
# minimal OCI artifacts so build-release.sh's post-build extraction succeeds.
printf '%s\\n' "$@" >> {capture_log}
printf -- '---\\n' >> {capture_log}
case "$1" in
    buildx)
        case "${{2:-}}" in
            inspect)
                # Pretend a docker-container builder is already active.
                printf 'Driver: docker-container\\n'
                exit 0
                ;;
            build)
                # Find the --output dest=<path> and create a minimal OCI tar
                dest=""
                while [[ $# -gt 0 ]]; do
                    case "$1" in
                        --output)
                            # value form: type=oci,dest=/path,...
                            for kv in $(echo "$2" | tr ',' ' '); do
                                case "$kv" in
                                    dest=*) dest="${{kv#dest=}}" ;;
                                esac
                            done
                            shift 2
                            ;;
                        *)
                            shift
                            ;;
                    esac
                done
                tmpd=$(mktemp -d)
                mkdir -p "$tmpd/blobs/sha256"
                # Empty manifest with no layers; jq '.layers[].digest' yields nothing
                manifest_body='{{"config":{{"digest":"{CONFIG_DIGEST}"}},"layers":[]}}'
                manifest_digest=$(printf '%s' "$manifest_body" | sha256sum | cut -d' ' -f1)
                printf '%s' "$manifest_body" > "$tmpd/blobs/sha256/$manifest_digest"
                printf '{{"manifests":[{{"digest":"sha256:%s"}}]}}' "$manifest_digest" \\
                    > "$tmpd/index.json"
                tar -cf "$dest" -C "$tmpd" .
                exit 0
                ;;
        esac
        ;;
esac
exit 0
"""
        ),
    )


def test_build_release_passes_commit_and_ref_build_args(tmp_path: Path) -> None:
    """build-release.sh must propagate JOINMARKET_BUILD_COMMIT/REF to docker
    buildx so wheel metadata stamping in jmcore/setup.py matches CI builds.
    Without these args, /root/.local layer digests diverge between local and CI
    (see jmcore/setup.py:_resolve_commit which writes _build_info.py).
    """
    repo_dir = tmp_path / "repo"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    repo_dir.mkdir()
    (repo_dir / "scripts").mkdir()
    _install_build_release(repo_dir)

    # Minimal source tree expected by build-release.sh
    (repo_dir / "jmcore" / "src" / "jmcore").mkdir(parents=True)
    (repo_dir / "jmcore" / "src" / "jmcore" / "version.py").write_text(
        '__version__ = "9.9.9"\n'
    )
    capture_log = tmp_path / "docker-calls.log"
    _write_fake_oci_docker(bin_dir, capture_log)
    write_executable(bin_dir / "jq", '#!/usr/bin/env bash\nexec /usr/bin/jq "$@"\n')

    run_git(repo_dir, "init", "--initial-branch=main")
    (repo_dir / "README.md").write_text("hi\n")
    run_git(repo_dir, "add", ".")
    run_git(repo_dir, "commit", "-m", "init")
    expected_commit = run_git(repo_dir, "rev-parse", "HEAD").stdout.strip()
    run_git(repo_dir, "tag", "v9.9.9")

    result = subprocess.run(
        [
            "bash",
            str(repo_dir / "scripts" / "build-release.sh"),
            "9.9.9",
            "--jobs",
            "1",
        ],
        cwd=repo_dir,
        text=True,
        capture_output=True,
        env=make_env(bin_dir),
        check=False,
    )
    assert result.returncode == 0, (
        f"build-release.sh failed:\nstdout={result.stdout}\nstderr={result.stderr}"
    )

    log = capture_log.read_text()
    # The buildx build invocation must include both the commit (full HEAD sha)
    # and the ref (the tag pointing at HEAD), so setup.py stamps deterministic
    # _build_info.py contents into the wheels regardless of build environment.
    assert f"JOINMARKET_BUILD_COMMIT={expected_commit}" in log, log
    assert "JOINMARKET_BUILD_REF=v9.9.9" in log, log
    assert "--bootstrap" in log, log


@pytest.mark.parametrize(
    ("machine", "extra_args", "builds_flatpak"),
    [
        ("x86_64", (), True),
        ("x86_64", ("--no-flatpak",), False),
        ("aarch64", (), False),
    ],
)
def test_build_release_records_flatpak_commit_in_manifest(
    tmp_path: Path, machine: str, extra_args: tuple[str, ...], builds_flatpak: bool
) -> None:
    repo_dir = tmp_path / "repo"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (repo_dir / "scripts").mkdir(parents=True)
    _install_build_release(repo_dir)
    (repo_dir / "jmcore" / "src" / "jmcore").mkdir(parents=True)
    (repo_dir / "jmcore" / "src" / "jmcore" / "version.py").write_text(
        '__version__ = "9.9.9"\n'
    )
    _write_fake_oci_docker(bin_dir, tmp_path / "docker-calls.log")
    write_executable(bin_dir / "jq", '#!/usr/bin/env bash\nexec /usr/bin/jq "$@"\n')
    write_executable(bin_dir / "uname", f"#!/usr/bin/env bash\necho {machine}\n")
    run_git(repo_dir, "init", "--initial-branch=main")
    run_git(repo_dir, "add", ".")
    run_git(repo_dir, "commit", "-m", "init")
    commit = run_git(repo_dir, "rev-parse", "HEAD").stdout.strip()

    result = subprocess.run(
        ["bash", str(repo_dir / "scripts" / "build-release.sh"), "9.9.9", *extra_args],
        cwd=repo_dir,
        text=True,
        capture_output=True,
        env=make_env(bin_dir),
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    manifest = (repo_dir / "release-manifest-9.9.9.txt").read_text()
    flatpak_args = repo_dir / "scripts" / "build-flatpak.args"
    if builds_flatpak:
        assert (
            f"source_date_epoch: {run_git(repo_dir, 'log', '-1', '--pretty=%ct').stdout.strip()}"
            f"\n\n## Flatpak\nflatpak-x86_64-commit: {FLATPAK_COMMIT}\n\n## Docker Images\n"
            in manifest
        )
        args = flatpak_args.read_text().splitlines()
        assert args[args.index("--commit") + 1] == commit
        assert args[args.index("--version") + 1] == "9.9.9"
        log_dir = Path(args[args.index("--output-dir") + 1])
        assert (log_dir / "org.joinmarketng.JamNG-9.9.9-x86_64.flatpak").is_file()
        assert "building flatpak" in (log_dir / "flatpak-build.log").read_text()
    else:
        assert "flatpak" not in manifest
        assert not flatpak_args.exists()


def test_build_release_retains_postprocessing_failure_logs(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (repo_dir / "scripts").mkdir(parents=True)
    _install_build_release(repo_dir)
    (repo_dir / "jmcore" / "src" / "jmcore").mkdir(parents=True)
    (repo_dir / "jmcore" / "src" / "jmcore" / "version.py").write_text(
        '__version__ = "9.9.9"\n'
    )

    write_executable(
        bin_dir / "docker",
        textwrap.dedent(
            """#!/usr/bin/env bash
set -euo pipefail
if [[ "$1" == "buildx" && "$2" == "inspect" ]]; then
    printf 'Driver: docker-container\n'
    exit 0
fi
if [[ "$1" == "buildx" && "$2" == "build" ]]; then
    printf 'successful build output\n' >&2
    exit 0
fi
exit 1
"""
        ),
    )
    write_executable(bin_dir / "jq", "#!/usr/bin/env bash\nexit 0\n")
    write_executable(
        bin_dir / "tar",
        "#!/usr/bin/env bash\nprintf 'intentional extraction failure\\n' >&2\nexit 42\n",
    )

    run_git(repo_dir, "init", "--initial-branch=main")
    run_git(repo_dir, "add", ".")
    run_git(repo_dir, "commit", "-m", "init")

    result = subprocess.run(
        [
            "bash",
            str(repo_dir / "scripts" / "build-release.sh"),
            "9.9.9",
            "--jobs",
            "1",
        ],
        cwd=repo_dir,
        text=True,
        capture_output=True,
        env=make_env(bin_dir),
        check=False,
    )

    assert result.returncode != 0
    log_paths = re.findall(r"\(log: ([^)]+)\)", result.stdout)
    assert len(log_paths) == 6, result.stdout
    for log_path in log_paths:
        retained_log = Path(log_path)
        assert retained_log.is_file()
        log_contents = retained_log.read_text()
        assert "successful build output" in log_contents
        assert "intentional extraction failure" in log_contents


def test_verify_release_reproduce_passes_commit_and_ref_build_args() -> None:
    """verify-release.sh --reproduce must pass JOINMARKET_BUILD_COMMIT/REF to
    docker buildx for layer digests to match CI. Asserted via static inspection
    of the script: end-to-end mocking of --reproduce (worktree, OCI export,
    layer comparison) is impractical, but the buildx command is built up in a
    single bash array literal whose contents are easy to verify textually.
    Regression guard for the reproducibility fix.
    """
    script = (SCRIPTS_DIR / "verify-release.sh").read_text()
    # Locate the buildx build command construction. There is exactly one
    # docker buildx build invocation in --reproduce mode.
    assert "docker buildx build" in script
    # Both build-args must be passed; values come from the verifier resolving
    # the manifest commit and the tag pointing at it (or VERSION fallback).
    assert "--build-arg JOINMARKET_BUILD_COMMIT=" in script
    assert "--build-arg JOINMARKET_BUILD_REF=" in script
    # The ref should be derived from a tag pointing at the commit, falling back
    # to the supplied VERSION so detached release commits without tags still
    # work in disaster-recovery scenarios.
    assert 'git -C "$PROJECT_ROOT" tag --points-at "$COMMIT"' in script


def test_verify_release_requires_two_signatures_by_default() -> None:
    script = (SCRIPTS_DIR / "verify-release.sh").read_text()

    assert "MIN_SIGS=2" in script
    assert "Require at least N valid signatures (default: 2)" in script


def test_verify_release_imports_committed_pubkeys_before_keyservers() -> None:
    """CI promotion must not depend on keyserver availability: keys committed
    under signatures/pubkeys/ are imported directly, with keyservers only as
    fallback for fingerprints without a committed key file."""
    script = (SCRIPTS_DIR / "verify-release.sh").read_text()

    committed = script.index("signatures/pubkeys/${fingerprint}.asc")
    keyserver = script.index("--keyserver hkps://keys.openpgp.org")
    assert committed < keyserver


SECOND_FINGERPRINT = "AAAA9999888877776666555544443333222211BB"


def _setup_verify_release(
    tmp_path: Path,
    *,
    installer_asset: str | None,
    installer_sig_contents: dict[str, str],
    committed_installer: str | None,
) -> tuple[Path, Path]:
    """Build a hermetic repo + mock-bin sandbox for verify-release.sh.

    Start with two valid manifest signatures so installer checks can be tested
    independently.
    """
    repo_dir = tmp_path / "repo"
    scripts_dir = repo_dir / "scripts"
    signatures_dir = repo_dir / "signatures" / "1.2.3"
    data_dir = tmp_path / "data"
    bin_dir = tmp_path / "bin"

    scripts_dir.mkdir(parents=True)
    signatures_dir.mkdir(parents=True)
    data_dir.mkdir()
    bin_dir.mkdir()

    (repo_dir / "signatures" / "trusted-keys.txt").write_text(
        f"{TEST_FINGERPRINT} Test User\n{SECOND_FINGERPRINT} Second User\n"
    )
    (scripts_dir / "verify-release.sh").write_text(
        (SCRIPTS_DIR / "verify-release.sh").read_text()
    )

    run_git(repo_dir, "init")
    if committed_installer is not None:
        (repo_dir / "install.sh").write_text(committed_installer)
        run_git(repo_dir, "add", "install.sh")
    else:
        (repo_dir / "README.md").write_text("no installer committed\n")
        run_git(repo_dir, "add", "README.md")
    run_git(repo_dir, "commit", "-m", "test: release commit")
    commit = run_git(repo_dir, "rev-parse", "HEAD").stdout.strip()

    for fingerprint in (TEST_FINGERPRINT, SECOND_FINGERPRINT):
        (signatures_dir / f"{fingerprint}.sig").write_text(f"GOODSIG {fingerprint}\n")
    for fingerprint, contents in installer_sig_contents.items():
        (signatures_dir / f"{fingerprint}.install.sh.sig").write_text(contents)

    index, platform = image_index()
    publish_image(data_dir / "registry", index, platform)
    (data_dir / "manifest.txt").write_text(
        textwrap.dedent(
            f"""# JoinMarket NG Release Manifest
# Version: 1.2.3
## Git Commit
commit: {commit}
source_date_epoch: 1234567890

## Docker Images
example-manifest: sha256:{sha256_hex(index)}
"""
        )
        + image_sections()
    )
    if installer_asset is not None:
        (data_dir / "install.sh.asset").write_text(installer_asset)

    write_executable(
        bin_dir / "curl",
        textwrap.dedent(
            f"""#!/usr/bin/env bash
set -euo pipefail
url=""
output=""
while [[ $# -gt 0 ]]; do
    case "$1" in
        -o)
            output="$2"
            shift 2
            ;;
        -*)
            shift
            ;;
        *)
            url="$1"
            shift
            ;;
    esac
done
case "$url" in
    */release-manifest-1.2.3.txt)
        cat "{data_dir}/manifest.txt" > "$output"
        ;;
    */releases/download/1.2.3/install.sh)
        [[ -f "{data_dir}/install.sh.asset" ]] || exit 22
        cat "{data_dir}/install.sh.asset" > "$output"
        ;;
    */releases/download/1.2.3/org.joinmarketng.JamNG-1.2.3-x86_64.flatpak)
        [[ -f "{data_dir}/flatpak.asset" ]] || exit 22
        cat "{data_dir}/flatpak.asset" > "$output"
        ;;
    *)
        exit 22
        ;;
esac
"""
        ),
    )
    write_executable(
        bin_dir / "gpg",
        textwrap.dedent(
            """#!/usr/bin/env bash
set -euo pipefail
if [[ "${@: -3:1}" == "--verify" ]]; then
    read -r result signer primary bound < "${@: -2:1}"
    [[ "$result" == "GOODSIG" ]] || exit 1
    if [[ -n "$bound" ]]; then
        [[ "$(sha256sum < "${@: -1}" | awk '{print $1}')" == "$bound" ]] || exit 1
    fi
    printf '[GNUPG:] VALIDSIG %s 2026-01-01 0 0 4 0 22 8 00 %s\\n' "$signer" "$primary"
fi
exit 0
"""
        ),
    )
    write_executable(
        bin_dir / "docker",
        textwrap.dedent(
            f"""#!/usr/bin/env bash
set -euo pipefail
if [[ "$1" == "buildx" && "$2" == "imagetools" && "$3" == "inspect" ]]; then
    case "$4" in
        *@sha256:*) exec cat "{data_dir}/registry/${{4##*@sha256:}}" ;;
        *) exec cat "{data_dir}/registry/tag" ;;
    esac
fi
exit 1
"""
        ),
    )
    return repo_dir, bin_dir


def _run_verify_release(
    repo_dir: Path, bin_dir: Path, *extra_args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(repo_dir / "scripts" / "verify-release.sh"), "1.2.3", *extra_args],
        cwd=repo_dir,
        text=True,
        capture_output=True,
        env=make_env(bin_dir),
        check=False,
    )


def test_verify_release_passes_with_installer_and_manifest_quorum(
    tmp_path: Path,
) -> None:
    installer = "verified installer bytes\n"
    repo_dir, bin_dir = _setup_verify_release(
        tmp_path,
        installer_asset=installer,
        installer_sig_contents={
            TEST_FINGERPRINT: f"GOODSIG {'B' * 40} {TEST_FINGERPRINT}\n",
            SECOND_FINGERPRINT: f"GOODSIG {SECOND_FINGERPRINT}\n",
        },
        committed_installer=installer,
    )

    result = _run_verify_release(repo_dir, bin_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Installer asset matches install.sh at the release commit" in result.stdout
    assert "Valid installer signatures: 2" in result.stdout


def test_verify_release_fails_without_installer_signature_quorum(
    tmp_path: Path,
) -> None:
    installer = "verified installer bytes\n"
    repo_dir, bin_dir = _setup_verify_release(
        tmp_path,
        installer_asset=installer,
        installer_sig_contents={
            TEST_FINGERPRINT: f"GOODSIG {TEST_FINGERPRINT}\n",
            SECOND_FINGERPRINT: "BADSIG installer\n",
        },
        committed_installer=installer,
    )

    result = _run_verify_release(repo_dir, bin_dir)

    assert result.returncode != 0
    assert (
        "Insufficient valid installer signatures. Required: 2, Found: 1"
        in result.stdout
    )


def test_verify_release_rejects_tampered_installer_asset(tmp_path: Path) -> None:
    repo_dir, bin_dir = _setup_verify_release(
        tmp_path,
        installer_asset="tampered installer bytes\n",
        installer_sig_contents={
            TEST_FINGERPRINT: f"GOODSIG {TEST_FINGERPRINT}\n",
            SECOND_FINGERPRINT: f"GOODSIG {SECOND_FINGERPRINT}\n",
        },
        committed_installer="attested installer bytes\n",
    )

    result = _run_verify_release(repo_dir, bin_dir)

    assert result.returncode != 0
    assert "does not match install.sh at commit" in result.stdout


def test_verify_release_skips_installer_check_for_historical_releases(
    tmp_path: Path,
) -> None:
    """Releases published before installer signing have no install.sh asset;
    verification must warn and pass by default, but fail under
    --require-installer (used by the promotion gate)."""
    repo_dir, bin_dir = _setup_verify_release(
        tmp_path,
        installer_asset=None,
        installer_sig_contents={},
        committed_installer=None,
    )

    result = _run_verify_release(repo_dir, bin_dir)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "predates trusted installer updates" in result.stdout

    gated = _run_verify_release(repo_dir, bin_dir, "--require-installer")
    assert gated.returncode != 0
    assert "required by --require-installer" in gated.stdout


def test_verify_release_counts_trusted_primary_once(tmp_path: Path) -> None:
    repo_dir, bin_dir = _setup_verify_release(
        tmp_path,
        installer_asset=None,
        installer_sig_contents={},
        committed_installer=None,
    )
    signatures = repo_dir / "signatures"
    (signatures / "trusted-keys.txt").write_text(
        f"{TEST_FINGERPRINT} Test User\n{TEST_FINGERPRINT} Duplicate entry\n"
    )

    result = _run_verify_release(repo_dir, bin_dir)

    assert result.returncode != 0
    assert "Insufficient valid signatures. Required: 2, Found: 1" in result.stdout


def test_verify_release_rejects_installer_signature_from_untrusted_primary(
    tmp_path: Path,
) -> None:
    installer = "verified installer bytes\n"
    repo_dir, bin_dir = _setup_verify_release(
        tmp_path,
        installer_asset=installer,
        installer_sig_contents={
            TEST_FINGERPRINT: f"GOODSIG {TEST_FINGERPRINT}\n",
            SECOND_FINGERPRINT: f"GOODSIG {SECOND_FINGERPRINT} {'B' * 40}\n",
        },
        committed_installer=installer,
    )

    result = _run_verify_release(repo_dir, bin_dir, "--require-installer")

    assert result.returncode != 0
    assert (
        "Insufficient valid installer signatures. Required: 2, Found: 1"
        in result.stdout
    )


FLATPAK_NAME = "org.joinmarketng.JamNG-1.2.3-x86_64.flatpak"
FLATPAK_BYTES = b"flatpak bundle bytes\n"


def _flatpak_statement(bundle: bytes, name: str = FLATPAK_NAME) -> str:
    return f"{hashlib.sha256(bundle).hexdigest()}  {name}\n"


def _setup_flatpak(
    tmp_path: Path,
    *,
    signers: tuple[str, ...] = (TEST_FINGERPRINT, SECOND_FINGERPRINT),
    signed_statement: str | None = None,
) -> tuple[Path, Path, Path]:
    """Sandbox with a local bundle plus Flatpak signatures bound to the statement
    sha256 (the gpg mock rejects a signature whose bound hash differs from the
    text it is asked to verify)."""
    repo_dir, bin_dir = _setup_verify_release(
        tmp_path,
        installer_asset=None,
        installer_sig_contents={},
        committed_installer=None,
    )
    statement = signed_statement or _flatpak_statement(FLATPAK_BYTES)
    bound = hashlib.sha256(statement.encode()).hexdigest()
    for fingerprint in signers:
        (repo_dir / "signatures" / "1.2.3" / f"{fingerprint}.flatpak.sig").write_text(
            f"GOODSIG {fingerprint} {fingerprint} {bound}\n"
        )
    bundle = tmp_path / "dl" / FLATPAK_NAME
    bundle.parent.mkdir()
    bundle.write_bytes(FLATPAK_BYTES)
    (tmp_path / "data" / "flatpak.asset").write_bytes(FLATPAK_BYTES)
    return repo_dir, bin_dir, bundle


def test_verify_release_reports_flatpak_not_verified_by_default(tmp_path: Path) -> None:
    repo_dir, bin_dir, _ = _setup_flatpak(tmp_path)

    result = _run_verify_release(repo_dir, bin_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Flatpak bundle: NOT verified" in result.stdout


def test_verify_release_accepts_signed_local_flatpak(tmp_path: Path) -> None:
    repo_dir, bin_dir, bundle = _setup_flatpak(tmp_path)

    result = _run_verify_release(repo_dir, bin_dir, "--flatpak", str(bundle))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Valid Flatpak signatures: 2" in result.stdout
    assert "NOT verified" not in result.stdout


def test_verify_release_require_flatpak_downloads_release_asset(tmp_path: Path) -> None:
    repo_dir, bin_dir, _ = _setup_flatpak(tmp_path)

    result = _run_verify_release(repo_dir, bin_dir, "--require-flatpak")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Valid Flatpak signatures: 2" in result.stdout


def test_verify_release_require_flatpak_rejects_tampered_download(
    tmp_path: Path,
) -> None:
    repo_dir, bin_dir, _ = _setup_flatpak(tmp_path)
    (tmp_path / "data" / "flatpak.asset").write_bytes(b"tampered\n")

    result = _run_verify_release(repo_dir, bin_dir, "--require-flatpak")

    assert result.returncode != 0
    assert (
        "Insufficient valid Flatpak signatures. Required: 2, Found: 0" in result.stdout
    )


def test_verify_release_require_flatpak_fails_when_asset_missing(
    tmp_path: Path,
) -> None:
    repo_dir, bin_dir, _ = _setup_flatpak(tmp_path)
    (tmp_path / "data" / "flatpak.asset").unlink()

    result = _run_verify_release(repo_dir, bin_dir, "--require-flatpak")

    assert result.returncode != 0
    assert "Failed to download Flatpak bundle" in result.stdout


def test_verify_release_flatpak_missing_file_fails(tmp_path: Path) -> None:
    repo_dir, bin_dir, bundle = _setup_flatpak(tmp_path)
    bundle.unlink()

    result = _run_verify_release(repo_dir, bin_dir, "--flatpak", str(bundle))

    assert result.returncode != 0
    assert "Cannot read Flatpak bundle" in result.stdout


def test_verify_release_flatpak_changed_bundle_fails(tmp_path: Path) -> None:
    repo_dir, bin_dir, bundle = _setup_flatpak(tmp_path)
    bundle.write_bytes(FLATPAK_BYTES + b"x")

    result = _run_verify_release(repo_dir, bin_dir, "--flatpak", str(bundle))

    assert result.returncode != 0
    assert (
        "Insufficient valid Flatpak signatures. Required: 2, Found: 0" in result.stdout
    )


def test_verify_release_flatpak_requires_exact_asset_name(tmp_path: Path) -> None:
    repo_dir, bin_dir, bundle = _setup_flatpak(tmp_path)
    renamed = bundle.with_name("org.joinmarketng.JamNG-1.2.4-x86_64.flatpak")
    renamed.write_bytes(FLATPAK_BYTES)

    result = _run_verify_release(repo_dir, bin_dir, "--flatpak", str(renamed))

    assert result.returncode != 0
    assert f"Flatpak bundle must be named {FLATPAK_NAME}" in result.stdout


def test_verify_release_flatpak_signature_over_other_name_fails(tmp_path: Path) -> None:
    repo_dir, bin_dir, bundle = _setup_flatpak(
        tmp_path,
        signed_statement=_flatpak_statement(
            FLATPAK_BYTES, "org.joinmarketng.JamNG-1.2.4-x86_64.flatpak"
        ),
    )

    result = _run_verify_release(repo_dir, bin_dir, "--flatpak", str(bundle))

    assert result.returncode != 0
    assert "Found: 0" in result.stdout


def test_verify_release_flatpak_quorum_needs_distinct_trusted_signers(
    tmp_path: Path,
) -> None:
    repo_dir, bin_dir, bundle = _setup_flatpak(tmp_path, signers=(TEST_FINGERPRINT,))
    sigs = repo_dir / "signatures" / "1.2.3"
    bound = hashlib.sha256(_flatpak_statement(FLATPAK_BYTES).encode()).hexdigest()
    (sigs / f"{SECOND_FINGERPRINT}.flatpak.sig").write_text(
        f"GOODSIG {SECOND_FINGERPRINT} {'B' * 40} {bound}\n"
    )
    (sigs / f"{'C' * 40}.flatpak.sig").write_text(
        f"GOODSIG {'C' * 40} {'C' * 40} {bound}\n"
    )

    result = _run_verify_release(repo_dir, bin_dir, "--flatpak", str(bundle))

    assert result.returncode != 0
    assert (
        "Insufficient valid Flatpak signatures. Required: 2, Found: 1" in result.stdout
    )


def test_verify_release_flatpak_ignores_manifest_signatures(tmp_path: Path) -> None:
    repo_dir, bin_dir, bundle = _setup_flatpak(tmp_path, signers=())

    result = _run_verify_release(repo_dir, bin_dir, "--flatpak", str(bundle))

    assert result.returncode != 0
    assert (
        "Insufficient valid Flatpak signatures. Required: 2, Found: 0" in result.stdout
    )


def test_verify_release_flatpak_rejects_skip_signatures(tmp_path: Path) -> None:
    repo_dir, bin_dir, bundle = _setup_flatpak(tmp_path)

    for args in (
        ("--flatpak", str(bundle), "--skip-signatures"),
        ("--require-flatpak", "--skip-signatures"),
    ):
        result = _run_verify_release(repo_dir, bin_dir, *args)
        assert result.returncode != 0
        assert "cannot be combined with --skip-signatures" in result.stdout


ATTESTED_COMMIT = "ab" * 32

# Stands in for scripts/flatpak-bundle-commit.py (tested on real bundles in
# test_flatpak_bundle_commit.py): the bundle text selects the helper outcome.
STUB_BUNDLE_HELPER = """#!/usr/bin/env python3
import sys
from pathlib import Path

kind, _, value = Path(sys.argv[1]).read_text().partition(":")
if kind == "commit":
    print(value.strip())
    sys.exit(0)
print(f"stub helper: {kind}", file=sys.stderr)
sys.exit(3 if kind == "no-gi" else 1)
"""


def _setup_flatpak_attestation(
    tmp_path: Path,
    *,
    bundle_text: str = f"commit:{ATTESTED_COMMIT}",
    ci_attestation: str | None = ATTESTED_COMMIT,
    legacy_signers: tuple[str, ...] = (),
) -> tuple[Path, Path, Path]:
    """Sandbox whose two trusted signers signed the CI manifest (unbound gpg
    mock signatures), optionally attesting a Flatpak commit in that manifest."""
    bundle_bytes = bundle_text.encode()
    repo_dir, bin_dir, bundle = _setup_flatpak(
        tmp_path,
        signers=legacy_signers,
        signed_statement=_flatpak_statement(bundle_bytes),
    )
    bundle.write_bytes(bundle_bytes)
    (tmp_path / "data" / "flatpak.asset").write_bytes(bundle_bytes)
    write_executable(
        repo_dir / "scripts" / "flatpak-bundle-commit.py", STUB_BUNDLE_HELPER
    )
    if ci_attestation is not None:
        manifest = tmp_path / "data" / "manifest.txt"
        manifest.write_text(
            manifest.read_text()
            + f"\n## Flatpak\nflatpak-x86_64-commit: {ci_attestation}\n"
        )
    return repo_dir, bin_dir, bundle


def test_verify_release_flatpak_accepts_manifest_commit_attestations(
    tmp_path: Path,
) -> None:
    repo_dir, bin_dir, _ = _setup_flatpak_attestation(tmp_path)

    result = _run_verify_release(repo_dir, bin_dir, "--require-flatpak")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Valid Flatpak signatures: 2" in result.stdout
    assert f"Flatpak bundle installs OSTree commit {ATTESTED_COMMIT}" in result.stdout


def test_verify_release_flatpak_counts_each_signer_once(tmp_path: Path) -> None:
    repo_dir, bin_dir, bundle = _setup_flatpak_attestation(
        tmp_path, legacy_signers=(TEST_FINGERPRINT,)
    )

    result = _run_verify_release(repo_dir, bin_dir, "--flatpak", str(bundle))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Valid Flatpak signatures: 2" in result.stdout
    assert (
        f"Flatpak commit matches the manifest signed by {SECOND_FINGERPRINT}"
        in result.stdout
    )
    assert (
        f"Flatpak commit matches the manifest signed by {TEST_FINGERPRINT}"
        not in result.stdout
    )


def test_verify_release_flatpak_attestation_with_real_bundle(tmp_path: Path) -> None:
    has_gi = any(
        subprocess.run([python, "-c", "import gi"], capture_output=True).returncode == 0
        for python in ("python3", "/usr/bin/python3")
        if shutil.which(python)
    )
    if not has_gi:
        pytest.skip("needs python3 with PyGObject (python3-gi)")
    fixture = REPO_ROOT / "tests" / "fixtures" / "flatpak_bundles" / "clean.flatpak"
    commit = "5c1216656709e3a35fb98be9b7d73d3f90b1c0723bd529ed1dd9c5b2a65f4358"
    repo_dir, bin_dir, bundle = _setup_flatpak_attestation(
        tmp_path, ci_attestation=commit
    )
    bundle.write_bytes(fixture.read_bytes())
    (repo_dir / "scripts" / "flatpak-bundle-commit.py").write_text(
        (SCRIPTS_DIR / "flatpak-bundle-commit.py").read_text()
    )

    result = _run_verify_release(repo_dir, bin_dir, "--flatpak", str(bundle))

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Valid Flatpak signatures: 2" in result.stdout


@pytest.mark.parametrize(
    ("bundle_text", "message"),
    [
        (f"commit:{'cd' * 32}", "Flatpak commit does not match the manifest"),
        ("reject:", "Flatpak bundle failed header checks"),
        ("no-gi:", "python3 with PyGObject (python3-gi) is required"),
    ],
)
def test_verify_release_flatpak_rejects_unverified_bundle_commit(
    tmp_path: Path, bundle_text: str, message: str
) -> None:
    repo_dir, bin_dir, bundle = _setup_flatpak_attestation(
        tmp_path, bundle_text=bundle_text
    )

    result = _run_verify_release(repo_dir, bin_dir, "--flatpak", str(bundle))

    assert result.returncode != 0
    assert message in result.stdout
    assert (
        "Insufficient valid Flatpak signatures. Required: 2, Found: 0" in result.stdout
    )


@pytest.mark.parametrize(
    ("version", "same_commit", "attestations", "counted"),
    [
        ("1.2.3", True, 1, True),
        ("1.2.4", True, 1, False),
        ("1.2.3", False, 1, False),
        ("1.2.3", True, 2, False),
    ],
)
def test_verify_release_flatpak_binds_local_manifest_attestation_to_release(
    tmp_path: Path, version: str, same_commit: bool, attestations: int, counted: bool
) -> None:
    repo_dir, bin_dir, bundle = _setup_flatpak_attestation(
        tmp_path, ci_attestation=None
    )
    ci_manifest = (tmp_path / "data" / "manifest.txt").read_text()
    ci_commit = re.search(r"^commit: (\S+)$", ci_manifest, re.MULTILINE)
    assert ci_commit is not None
    commit = ci_commit.group(1) if same_commit else "0" * 40
    local_manifest = (
        f"# JoinMarket NG Release Manifest\n# Version: {version}\n## Git Commit\n"
        f"commit: {commit}\nsource_date_epoch: 1234567890\n\n## Flatpak\n"
        + f"flatpak-x86_64-commit: {ATTESTED_COMMIT}\n" * attestations
        + image_sections()
    )
    sigs = repo_dir / "signatures" / "1.2.3"
    (sigs / f"{SECOND_FINGERPRINT}-manifest.txt").write_text(local_manifest)
    bound = hashlib.sha256(local_manifest.encode()).hexdigest()
    (sigs / f"{SECOND_FINGERPRINT}.sig").write_text(
        f"GOODSIG {SECOND_FINGERPRINT} {SECOND_FINGERPRINT} {bound}\n"
    )

    result = _run_verify_release(
        repo_dir, bin_dir, "--min-sigs", "1", "--flatpak", str(bundle)
    )

    if counted:
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Valid Flatpak signatures: 1" in result.stdout
    else:
        assert result.returncode != 0
        assert "Required: 1, Found: 0" in result.stdout


def _verify_release_with_registry(
    tmp_path: Path, *, tag_bytes: str | None, digest_bytes: str | None = None
) -> tuple[Path, Path]:
    repo_dir, bin_dir = _setup_verify_release(
        tmp_path,
        installer_asset=None,
        installer_sig_contents={},
        committed_installer=None,
    )
    registry = tmp_path / "data" / "registry"
    if tag_bytes is None:
        (registry / "tag").unlink()
    else:
        (registry / "tag").write_text(tag_bytes)
    if digest_bytes is not None:
        (registry / sha256_hex(image_index()[0])).write_text(digest_bytes)
    return repo_dir, bin_dir


def test_verify_release_accepts_unpublished_version_tag_and_writes_manifest(
    tmp_path: Path,
) -> None:
    repo_dir, bin_dir = _verify_release_with_registry(tmp_path, tag_bytes=None)
    out = tmp_path / "verified.txt"

    result = _run_verify_release(
        repo_dir, bin_dir, "--write-verified-manifest", str(out)
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "not published (yet)" in result.stdout
    assert out.read_text() == (tmp_path / "data" / "manifest.txt").read_text()


def test_verify_release_rejects_version_tag_with_unsigned_digest(
    tmp_path: Path,
) -> None:
    repo_dir, bin_dir = _verify_release_with_registry(tmp_path, tag_bytes="other")
    out = tmp_path / "verified.txt"

    result = _run_verify_release(
        repo_dir, bin_dir, "--write-verified-manifest", str(out)
    )

    assert result.returncode != 0
    assert "does not match the signed digest" in result.stdout
    assert not out.exists()


def test_verify_release_rejects_digest_reference_with_wrong_content(
    tmp_path: Path,
) -> None:
    repo_dir, bin_dir = _verify_release_with_registry(
        tmp_path, tag_bytes=None, digest_bytes="tampered"
    )

    result = _run_verify_release(repo_dir, bin_dir)

    assert result.returncode != 0
    assert "Manifest digest mismatch" in result.stdout


def test_verify_release_writes_no_manifest_when_signatures_fail(
    tmp_path: Path,
) -> None:
    repo_dir, bin_dir = _verify_release_with_registry(tmp_path, tag_bytes=None)
    (repo_dir / "signatures" / "1.2.3" / f"{SECOND_FINGERPRINT}.sig").write_text(
        "BADSIG\n"
    )
    out = tmp_path / "verified.txt"

    result = _run_verify_release(
        repo_dir, bin_dir, "--write-verified-manifest", str(out)
    )

    assert result.returncode != 0
    assert not out.exists()


OTHER_DIGEST = "sha256:" + "b" * 64


@pytest.mark.parametrize(
    ("published", "ci_sections", "signed_sections", "error"),
    [
        (image_index(), image_sections(), image_sections(), None),
        (image_index(), image_sections(config=None), image_sections(config=None), None),
        (
            image_index(layer=OTHER_DIGEST),
            image_sections(),
            image_sections(),
            "layers do not match the manifest",
        ),
        (
            image_index(config=OTHER_DIGEST),
            image_sections(),
            image_sections(),
            "config does not match the manifest",
        ),
        (
            image_index(config=OTHER_DIGEST),
            image_sections(config=OTHER_DIGEST),
            image_sections(),
            "Digest mismatch for example-amd64-config",
        ),
        (
            image_index(config=OTHER_DIGEST),
            image_sections(config=None),
            image_sections(),
            "Digest mismatch for example-amd64-config",
        ),
        (
            image_index(layer=OTHER_DIGEST),
            "",
            image_sections(),
            "Digest mismatch for example-amd64-layers",
        ),
        (
            image_index(),
            image_sections(),
            image_sections(config=None),
            "no example-amd64-config section",
        ),
        (image_index(), image_sections(), "", "does not cover example"),
    ],
    ids=[
        "honest",
        "honest-before-config-digests",
        "swapped-layers",
        "swapped-config",
        "swapped-config-named-in-ci-manifest",
        "swapped-config-section-removed",
        "swapped-layers-section-removed",
        "signer-did-not-sign-config",
        "signer-did-not-build-image",
    ],
)
def test_verify_release_binds_local_signatures_to_published_images(
    tmp_path: Path,
    published: tuple[str, str],
    ci_sections: str,
    signed_sections: str,
    error: str | None,
) -> None:
    repo_dir, bin_dir = _setup_verify_release(
        tmp_path,
        installer_asset=None,
        installer_sig_contents={},
        committed_installer=None,
    )
    ci_manifest = tmp_path / "data" / "manifest.txt"
    head = ci_manifest.read_text().split("example-manifest:")[0]
    publish_image(tmp_path / "data" / "registry", *published)
    ci_manifest.write_text(
        f"{head}example-manifest: sha256:{sha256_hex(published[0])}\n{ci_sections}"
    )
    signed = head + signed_sections
    for fingerprint in (TEST_FINGERPRINT, SECOND_FINGERPRINT):
        signatures = repo_dir / "signatures" / "1.2.3"
        (signatures / f"{fingerprint}-manifest.txt").write_text(signed)
        (signatures / f"{fingerprint}.sig").write_text(
            f"GOODSIG {fingerprint} {fingerprint} {sha256_hex(signed)}\n"
        )
    out = tmp_path / "verified.txt"

    result = _run_verify_release(
        repo_dir, bin_dir, "--write-verified-manifest", str(out)
    )

    if error is None:
        assert result.returncode == 0, result.stdout + result.stderr
        assert out.exists()
    else:
        assert result.returncode != 0
        assert error in result.stdout
        assert not out.exists()


def test_verify_release_writes_no_manifest_when_registry_is_unreachable(
    tmp_path: Path,
) -> None:
    repo_dir, bin_dir = _verify_release_with_registry(tmp_path, tag_bytes=None)
    (tmp_path / "data" / "registry" / sha256_hex(image_index()[1])).unlink()
    out = tmp_path / "verified.txt"

    assert _run_verify_release(repo_dir, bin_dir).returncode == 0
    result = _run_verify_release(
        repo_dir, bin_dir, "--write-verified-manifest", str(out)
    )

    assert result.returncode != 0
    assert not out.exists()
