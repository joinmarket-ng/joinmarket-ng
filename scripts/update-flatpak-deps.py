#!/usr/bin/env python3
"""Update Flatpak sources and pinned JAM Docker dependencies."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

USER_AGENT = "joinmarket-ng-dependency-updater/1.0"
JAM_REPO_URL = "https://github.com/joinmarket-webui/jam.git"
JAM_DOCKER_REPO_URL = "https://github.com/joinmarket-webui/jam-docker.git"
SECP256K1_REPO = "bitcoin-core/secp256k1"
SEMVER_NUMBER = r"(?:0|[1-9]\d*)"
SEMVER_PRERELEASE_IDENTIFIER = (
    rf"(?:{SEMVER_NUMBER}|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
)
SEMVER_BUILD_IDENTIFIER = r"[0-9A-Za-z-]+"

LIBEVENT_RE = re.compile(
    r"(?ms)(- name: libevent\b.*?url:\s*)(\S+)(\s*\n\s*sha256:\s*)([a-f0-9]+)"
)
TOR_RE = re.compile(
    r"(?ms)(- name: tor\b.*?url:\s*)(\S+)(\s*\n\s*sha256:\s*)([a-f0-9]+)"
)
LIBSODIUM_RE = re.compile(
    r"(?ms)(- name: libsodium\b.*?url:\s*)(\S+)(\s*\n\s*sha256:\s*)([a-f0-9]+)"
)
NEUTRINO_AMD64_RE = re.compile(
    r"(?ms)(url:\s*)(https://github\.com/m0wer/neutrino-api/releases/download/\S+/"
    r"neutrinod-linux-amd64)(\s*\n\s*sha256:\s*)([a-f0-9]+)"
)
NEUTRINO_ARM64_RE = re.compile(
    r"(?ms)(url:\s*)(https://github\.com/m0wer/neutrino-api/releases/download/\S+/"
    r"neutrinod-linux-arm64)(\s*\n\s*sha256:\s*)([a-f0-9]+)"
)
PYCAIRO_RE = re.compile(
    r"(?ms)(- name: pycairo\b.*?url:\s*)(\S+)(\s*\n\s*sha256:\s*)([a-f0-9]+)"
)
PYGOBJECT_RE = re.compile(
    r"(?ms)(- name: pygobject\b.*?url:\s*)(\S+)(\s*\n\s*sha256:\s*)([a-f0-9]+)"
)
FLATHUB_REFS_URL = "https://dl.flathub.org/repo/refs/heads"
FLATHUB_COMMIT_RE = re.compile(r"[a-f0-9]{64}")
MANIFEST_RUNTIME_RE = re.compile(r"(?m)^runtime:\s*(\S+)\s*$")
MANIFEST_RUNTIME_VERSION_RE = re.compile(r"(?m)^runtime-version:\s*'?([^'\s]+)'?\s*$")
MANIFEST_SDK_RE = re.compile(r"(?m)^sdk:\s*(\S+)\s*$")
MANIFEST_SDK_EXTENSIONS_RE = re.compile(
    r"(?m)^sdk-extensions:\s*\n((?:[ \t]+-[ \t]*\S+\s*\n)+)"
)
JAM_COMMIT_RE = re.compile(r"(?ms)(- name: jam-frontend\b.*?commit:\s*)([a-f0-9]+)")
SECP256K1_COMMIT_RE = re.compile(
    r"(?ms)(- name: libsecp256k1\b.*?commit:\s*)([a-f0-9]{40})"
)
JAM_PLAYWRIGHT_BASE_SERVICE_RE = re.compile(
    r"(?ms)^  jam-playwright-base:\s*\n.*?(?=^  [A-Za-z0-9][A-Za-z0-9_-]*:\s*$|\Z)"
)
JAM_DOCKER_CONTEXT_RE = re.compile(
    r"(\$\{JAM_DOCKER_CONTEXT:-https://github\.com/joinmarket-webui/"
    r"jam-docker\.git#)([a-f0-9]{40})(:standalone-ng\})"
)
JAM_DOCKER_TEST_COMMIT_RE = re.compile(
    r'(?m)^(JAM_DOCKER_COMMIT = ")([a-f0-9]{40})(")$'
)
JAM_REPO_TEST_REF_RE = re.compile(r'(?m)^(JAM_REPO_REF = ")([^"\s]+)(")$')
JAM_REPO_REF_RE = re.compile(
    r"(?m)(^\s*JAM_REPO_REF:\s*\$\{JAM_REPO_REF:-)([^}\s]+)(\}[ \t]*$)"
)
JAM_RELEASE_TAG_RE = re.compile(
    rf"^v(?P<major>{SEMVER_NUMBER})\."
    rf"(?P<minor>{SEMVER_NUMBER})\."
    rf"(?P<patch>{SEMVER_NUMBER})"
    rf"(?:-(?P<prerelease>{SEMVER_PRERELEASE_IDENTIFIER}"
    rf"(?:\.{SEMVER_PRERELEASE_IDENTIFIER})*))?"
    rf"(?:\+{SEMVER_BUILD_IDENTIFIER}(?:\.{SEMVER_BUILD_IDENTIFIER})*)?$"
)


class UpdateError(RuntimeError):
    pass


def fetch_bytes(url: str) -> bytes:
    request = Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    )
    with urlopen(request, timeout=120) as response:
        return response.read()


def fetch_text(url: str) -> str:
    return fetch_bytes(url).decode("utf-8", "replace")


def fetch_json(url: str) -> dict[str, Any]:
    return json.loads(fetch_text(url))


def sha256_url(url: str) -> str:
    request = Request(url, headers={"User-Agent": USER_AGENT})
    digest = hashlib.sha256()
    with urlopen(request, timeout=120) as response:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def latest_release(repo: str) -> dict[str, Any]:
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    data = fetch_json(url)
    if not isinstance(data, dict):
        raise UpdateError(f"Invalid response from {url}")
    return data


def pick_asset_url(
    release: dict[str, Any],
    predicate: Callable[[str], bool],
    description: str,
) -> str:
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise UpdateError("GitHub release payload has no assets array")

    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        if not isinstance(name, str):
            continue
        if not predicate(name):
            continue
        url = asset.get("browser_download_url")
        if isinstance(url, str) and url:
            return url

    raise UpdateError(f"Could not find asset: {description}")


def latest_libsodium_source_url(release: dict[str, Any]) -> str:
    try:
        return pick_asset_url(
            release,
            lambda name: (
                re.fullmatch(r"libsodium-\d+\.\d+\.\d+\.tar\.gz", name) is not None
            ),
            "libsodium source tarball",
        )
    except UpdateError:
        pass

    tag_name = release.get("tag_name")
    if isinstance(tag_name, str):
        version_match = re.fullmatch(r"(\d+\.\d+\.\d+)(?:-RELEASE)?", tag_name)
        if version_match is not None:
            version = version_match.group(1)
            return (
                "https://download.libsodium.org/libsodium/releases/"
                f"libsodium-{version}.tar.gz"
            )

    tarball_url = release.get("tarball_url")
    if isinstance(tarball_url, str) and tarball_url:
        return tarball_url

    raise UpdateError("Could not determine libsodium source tarball URL")


def latest_tor_version() -> str:
    html = fetch_text("https://dist.torproject.org/")
    versions = set(re.findall(r"tor-(\d+\.\d+\.\d+(?:\.\d+)?)\.tar\.gz", html))
    if not versions:
        raise UpdateError("Could not find Tor versions on dist.torproject.org")
    return max(
        versions, key=lambda version: tuple(int(part) for part in version.split("."))
    )


def _validate_commit(commit: str, description: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{40}", commit):
        raise UpdateError(f"Unexpected {description} commit format: {commit}")
    return commit


def latest_remote_commit(repo_url: str, ref: str, description: str) -> str:
    output = subprocess.check_output(
        ["git", "ls-remote", repo_url, ref],
        text=True,
    ).strip()
    if not output:
        raise UpdateError(f"Could not fetch latest {description} commit")
    lines = output.splitlines()
    if len(lines) != 1:
        raise UpdateError(f"Expected one {description} ref, received {len(lines)}")
    return _validate_commit(lines[0].split()[0], description)


def parse_remote_tags(output: str) -> dict[str, str]:
    refs: dict[str, str] = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) != 2:
            raise UpdateError(f"Unexpected Git tag ref: {line}")
        commit, remote_ref = parts
        refs[remote_ref] = _validate_commit(commit, "Git tag")

    tags: dict[str, str] = {}
    for remote_ref, commit in refs.items():
        if not remote_ref.startswith("refs/tags/") or remote_ref.endswith("^{}"):
            continue
        tag = remote_ref.removeprefix("refs/tags/")
        tags[tag] = refs.get(f"{remote_ref}^{{}}", commit)
    return tags


def latest_secp256k1_commit() -> str:
    release = latest_release(SECP256K1_REPO)
    tag = release.get("tag_name", "")
    if not isinstance(tag, str) or not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise UpdateError(f"Unexpected libsecp256k1 release tag: {tag}")
    output = subprocess.check_output(
        [
            "git",
            "ls-remote",
            f"https://github.com/{SECP256K1_REPO}.git",
            f"refs/tags/{tag}",
            f"refs/tags/{tag}^{{}}",
        ],
        text=True,
    )
    tags = parse_remote_tags(output)
    if set(tags) != {tag}:
        raise UpdateError(f"Could not resolve libsecp256k1 release commit: {tag}")
    return tags[tag]


def replace_secp256k1_pins(
    manifest: str, companion_files: dict[Path, str], latest: str
) -> tuple[str, dict[Path, str]]:
    """Keep shipped builds and Windows instructions on the same reviewed release."""
    latest = _validate_commit(latest, "libsecp256k1")
    matches = list(SECP256K1_COMMIT_RE.finditer(manifest))
    if len(matches) != 1:
        raise UpdateError("Expected one libsecp256k1 source in the Flatpak manifest")
    current = matches[0].group(2)
    updated_files: dict[Path, str] = {}
    for path, text in companion_files.items():
        if text.count(current) != 1:
            raise UpdateError(f"Expected one matching libsecp256k1 pin in {path}")
        updated_files[path] = text.replace(current, latest)
    updated_manifest = SECP256K1_COMMIT_RE.sub(
        lambda match: f"{match.group(1)}{latest}", manifest, count=1
    )
    return updated_manifest, updated_files


def jam_release_sort_key(
    tag: str,
) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    match = JAM_RELEASE_TAG_RE.fullmatch(tag)
    if match is None:
        raise UpdateError(f"Unexpected JAM release tag format: {tag}")

    prerelease = match.group("prerelease")
    prerelease_key: tuple[tuple[int, int | str], ...] = ()
    if prerelease is not None:
        prerelease_key = tuple(
            (0, int(part)) if part.isdigit() else (1, part)
            for part in prerelease.split(".")
        )
    return (
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch")),
        1 if prerelease is None else 0,
        prerelease_key,
    )


def latest_jam_release() -> tuple[str, str]:
    output = subprocess.check_output(
        ["git", "ls-remote", "--tags", JAM_REPO_URL],
        text=True,
    ).strip()
    tags = {
        tag: commit
        for tag, commit in parse_remote_tags(output).items()
        if JAM_RELEASE_TAG_RE.fullmatch(tag) is not None
    }
    if not tags:
        raise UpdateError("Could not find a versioned JAM release tag")
    latest_tag = max(tags, key=jam_release_sort_key)
    return latest_tag, tags[latest_tag]


def latest_jam_docker_commit() -> str:
    return latest_remote_commit(
        JAM_DOCKER_REPO_URL,
        "refs/heads/master",
        "jam-docker master",
    )


def latest_pypi_sdist(project: str) -> tuple[str, str]:
    data = fetch_json(f"https://pypi.org/pypi/{project}/json")
    urls = data.get("urls")
    if not isinstance(urls, list):
        raise UpdateError(f"PyPI payload for {project} has no urls array")
    for entry in urls:
        if not isinstance(entry, dict) or entry.get("packagetype") != "sdist":
            continue
        url = entry.get("url")
        digests = entry.get("digests")
        sha256 = digests.get("sha256") if isinstance(digests, dict) else None
        if isinstance(url, str) and isinstance(sha256, str) and sha256:
            return url, sha256
    raise UpdateError(f"Could not find a PyPI sdist for {project}")


def manifest_runtime_refs(manifest: str) -> list[str]:
    def _single(pattern: re.Pattern[str], name: str) -> str:
        match = pattern.search(manifest)
        if match is None:
            raise UpdateError(f"Could not find {name} in Flatpak manifest")
        return match.group(1)

    version = _single(MANIFEST_RUNTIME_VERSION_RE, "runtime-version")
    names = [_single(MANIFEST_RUNTIME_RE, "runtime"), _single(MANIFEST_SDK_RE, "sdk")]
    extensions = MANIFEST_SDK_EXTENSIONS_RE.search(manifest)
    if extensions is not None:
        names.extend(
            line.strip().removeprefix("-").strip()
            for line in extensions.group(1).splitlines()
            if line.strip()
        )
    return [f"runtime/{name}/x86_64/{version}" for name in names]


def validate_flathub_commit(commit: str, ref: str) -> str:
    if not FLATHUB_COMMIT_RE.fullmatch(commit):
        raise UpdateError(f"Unexpected Flathub commit format for {ref}: {commit}")
    return commit


def latest_flathub_commits(refs: list[str]) -> dict[str, str]:
    return {
        ref: validate_flathub_commit(
            fetch_text(f"{FLATHUB_REFS_URL}/{ref}").strip(), ref
        )
        for ref in refs
    }


def parse_runtime_commits(text: str) -> tuple[str, dict[str, str]]:
    header: list[str] = []
    commits: dict[str, str] = {}
    for line in text.splitlines():
        if not commits and (line.startswith("#") or not line.strip()):
            header.append(line)
            continue
        if not line.strip():
            continue
        parts = line.split()
        if len(parts) != 2:
            raise UpdateError(f"Unexpected runtime commit line: {line}")
        ref, commit = parts
        if ref in commits:
            raise UpdateError(f"Duplicate runtime ref: {ref}")
        commits[ref] = validate_flathub_commit(commit, ref)
    return "".join(f"{line}\n" for line in header), commits


def render_runtime_commits(header: str, commits: dict[str, str]) -> str:
    return header + "".join(f"{ref} {commit}\n" for ref, commit in commits.items())


def report_runtime_commits(current: dict[str, str], latest: dict[str, str]) -> bool:
    changed = False
    for ref, commit in latest.items():
        changed |= report_commit(ref, current.get(ref, "(none)"), commit)
    for ref in current.keys() - latest.keys():
        print(f"[UPDATE] {ref}")
        print("  Removed: no longer referenced by the Flatpak manifest")
        changed = True
    if not changed and list(current) != list(latest):
        print("[UPDATE] runtime ref order")
        changed = True
    return changed


def extract_url_sha(pattern: re.Pattern[str], text: str, name: str) -> tuple[str, str]:
    match = pattern.search(text)
    if not match:
        raise UpdateError(f"Could not find {name} in Flatpak manifest")
    return match.group(2), match.group(4)


def replace_url_sha(
    pattern: re.Pattern[str], text: str, url: str, sha256: str, name: str
) -> str:
    def _replacement(match: re.Match[str]) -> str:
        return f"{match.group(1)}{url}{match.group(3)}{sha256}"

    updated, count = pattern.subn(_replacement, text, count=1)
    if count != 1:
        raise UpdateError(f"Failed to update {name} in Flatpak manifest")
    return updated


def extract_jam_commit(text: str) -> str:
    match = JAM_COMMIT_RE.search(text)
    if not match:
        raise UpdateError("Could not find jam-frontend commit in Flatpak manifest")
    return match.group(2)


def replace_jam_commit(text: str, commit: str) -> str:
    def _replacement(match: re.Match[str]) -> str:
        return f"{match.group(1)}{commit}"

    updated, count = JAM_COMMIT_RE.subn(_replacement, text, count=1)
    if count != 1:
        raise UpdateError("Failed to update jam-frontend commit in Flatpak manifest")
    return updated


def extract_jam_compose_pins(text: str) -> tuple[str, str]:
    service_matches = list(JAM_PLAYWRIGHT_BASE_SERVICE_RE.finditer(text))
    if len(service_matches) != 1:
        raise UpdateError(
            "Expected one jam-playwright-base service in Compose file, "
            f"found {len(service_matches)}"
        )
    service_text = service_matches[0].group(0)

    context_matches = list(JAM_DOCKER_CONTEXT_RE.finditer(service_text))
    context_match = context_matches[0] if len(context_matches) == 1 else None
    if context_match is None:
        raise UpdateError(
            "Expected one pinned jam-docker context in jam-playwright-base service, "
            f"found {len(context_matches)}"
        )
    ref_matches = list(JAM_REPO_REF_RE.finditer(service_text))
    ref_match = ref_matches[0] if len(ref_matches) == 1 else None
    if ref_match is None:
        raise UpdateError(
            "Expected one pinned JAM repository ref in jam-playwright-base service, "
            f"found {len(ref_matches)}"
        )
    return ref_match.group(2), context_match.group(2)


def replace_jam_compose_pins(text: str, jam_ref: str, jam_docker_commit: str) -> str:
    extract_jam_compose_pins(text)
    service_match = JAM_PLAYWRIGHT_BASE_SERVICE_RE.search(text)
    if service_match is None:  # Guaranteed by extract_jam_compose_pins.
        raise UpdateError("Could not find jam-playwright-base service in Compose file")
    service_text = service_match.group(0)
    updated, ref_count = JAM_REPO_REF_RE.subn(
        lambda match: f"{match.group(1)}{jam_ref}{match.group(3)}",
        service_text,
    )
    updated, context_count = JAM_DOCKER_CONTEXT_RE.subn(
        lambda match: f"{match.group(1)}{jam_docker_commit}{match.group(3)}",
        updated,
    )
    if ref_count != 1 or context_count != 1:
        raise UpdateError("Failed to update pinned JAM dependencies in Compose file")
    return f"{text[: service_match.start()]}{updated}{text[service_match.end() :]}"


def extract_jam_test_commit(text: str) -> str:
    matches = list(JAM_DOCKER_TEST_COMMIT_RE.finditer(text))
    if len(matches) != 1:
        raise UpdateError(
            "Expected one JAM_DOCKER_COMMIT in JAM Dockerfile tests, "
            f"found {len(matches)}"
        )
    return matches[0].group(2)


def replace_jam_test_commit(text: str, commit: str) -> str:
    extract_jam_test_commit(text)
    updated, count = JAM_DOCKER_TEST_COMMIT_RE.subn(
        lambda match: f"{match.group(1)}{commit}{match.group(3)}",
        text,
    )
    if count != 1:
        raise UpdateError("Failed to update JAM_DOCKER_COMMIT in JAM Dockerfile tests")
    return updated


def extract_jam_test_ref(text: str) -> str:
    matches = list(JAM_REPO_TEST_REF_RE.finditer(text))
    if len(matches) != 1:
        raise UpdateError(
            f"Expected one JAM_REPO_REF in JAM Dockerfile tests, found {len(matches)}"
        )
    return matches[0].group(2)


def replace_jam_test_ref(text: str, jam_ref: str) -> str:
    extract_jam_test_ref(text)
    updated, count = JAM_REPO_TEST_REF_RE.subn(
        lambda match: f"{match.group(1)}{jam_ref}{match.group(3)}",
        text,
    )
    if count != 1:
        raise UpdateError("Failed to update JAM_REPO_REF in JAM Dockerfile tests")
    return updated


def report_url_sha(
    name: str, current_url: str, current_sha: str, latest_url: str, latest_sha: str
) -> bool:
    changed = current_url != latest_url or current_sha != latest_sha
    if changed:
        print(f"[UPDATE] {name}")
        if current_url != latest_url:
            print(f"  URL:    {current_url}")
            print(f"  New:    {latest_url}")
        if current_sha != latest_sha:
            print(f"  SHA256: {current_sha}")
            print(f"  New:    {latest_sha}")
    else:
        print(f"[OK] {name} is up to date")
    return changed


def report_commit(name: str, current: str, latest: str) -> bool:
    changed = current != latest
    if changed:
        print(f"[UPDATE] {name}")
        print(f"  Commit: {current}")
        print(f"  New:    {latest}")
    else:
        print(f"[OK] {name} is up to date")
    return changed


def report_jam_docker_pins(compose_commit: str, test_commit: str, latest: str) -> bool:
    changed = compose_commit != latest or test_commit != latest
    if changed:
        print("[UPDATE] jam-docker")
        if compose_commit != latest:
            print(f"  Compose commit: {compose_commit}")
            print(f"  New:            {latest}")
        if test_commit != latest:
            print(f"  Test commit:    {test_commit}")
            print(f"  New:            {latest}")
    else:
        print("[OK] jam-docker is up to date")
    return changed


def report_jam_release_pins(compose_ref: str, test_ref: str, latest: str) -> bool:
    changed = compose_ref != latest or test_ref != latest
    if changed:
        print("[UPDATE] JAM release")
        if compose_ref != latest:
            print(f"  Compose ref: {compose_ref}")
            print(f"  New:         {latest}")
        if test_ref != latest:
            print(f"  Test ref:    {test_ref}")
            print(f"  New:         {latest}")
    else:
        print("[OK] JAM release is up to date")
    return changed


def report_version(name: str, current: str, latest: str) -> bool:
    changed = current != latest
    if changed:
        print(f"[UPDATE] {name}")
        print(f"  Version: {current}")
        print(f"  New:     {latest}")
    else:
        print(f"[OK] {name} is up to date")
    return changed


def main() -> int:
    project_root = Path(__file__).resolve().parent.parent
    default_manifest_path = project_root / "flatpak" / "org.joinmarketng.JamNG.yml"
    default_compose_path = project_root / "docker-compose.yml"
    default_runtime_commits_path = project_root / "flatpak" / "runtime-commits.txt"
    default_jam_pin_test_path = project_root / "tests" / "test_jmwalletd_dockerfile.py"

    parser = argparse.ArgumentParser(
        description="Update Flatpak sources and pinned JAM Docker dependencies"
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Only check for updates without modifying files",
    )
    parser.add_argument(
        "--manifest",
        type=Path,
        default=default_manifest_path,
        help="Path to Flatpak manifest (default: flatpak/org.joinmarketng.JamNG.yml)",
    )
    parser.add_argument(
        "--compose",
        type=Path,
        default=default_compose_path,
        help="Path to Compose file containing JAM pins (default: docker-compose.yml)",
    )
    parser.add_argument(
        "--runtime-commits",
        type=Path,
        default=default_runtime_commits_path,
        help="Path to pinned Flathub runtime commits (default: flatpak/runtime-commits.txt)",
    )
    parser.add_argument(
        "--jam-pin-test",
        type=Path,
        default=default_jam_pin_test_path,
        help=(
            "Path to the test containing JAM_REPO_REF and JAM_DOCKER_COMMIT "
            "(default: tests/test_jmwalletd_dockerfile.py)"
        ),
    )
    args = parser.parse_args()

    manifest_path = args.manifest
    if not manifest_path.is_file():
        raise UpdateError(f"Flatpak manifest not found: {manifest_path}")
    compose_path = args.compose
    if not compose_path.is_file():
        raise UpdateError(f"Compose file not found: {compose_path}")
    runtime_commits_path = args.runtime_commits
    if not runtime_commits_path.is_file():
        raise UpdateError(f"Runtime commits file not found: {runtime_commits_path}")
    jam_pin_test_path = args.jam_pin_test
    if not jam_pin_test_path.is_file():
        raise UpdateError(f"JAM Docker pin test not found: {jam_pin_test_path}")

    manifest_text = manifest_path.read_text(encoding="utf-8")
    runtime_commits_header, current_runtime_commits = parse_runtime_commits(
        runtime_commits_path.read_text(encoding="utf-8")
    )
    compose_text = compose_path.read_text(encoding="utf-8")
    jam_pin_test_text = jam_pin_test_path.read_text(encoding="utf-8")

    current_libevent_url, current_libevent_sha = extract_url_sha(
        LIBEVENT_RE, manifest_text, "libevent"
    )
    current_tor_url, current_tor_sha = extract_url_sha(TOR_RE, manifest_text, "tor")
    current_libsodium_url, current_libsodium_sha = extract_url_sha(
        LIBSODIUM_RE, manifest_text, "libsodium"
    )
    current_neutrino_amd64_url, current_neutrino_amd64_sha = extract_url_sha(
        NEUTRINO_AMD64_RE,
        manifest_text,
        "neutrino-api (amd64)",
    )
    current_neutrino_arm64_url, current_neutrino_arm64_sha = extract_url_sha(
        NEUTRINO_ARM64_RE,
        manifest_text,
        "neutrino-api (arm64)",
    )
    current_pycairo_url, current_pycairo_sha = extract_url_sha(
        PYCAIRO_RE, manifest_text, "pycairo"
    )
    current_pygobject_url, current_pygobject_sha = extract_url_sha(
        PYGOBJECT_RE, manifest_text, "pygobject"
    )
    current_jam_commit = extract_jam_commit(manifest_text)
    current_jam_ref, current_jam_docker_commit = extract_jam_compose_pins(compose_text)
    current_jam_test_ref = extract_jam_test_ref(jam_pin_test_text)
    current_jam_test_commit = extract_jam_test_commit(jam_pin_test_text)

    native_pin_files = {
        path: path.read_text(encoding="utf-8")
        for path in (
            project_root / ".github/workflows/ci.yaml",
            project_root / "docs/install-advanced.md",
        )
    }
    latest_secp256k1 = latest_secp256k1_commit()
    native_manifest, updated_native_pin_files = replace_secp256k1_pins(
        manifest_text, native_pin_files, latest_secp256k1
    )
    current_secp256k1 = SECP256K1_COMMIT_RE.findall(manifest_text)[0][1]

    libevent_release = latest_release("libevent/libevent")
    latest_libevent_url = pick_asset_url(
        libevent_release,
        lambda name: name.startswith("libevent-") and name.endswith(".tar.gz"),
        "libevent source tarball",
    )
    latest_libevent_sha = sha256_url(latest_libevent_url)

    latest_tor = latest_tor_version()
    latest_tor_url = f"https://dist.torproject.org/tor-{latest_tor}.tar.gz"
    latest_tor_sha = sha256_url(latest_tor_url)

    libsodium_release = latest_release("jedisct1/libsodium")
    latest_libsodium_url = latest_libsodium_source_url(libsodium_release)
    latest_libsodium_sha = sha256_url(latest_libsodium_url)

    neutrino_release = latest_release("m0wer/neutrino-api")
    latest_neutrino_amd64_url = pick_asset_url(
        neutrino_release,
        lambda name: name == "neutrinod-linux-amd64",
        "neutrino-api linux amd64 binary",
    )
    latest_neutrino_arm64_url = pick_asset_url(
        neutrino_release,
        lambda name: name == "neutrinod-linux-arm64",
        "neutrino-api linux arm64 binary",
    )
    latest_neutrino_amd64_sha = sha256_url(latest_neutrino_amd64_url)
    latest_neutrino_arm64_sha = sha256_url(latest_neutrino_arm64_url)

    latest_pycairo_url, latest_pycairo_sha = latest_pypi_sdist("pycairo")
    latest_pygobject_url, latest_pygobject_sha = latest_pypi_sdist("PyGObject")
    latest_runtime_commits = latest_flathub_commits(
        manifest_runtime_refs(manifest_text)
    )

    latest_jam_ref, latest_jam_commit = latest_jam_release()
    latest_jam_docker = latest_jam_docker_commit()

    changed = [
        report_commit(
            "libsecp256k1 (validate native and binding compatibility before release)",
            current_secp256k1,
            latest_secp256k1,
        ),
        report_url_sha(
            "libevent",
            current_libevent_url,
            current_libevent_sha,
            latest_libevent_url,
            latest_libevent_sha,
        ),
        report_url_sha(
            "tor", current_tor_url, current_tor_sha, latest_tor_url, latest_tor_sha
        ),
        report_url_sha(
            "libsodium",
            current_libsodium_url,
            current_libsodium_sha,
            latest_libsodium_url,
            latest_libsodium_sha,
        ),
        report_url_sha(
            "neutrino-api (amd64)",
            current_neutrino_amd64_url,
            current_neutrino_amd64_sha,
            latest_neutrino_amd64_url,
            latest_neutrino_amd64_sha,
        ),
        report_url_sha(
            "neutrino-api (arm64)",
            current_neutrino_arm64_url,
            current_neutrino_arm64_sha,
            latest_neutrino_arm64_url,
            latest_neutrino_arm64_sha,
        ),
        report_url_sha(
            "pycairo",
            current_pycairo_url,
            current_pycairo_sha,
            latest_pycairo_url,
            latest_pycairo_sha,
        ),
        report_url_sha(
            "PyGObject",
            current_pygobject_url,
            current_pygobject_sha,
            latest_pygobject_url,
            latest_pygobject_sha,
        ),
        report_runtime_commits(current_runtime_commits, latest_runtime_commits),
        report_jam_release_pins(
            current_jam_ref,
            current_jam_test_ref,
            latest_jam_ref,
        ),
        report_commit("JAM Flatpak source", current_jam_commit, latest_jam_commit),
        report_jam_docker_pins(
            current_jam_docker_commit,
            current_jam_test_commit,
            latest_jam_docker,
        ),
    ]
    updates_needed = sum(1 for item in changed if item)

    if args.check:
        if updates_needed:
            print(f"[WARN] {updates_needed} external dependency update(s) available")
            return 1
        print("[INFO] External dependencies are up to date")
        return 0

    if updates_needed == 0:
        print("[INFO] No external dependency updates needed")
        return 0

    updated_manifest = native_manifest
    updated_manifest = replace_url_sha(
        LIBEVENT_RE,
        updated_manifest,
        latest_libevent_url,
        latest_libevent_sha,
        "libevent",
    )
    updated_manifest = replace_url_sha(
        TOR_RE, updated_manifest, latest_tor_url, latest_tor_sha, "tor"
    )
    updated_manifest = replace_url_sha(
        LIBSODIUM_RE,
        updated_manifest,
        latest_libsodium_url,
        latest_libsodium_sha,
        "libsodium",
    )
    updated_manifest = replace_url_sha(
        NEUTRINO_AMD64_RE,
        updated_manifest,
        latest_neutrino_amd64_url,
        latest_neutrino_amd64_sha,
        "neutrino-api (amd64)",
    )
    updated_manifest = replace_url_sha(
        NEUTRINO_ARM64_RE,
        updated_manifest,
        latest_neutrino_arm64_url,
        latest_neutrino_arm64_sha,
        "neutrino-api (arm64)",
    )
    updated_manifest = replace_url_sha(
        PYCAIRO_RE,
        updated_manifest,
        latest_pycairo_url,
        latest_pycairo_sha,
        "pycairo",
    )
    updated_manifest = replace_url_sha(
        PYGOBJECT_RE,
        updated_manifest,
        latest_pygobject_url,
        latest_pygobject_sha,
        "pygobject",
    )
    updated_manifest = replace_jam_commit(updated_manifest, latest_jam_commit)
    updated_compose = replace_jam_compose_pins(
        compose_text,
        latest_jam_ref,
        latest_jam_docker,
    )
    updated_jam_pin_test = replace_jam_test_commit(
        jam_pin_test_text,
        latest_jam_docker,
    )
    updated_jam_pin_test = replace_jam_test_ref(
        updated_jam_pin_test,
        latest_jam_ref,
    )

    manifest_path.write_text(updated_manifest, encoding="utf-8")
    compose_path.write_text(updated_compose, encoding="utf-8")
    runtime_commits_path.write_text(
        render_runtime_commits(runtime_commits_header, latest_runtime_commits),
        encoding="utf-8",
    )
    jam_pin_test_path.write_text(updated_jam_pin_test, encoding="utf-8")
    for path, text in updated_native_pin_files.items():
        path.write_text(text, encoding="utf-8")
    print(f"[INFO] Applied {updates_needed} external dependency update(s)")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except UpdateError as error:
        print(f"[ERROR] {error}", file=sys.stderr)
        raise SystemExit(2)
