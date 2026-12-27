from __future__ import annotations

import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any

import yaml
from packaging.version import Version

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = REPO_ROOT / ".github" / "workflows"
IMAGES = {
    "directory-server",
    "directory-server-debug",
    "orderbook-watcher",
    "maker",
    "taker",
    "jmwalletd",
}
PLATFORMS = {"linux/amd64", "linux/arm64", "linux/arm/v7"}
PRODUCTION_LOCKS = {
    "directory_server/requirements.txt",
    "jmcore/requirements.txt",
    "jmwallet/requirements.txt",
    "jmwalletd/requirements.txt",
    "maker/requirements.txt",
    "orderbook_watcher/requirements.txt",
    "taker/requirements.txt",
    "tumbler/requirements.txt",
}
BITCOINTX_PACKAGES = {"jmcore", "jmwallet", "jmwalletd"}
BITCOINTX_VERSION = "2.2.0"
BITCOINTX_WHEEL_SHA256 = (
    "c14297225f11ded3bb6220d520e74a3c144ca28a25455e621aa21b5db31fe36b"
)
RUNTIME_IMAGE_STAGES = {
    "directory_server/Dockerfile": {"production", "debug"},
    "jmwalletd/Dockerfile": {"jmwalletd"},
    "maker/Dockerfile": {"production"},
    "orderbook_watcher/Dockerfile": {"production"},
    "taker/Dockerfile": {"production"},
}


def _workflow(name: str) -> dict[str, Any]:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def test_dependency_updates_remain_maintainer_driven() -> None:
    assert not (REPO_ROOT / ".github" / "dependabot.yml").exists()


def test_third_party_actions_are_pinned_to_commit_shas() -> None:
    """Mutable tags let a moved or compromised upstream tag change workflow
    code; only GitHub-owned actions (immutable releases) and local actions
    may be referenced by tag."""
    unpinned: list[str] = []
    actions = REPO_ROOT / ".github" / "actions"
    for workflow in sorted([*WORKFLOWS.glob("*.y*ml"), *actions.glob("*/action.y*ml")]):
        for lineno, line in enumerate(
            workflow.read_text(encoding="utf-8").splitlines(), start=1
        ):
            match = re.search(r"uses:\s*([^\s#]+)", line)
            if not match:
                continue
            ref = match.group(1)
            if ref.startswith(("./", "actions/", "github/")):
                continue
            _, _, version = ref.partition("@")
            if not re.fullmatch(r"[0-9a-f]{40}", version):
                unpinned.append(f"{workflow.relative_to(REPO_ROOT)}:{lineno}: {ref}")
    assert unpinned == []


def test_no_workflow_runs_on_pull_request_target() -> None:
    """GitHub blocks the event by default, and it would hand fork code a
    privileged token."""
    for path in WORKFLOWS.glob("*.y*ml"):
        # YAML parses the bare `on` key as boolean True.
        workflow: dict[Any, Any] = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert "pull_request_target" not in workflow[True], path.name


def test_ci_jobs_load_exactly_the_images_they_reference() -> None:
    """Compose silently rebuilds an image that was not loaded, so a mismatch
    would test something other than what build-images produced."""
    checked = 0
    for job_name, job in _workflow("ci.yaml")["jobs"].items():
        referenced = {
            ref.removeprefix("ghcr.io/${{ github.repository }}/")
            for name, ref in job.get("env", {}).items()
            if name.endswith("_IMAGE")
        }
        loads = [
            step["with"]
            for step in job.get("steps", [])
            if step.get("uses") == "./.github/actions/load-ci-images"
        ]
        loaded = {
            f"{image}:ci-unsafe-do-not-run-${{{{ github.sha }}}}"
            for load in loads
            for image in load["images"].split("|")
        }
        assert loaded == referenced, job_name
        if loads:
            assert job["needs"] == "build-images", job_name
            checked += 1
    assert checked


def _dockerfile_stage(path: str, stage: str) -> str:
    lines = (REPO_ROOT / path).read_text(encoding="utf-8").splitlines()
    start = next(
        index for index, line in enumerate(lines) if line.endswith(f" AS {stage}")
    )
    end = next(
        (
            index
            for index, line in enumerate(lines[start + 1 :], start + 1)
            if line.startswith("FROM ")
        ),
        len(lines),
    )
    return "\n".join(lines[start:end])


