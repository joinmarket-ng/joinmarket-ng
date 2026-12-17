#!/usr/bin/env bash
# =============================================================================
# JoinMarket NG Reproducible Flatpak Build
#
# Builds the x86_64 JAM NG Flatpak from a clean `git archive` of one commit.
# Everything that changes the exported OSTree commit is pinned by that commit:
# the flatpak/flatpak-builder toolchain (flatpak/builder.Dockerfile), the
# Flathub runtimes (flatpak/runtime-commits.txt), the sources (the Flatpak
# manifest) and SOURCE_DATE_EPOCH (the commit time). Independent builds of the
# same commit therefore produce the same OSTree commit checksum, which release
# manifests record as `flatpak-x86_64-commit`. The bundle file embeds its
# creation time, so the bundle bytes themselves are never reproducible.
#
# Usage:
#   ./scripts/build-flatpak.sh [--commit REV] [--version VERSION] [--output-dir DIR]
#
# Prints only the OSTree commit checksum on stdout; build output goes to stderr.
#
# Requirements:
#   - x86_64 host
#   - docker with buildx
#   - git
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
APP_ID="org.joinmarketng.JamNG"
APP_REF="app/${APP_ID}/x86_64/master"
FLATHUB_REPO_URL="https://dl.flathub.org/repo/flathub.flatpakrepo"
RUNTIME_CACHE_VOLUME="jmng-flatpak-runtimes"

# Keep stdout for the commit checksum only.
exec 3>&1 1>&2

RED='\033[0;31m'
GREEN='\033[0;32m'
NC='\033[0m'

log_info() { echo -e "${GREEN}[INFO]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

usage() {
    cat << EOF
Usage: $(basename "$0") [options]

Build the x86_64 JAM NG Flatpak reproducibly and print its OSTree commit.

Options:
  --commit REV        Git revision to build (default: HEAD). Uncommitted
                      changes are never included.
  --version VERSION   Version for the bundle file name
                      (default: __version__ from jmcore at REV)
  --output-dir DIR    Directory for org.joinmarketng.JamNG-<version>-x86_64.flatpak
                      (default: current directory)
  --help              Show this help message

The build runs unprivileged inside a container built from
flatpak/builder.Dockerfile at REV. Pinned Flathub runtimes are cached in the
Docker volume $RUNTIME_CACHE_VOLUME.
EOF
    exit 1
}

# Runs inside the builder container with the release tree at /src (read-only).
build_in_container() {
    local ref pinned_commit installed ostree_commit

    export FLATPAK_USER_DIR=/var/cache/jmng-flatpak
    flatpak remote-add --user --if-not-exists flathub "$FLATHUB_REPO_URL"

    while read -r ref pinned_commit; do
        [[ -z "$ref" || "$ref" == \#* ]] && continue
        if [[ ! "$pinned_commit" =~ ^[0-9a-f]{64}$ ]]; then
            log_error "Invalid pinned commit for $ref in flatpak/runtime-commits.txt"
            exit 1
        fi
        installed=$(flatpak info --user --show-commit "$ref" 2>/dev/null || true)
        if [[ -z "$installed" ]]; then
            log_info "Installing $ref"
            flatpak install --user --noninteractive --no-related flathub "$ref"
            installed=$(flatpak info --user --show-commit "$ref")
        fi
        if [[ "$installed" != "$pinned_commit" ]]; then
            log_info "Deploying $ref at pinned commit $pinned_commit"
            flatpak update --user --noninteractive --no-related --commit="$pinned_commit" "$ref"
            installed=$(flatpak info --user --show-commit "$ref")
        fi
        if [[ "$installed" != "$pinned_commit" ]]; then
            log_error "$ref is at $installed, expected pinned commit $pinned_commit"
            exit 1
        fi
    done < /src/flatpak/runtime-commits.txt

    # An explicit subject and empty body keep the flatpak version out of the commit.
    cd /src
    flatpak-builder \
        --user \
        --force-clean \
        --disable-rofiles-fuse \
        --override-source-date-epoch="$SOURCE_DATE_EPOCH" \
        --state-dir="$HOME/state" \
        --repo="$HOME/repo" \
        --subject="Export ${APP_ID}" \
        --body="" \
        --arch=x86_64 \
        "$HOME/build" \
        "flatpak/${APP_ID}.yml"

    ostree_commit=$(cat "$HOME/repo/refs/heads/$APP_REF")
    flatpak build-bundle --arch=x86_64 "$HOME/repo" /out/bundle.flatpak "$APP_ID"
    echo "$ostree_commit" > /out/commit
}

if [[ "${1:-}" == "--in-container" ]]; then
    build_in_container
    exit 0
fi

REV="HEAD"
VERSION=""
OUTPUT_DIR="$PWD"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --commit|--version|--output-dir)
            if [[ $# -lt 2 || -z "$2" ]]; then
                log_error "Missing value for $1"
                usage
            fi
            case "$1" in
                --commit) REV="$2" ;;
                --version) VERSION="$2" ;;
                --output-dir) OUTPUT_DIR="$2" ;;
            esac
            shift 2
            ;;
        --help|-h)
            usage
            ;;
        *)
            log_error "Unknown argument: $1"
            usage
            ;;
    esac