def test_jmcore_locks_include_oauthlib_security_fix() -> None:
    # CVE-2026-49265 is fixed in OAuthlib 4.0.0.
    for lock_name in ("requirements.txt", "requirements-dev.txt"):
        lock = (REPO_ROOT / "jmcore" / lock_name).read_text(encoding="utf-8")
        version = re.search(r"^oauthlib==([^\s]+)", lock, re.MULTILINE)
        assert version is not None
        assert Version(version.group(1)) >= Version("4.0.0")


def test_jmcore_requires_oauthlib_security_fix_for_unlocked_installs() -> None:
    manifest = tomllib.loads(
        (REPO_ROOT / "jmcore" / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert "oauthlib>=4.0.0" in manifest["project"]["dependencies"]


def test_python_security_workflow_audits_locks_and_fresh_resolution() -> None:
    jobs = _workflow("security.yaml")["jobs"]

    lock_matrix = jobs["audit-production-locks"]["strategy"]["matrix"]
    assert set(lock_matrix["requirements"]) == PRODUCTION_LOCKS

    fresh_steps = jobs["audit-fresh-resolution"]["steps"]
    fresh_commands = "\n".join(step.get("run", "") for step in fresh_steps)
    assert '--path "$target_site_packages" --skip-editable' in fresh_commands
    assert "requirements-security.txt" in fresh_commands


def test_codeql_uses_extended_queries_for_supported_sources() -> None:
    jobs = _workflow("codeql.yaml")["jobs"]
    analyze = jobs["analyze"]

    assert set(analyze["strategy"]["matrix"]["language"]) == {
        "python",
        "javascript-typescript",
        "actions",
    }
    init = next(
        step for step in analyze["steps"] if step["name"] == "Initialize CodeQL"
    )
    assert init["with"]["queries"] == "+security-extended"


def test_image_scanner_covers_published_images_and_defaults_to_all_platforms() -> None:
    workflow = _workflow("image-security.yaml")
    matrix = workflow["jobs"]["scan"]["strategy"]["matrix"]
    workflow_text = (WORKFLOWS / "image-security.yaml").read_text(encoding="utf-8")

    assert set(matrix["image"]) == IMAGES
    assert all(platform in workflow_text for platform in PLATFORMS)
    assert '\'["main", "latest"]\'' in workflow_text
    assert "severity: HIGH,CRITICAL" in workflow_text
    assert "ignore-unfixed: true" in workflow_text
    assert "exit-code: '1'" in workflow_text


def test_runtime_images_exclude_python_package_installers() -> None:
    for dockerfile, stages in RUNTIME_IMAGE_STAGES.items():
        for stage in stages:
            stage_text = _dockerfile_stage(dockerfile, stage)
            assert "/usr/local/bin/pip*" in stage_text
            assert "/ensurepip" in stage_text
            assert "/site-packages/pip" in stage_text
            assert "/site-packages/pip-*.dist-info" in stage_text

    jmwalletd_builder = _dockerfile_stage("jmwalletd/Dockerfile", "builder")
    assert "/opt/venv/bin/pip*" in jmwalletd_builder
    assert (
        "/opt/venv/lib/python${PYTHON_VERSION%.*}/site-packages/pip"
        in jmwalletd_builder
    )


def test_runtime_images_include_native_secp256k1() -> None:
    # The package version comes from the pinned Debian snapshot
    # (DEBIAN_SNAPSHOT); see tests/test_docker_apt_snapshot.py.
    for dockerfile, stages in RUNTIME_IMAGE_STAGES.items():
        for stage in stages:
            assert re.search(
                r"^\s+libsecp256k1-2\s*\\$",
                _dockerfile_stage(dockerfile, stage),
                re.MULTILINE,
            )


def test_macos_uses_secp256k1_homebrew_formula() -> None:
    installer = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    setup_action = (
        REPO_ROOT / ".github/actions/setup-python-deps/action.yaml"
    ).read_text(encoding="utf-8")

    assert "brew list secp256k1" in installer
    assert 'missing_deps+=("secp256k1")' in installer
    assert "brew install secp256k1" in setup_action
    assert "brew list libsecp256k1" not in installer
    assert "brew install libsecp256k1" not in setup_action


def test_bitcointx_dependency_is_pinned_to_release_wheel() -> None:
    expected_url = (
        "https://github.com/m0wer/python-bitcointx/releases/download/"
        f"python-bitcointx-v{BITCOINTX_VERSION}/"
        f"python_bitcointx-{BITCOINTX_VERSION}-py3-none-any.whl"
    )
    for package in BITCOINTX_PACKAGES:
        manifest = (REPO_ROOT / package / "pyproject.toml").read_text(encoding="utf-8")
        assert "coincurve" not in manifest
        assert expected_url in manifest
        assert BITCOINTX_WHEEL_SHA256 in manifest

        for lock_name in ("requirements.txt", "requirements-dev.txt"):
            lock = (REPO_ROOT / package / lock_name).read_text(encoding="utf-8")
            assert "coincurve" not in lock
            assert expected_url in lock
            assert BITCOINTX_WHEEL_SHA256 in lock


def test_main_and_release_promotions_depend_on_image_scans() -> None:
    ci_jobs = _workflow("ci.yaml")["jobs"]
    release_jobs = _workflow("release.yaml")["jobs"]

    assert {"scan-amd64", "scan-arm64", "scan-armv7"}.issubset(
        set(ci_jobs["publish-images"]["needs"])
    )
    assert release_jobs["scan-candidate-images"]["needs"] == "build-candidate-images"
    assert set(release_jobs["export-image-digests"]["needs"]) == {
        "prepare",
        "scan-candidate-images",
    }
    assert set(release_jobs["create-release"]["needs"]) == {
        "prepare",
        "export-image-digests",
    }

    candidate_matrix = release_jobs["build-candidate-images"]["strategy"]["matrix"][
        "include"
    ]
    promotion_matrix = release_jobs["export-image-digests"]["strategy"]["matrix"][
        "include"
    ]
    assert {entry["image"] for entry in candidate_matrix} == IMAGES
    assert {entry["image"] for entry in promotion_matrix} == IMAGES


def test_create_release_uses_explicit_repository_context_and_existing_tag() -> None:
    release_job = _workflow("release.yaml")["jobs"]["create-release"]
    create_release = next(
        step for step in release_job["steps"] if step["name"] == "Create Release"
    )

    assert create_release["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert create_release["env"]["GH_REPO"] == "${{ github.repository }}"
    assert create_release["env"]["VERSION"] == "${{ needs.prepare.outputs.version }}"
    assert 'gh release create "$VERSION"' in create_release["run"]
    assert "--verify-tag" in create_release["run"]


def test_release_shell_steps_receive_values_only_through_environment() -> None:
    """Release notes and version strings must stay data. A workflow expression
    inside ``run`` is substituted into the script before the shell parses it,
    so CHANGELOG text could otherwise run in a job with write permissions."""
    for name in ("release.yaml", "promote-release.yaml"):
        for job_name, job in _workflow(name)["jobs"].items():
            for step in job.get("steps", []):
                assert "${{" not in step.get("run", ""), (
                    name,
                    job_name,
                    step.get("name"),
                )

    prepare = _workflow("release.yaml")["jobs"]["prepare"]
    assert set(prepare["outputs"]) == {"version"}


def test_releases_start_as_prereleases_awaiting_signature_quorum() -> None:
    """Tag pushes must not publish a release users can see via
    releases/latest before the trusted signature quorum exists; promotion
    happens in promote-release.yaml once signatures land on main."""
    release_jobs = _workflow("release.yaml")["jobs"]
    create_release = next(
        step
        for step in release_jobs["create-release"]["steps"]
        if step["name"] == "Create Release"
    )

    assert "--prerelease" in create_release["run"]
    assert "Awaiting signature quorum" in create_release["run"]

    # The old tag-checkout cross-check never saw local-first signatures
    # (they are committed after the tag commit); the check now lives in
    # verify-release.sh, run by the promotion gate from main.
    manifest_steps = release_jobs["generate-manifest"]["steps"]
    assert all(
        step.get("name") != "Verify against pre-signed local manifests"
        for step in manifest_steps
    )


def test_promote_release_gates_publication_on_signature_quorum() -> None:
    # Annotate with non-str keys: YAML parses the bare `on` key as boolean True.
    workflow: dict[Any, Any] = yaml.safe_load(
        (WORKFLOWS / "promote-release.yaml").read_text(encoding="utf-8")
    )

    triggers = workflow[True]
    assert triggers["push"]["branches"] == ["main"]
    assert triggers["push"]["paths"] == ["signatures/**"]
    assert "workflow_dispatch" in triggers
    # Race guard: signatures pushed before the Release workflow creates the
    # pre-release (observed with 0.39.1) must still promote once it exists.
    # Pushes made by the /fast-forward action's GITHUB_TOKEN never trigger the
    # push event (0.39.1 and 0.39.2 signature PRs), so the completion of that
    # workflow must re-check as well.
    assert triggers["workflow_run"]["workflows"] == ["Release", "Fast-forward merge"]
    assert triggers["workflow_run"]["types"] == ["completed"]

    assert workflow["concurrency"]["group"] == "promote-release"
    assert workflow["permissions"] == {"contents": "read"}

    job = workflow["jobs"]["promote"]
    assert job["permissions"] == {"contents": "write", "packages": "write"}
    assert job["if"] == (
        "github.event_name != 'workflow_run' "
        "|| github.event.workflow_run.conclusion == 'success'"
    )

    checkout = next(
        step
        for step in job["steps"]
        if step.get("uses", "").startswith("actions/checkout")
    )
    assert checkout["with"]["fetch-depth"] == 0

    promote = next(
        step for step in job["steps"] if step["name"] == "Promote signed pre-releases"
    )
    assert promote["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert promote["env"]["GH_REPO"] == "${{ github.repository }}"
    run = promote["run"]
    # Full verification (signatures, installer quorum, digests) gates the flip.
    assert './scripts/verify-release.sh "$version" --require-installer' in run
    assert "--write-verified-manifest" in run
    assert "--prerelease=false" in run
    # Insufficient signatures leave the pre-release untouched without failing.
    assert "leaving as pre-release" in run
    # Promoting an old patch release must not steal `latest` from a newer one.
    assert "sort -V" in run
    # Stable Docker tags are created only after the quorum verified the
    # manifest, and before the release becomes visible.
    verify_at = run.index("./scripts/verify-release.sh")
    retag_at = run.index('retag_images "$version"')
    flip_at = run.index("gh release edit")
    assert "docker buildx imagetools create" in run
    assert verify_at < retag_at < flip_at


def test_release_workflow_never_publishes_stable_image_tags() -> None:
    """Stable tags are published only by promote-release.yaml after the
    signature quorum; release.yaml may push the scanned candidate only."""
    release = _workflow("release.yaml")
    for job_name, job in release["jobs"].items():
        for step in job.get("steps", []):
            run = step.get("run", "")
            assert "imagetools create" not in run, (job_name, step.get("name"))
            assert not re.search(r"--tag(?!s)", run), (job_name, step.get("name"))

    export = release["jobs"]["export-image-digests"]
    assert export["permissions"] == {"contents": "read", "packages": "read"}

    candidate_tags = next(
        step
        for step in release["jobs"]["build-candidate-images"]["steps"]
        if step.get("id") == "meta"
    )["with"]["tags"]
    assert candidate_tags.strip() == (
        "type=raw,value=release-candidate-${{ github.sha }}"
    )


PROMOTE_IMAGES = [
    "directory-server",
    "directory-server-debug",
    "orderbook-watcher",
    "maker",
    "taker",
    "jmwalletd",
]


def _digest(image: str) -> str:
    return "sha256:" + format(PROMOTE_IMAGES.index(image) + 1, "x") * 64


def _manifest(skip: str | None = None, bad: str | None = None) -> str:
    lines = ["# JoinMarket NG Release Manifest", "## Docker Images"]
    for image in PROMOTE_IMAGES:
        if image == skip:
            continue
        digest = "sha256:short" if image == bad else _digest(image)
        lines.append(f"{image}-manifest: {digest}")
    return "\n".join(lines) + "\n"


def _run_promotion(
    tmp_path: Path,
    *,
    candidates: list[str],
    published: list[str],
    current_latest: str,
    manifest: str,
    docker_fail_on: str = "",
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    workflow = _workflow("promote-release.yaml")
    step = next(
        step
        for step in workflow["jobs"]["promote"]["steps"]
        if step.get("name") == "Promote signed pre-releases"
    )
    work = tmp_path / "work"
    bin_dir = tmp_path / "bin"
    (work / "scripts").mkdir(parents=True)
    bin_dir.mkdir()
    for version in candidates:
        (work / "signatures" / version).mkdir(parents=True)
    log = tmp_path / "calls.log"
    log.touch()
    (tmp_path / "manifest.txt").write_text(manifest)

    def stub(path: Path, body: str) -> None:
        path.write_text("#!/usr/bin/env bash\n" + body)
        path.chmod(0o755)

    stub(
        work / "scripts" / "verify-release.sh",
        'echo "verify $*" >> "$CALLS_LOG"\n'
        "while [ $# -gt 0 ]; do\n"
        '  [ "$1" = --write-verified-manifest ] && cp "$MANIFEST_SRC" "$2"\n'
        "  shift\n"
        "done\n",
    )
    stub(
        bin_dir / "gh",
        'args="$*"\n'
        'case "$args" in\n'
        '  *"isPrerelease and"*) printf "%s\\n" $GH_CANDIDATES ;;\n'
        '  *"isPrerelease or"*) printf "%s\\n" $GH_PUBLISHED ;;\n'
        '  *"--json tagName"*) printf "%s\\n" "$GH_CURRENT_LATEST" ;;\n'
        '  *"--json body"*) echo "notes" ;;\n'
        '  "release edit"*) echo "gh $args" >> "$CALLS_LOG" ;;\n'
        "esac\n",
    )
    stub(
        bin_dir / "docker",
        'echo "docker $*" >> "$CALLS_LOG"\n'
        '[ -n "$DOCKER_FAIL_ON" ] && [[ "$*" == *"$DOCKER_FAIL_ON"* ]] && exit 1\n'
        "exit 0\n",
    )

    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "CALLS_LOG": str(log),
        "MANIFEST_SRC": str(tmp_path / "manifest.txt"),
        "GH_CANDIDATES": " ".join(candidates),
        "GH_PUBLISHED": " ".join(published),
        "GH_CURRENT_LATEST": current_latest,
        "DOCKER_FAIL_ON": docker_fail_on,
        "RUNNER_TEMP": str(tmp_path),
        "REGISTRY": "ghcr.io",
        "GH_REPO": "Example-Org/Joinmarket-NG",
    }
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=work,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    return result, log.read_text().splitlines()


def _docker_calls(calls: list[str]) -> list[str]:
    return [call for call in calls if call.startswith("docker ")]


def test_promotion_publishes_digest_tags_before_flipping_latest(tmp_path: Path) -> None:
    result, calls = _run_promotion(
        tmp_path,
        candidates=["0.44.1"],
        published=["0.44.0", "0.43.9"],
        current_latest="0.44.0",
        manifest=_manifest(),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    docker = _docker_calls(calls)
    assert len(docker) == len(PROMOTE_IMAGES)
    for image, call in zip(PROMOTE_IMAGES, docker, strict=True):
        base = f"ghcr.io/example-org/joinmarket-ng/{image}"
        assert call == (
            f"docker buildx imagetools create --tag {base}:0.44.1 "
            f"--tag {base}:latest --tag {base}:0.44 {base}@{_digest(image)}"
        )
    assert "--write-verified-manifest" in calls[0]
    flips = [call for call in calls if call.startswith("gh release edit")]
    assert len(flips) == 1 and "--latest" in flips[0]
    assert calls.index(flips[0]) > calls.index(docker[-1])


def test_promotion_of_older_patch_keeps_latest_and_minor_tags(tmp_path: Path) -> None:
    result, calls = _run_promotion(
        tmp_path,
        candidates=["0.44.1"],
        published=["0.44.2", "0.43.9"],
        current_latest="0.44.2",
        manifest=_manifest(),
    )

    assert result.returncode == 0, result.stdout + result.stderr
    docker = _docker_calls(calls)
    assert len(docker) == len(PROMOTE_IMAGES)
    for call in docker:
        assert ":0.44.1 " in call
        assert ":latest" not in call
        assert ":0.44 " not in call
    assert any("--latest=false" in call for call in calls)


def test_promotion_requires_a_valid_digest_for_every_image(tmp_path: Path) -> None:
    for index, manifest in enumerate((_manifest(skip="maker"), _manifest(bad="taker"))):
        result, calls = _run_promotion(
            tmp_path / str(index),
            candidates=["0.44.1"],
            published=[],
            current_latest="0.44.0",
            manifest=manifest,
        )

        assert result.returncode != 0
        assert _docker_calls(calls) == []
        assert not any(call.startswith("gh release edit") for call in calls)


def test_promotion_retag_failure_blocks_only_that_release(tmp_path: Path) -> None:
    result, calls = _run_promotion(
        tmp_path,
        candidates=["0.44.2", "0.44.1"],
        published=["0.44.0"],
        current_latest="0.44.0",
        manifest=_manifest(),
        docker_fail_on="joinmarket-ng/taker:0.44.2",
    )

    assert result.returncode != 0
    flips = [call for call in calls if call.startswith("gh release edit")]
    assert len(flips) == 1
    assert flips[0].startswith("gh release edit 0.44.1")