done

if [[ "$(uname -m)" != "x86_64" ]]; then
    log_error "The release Flatpak is x86_64 only; build it on an x86_64 host."
    exit 1
fi

for tool in docker git tar; do
    if ! command -v "$tool" &> /dev/null; then
        log_error "$tool is required. Please install it."
        exit 1
    fi
done

if ! COMMIT=$(git -C "$PROJECT_ROOT" rev-parse --verify --quiet "${REV}^{commit}"); then
    log_error "Unknown git revision: $REV"
    exit 1
fi
SOURCE_DATE_EPOCH=$(git -C "$PROJECT_ROOT" log -1 --pretty=%ct "$COMMIT")

if [[ -z "$VERSION" ]]; then
    VERSION=$(git -C "$PROJECT_ROOT" show "${COMMIT}:jmcore/src/jmcore/version.py" |
        sed -n 's/^__version__ *= *"\([^"]*\)".*/\1/p')
    if [[ -z "$VERSION" ]]; then
        log_error "Could not read the version at $COMMIT; pass --version"
        exit 1
    fi
fi

mkdir -p "$OUTPUT_DIR" "$PROJECT_ROOT/tmp"
OUTPUT_DIR="$(cd "$OUTPUT_DIR" && pwd)"
BUNDLE="$OUTPUT_DIR/${APP_ID}-${VERSION}-x86_64.flatpak"

WORK_DIR=$(mktemp -d "$PROJECT_ROOT/tmp/flatpak-build.XXXXXX")
CONTAINER_ID=""
cleanup() {
    if [[ -n "$CONTAINER_ID" ]]; then
        docker rm -f "$CONTAINER_ID" > /dev/null 2>&1 || true
    fi
    rm -rf "$WORK_DIR"
}
trap cleanup EXIT

SRC_DIR="$WORK_DIR/src"
mkdir "$SRC_DIR" "$WORK_DIR/out"
git -C "$PROJECT_ROOT" archive "$COMMIT" | tar -x -C "$SRC_DIR"

for pinned in flatpak/builder.Dockerfile flatpak/runtime-commits.txt; do
    if [[ ! -f "$SRC_DIR/$pinned" ]]; then
        log_error "$COMMIT has no $pinned (predates reproducible Flatpak builds)"
        exit 1
    fi
done

log_info "Building $APP_ID $VERSION from $COMMIT"
log_info "SOURCE_DATE_EPOCH: $SOURCE_DATE_EPOCH"

# Tag by toolchain inputs so concurrent builds of other commits cannot swap it.
BUILDER_IMAGE="jmng-flatpak-builder:$(cat "$SRC_DIR/flatpak/builder.Dockerfile" \
    "$SRC_DIR/scripts/docker-apt-install.sh" | sha256sum | cut -c1-16)"
docker buildx build --load --tag "$BUILDER_IMAGE" \
    --file "$SRC_DIR/flatpak/builder.Dockerfile" "$SRC_DIR"

# bubblewrap needs user namespaces and its own /proc inside the container;
# the build still runs as an unprivileged user without added capabilities.
CONTAINER_ID=$(docker create \
    --security-opt seccomp=unconfined \
    --security-opt apparmor=unconfined \
    --security-opt systempaths=unconfined \
    --env SOURCE_DATE_EPOCH="$SOURCE_DATE_EPOCH" \
    --volume "$RUNTIME_CACHE_VOLUME:/var/cache/jmng-flatpak" \
    --volume "$SRC_DIR:/src:ro" \
    "$BUILDER_IMAGE" \
    bash /src/scripts/build-flatpak.sh --in-container)
docker start --attach "$CONTAINER_ID"
docker cp "$CONTAINER_ID:/out/." "$WORK_DIR/out"

OSTREE_COMMIT=$(cat "$WORK_DIR/out/commit")
if [[ ! "$OSTREE_COMMIT" =~ ^[0-9a-f]{64}$ ]]; then
    log_error "Could not read the exported commit for $APP_REF"
    exit 1
fi
cp "$WORK_DIR/out/bundle.flatpak" "$BUNDLE"

log_info "Bundle: $BUNDLE"
log_info "OSTree commit: $OSTREE_COMMIT"
echo "$OSTREE_COMMIT" >&3
