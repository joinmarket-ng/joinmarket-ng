#!/usr/bin/env bash
# =============================================================================
# JoinMarket NG Release Verification Script
#
# This script verifies:
# 1. GPG signatures on release manifests
# 2. Docker image digests match the signed manifest
# 3. Optionally reproduces the build to verify reproducibility
#
# Usage:
#   ./scripts/verify-release.sh <version>
#   ./scripts/verify-release.sh <version> --reproduce
#   ./scripts/verify-release.sh <version> --flatpak <bundle>
#   ./scripts/verify-release.sh <version> --write-verified-manifest <file>
#
# Requirements:
#   - gpg (GnuPG)
#   - docker with buildx (for image verification and reproduction)
#   - curl or wget
#   - git
#   - jq (for digest extraction)
#   - python3 with PyGObject (python3-gi), for Flatpak commit attestations
# =============================================================================

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"
REGISTRY="ghcr.io"
REPO="joinmarket-ng/joinmarket-ng"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

log_info() { echo -e "${GREEN}[INFO]${NC} $1"; }
log_warn() { echo -e "${YELLOW}[WARN]${NC} $1"; }
log_error() { echo -e "${RED}[ERROR]${NC} $1"; }

# Historical images excluded from strict layer reproducibility checks.
# Releases before jam-ng moved to jam-docker included a non-deterministic frontend bundle.
SKIP_VERIFY_IMAGES=("jam-ng")

# Detect current architecture in Docker format
detect_arch() {
    local arch
    arch=$(uname -m)
    case "$arch" in
        x86_64)  echo "amd64" ;;
        aarch64) echo "arm64" ;;
        armv7l)  echo "arm-v7" ;;
        *)       echo "$arch" ;;
    esac
}

extract_manifest_value() {
    local key="$1"
    local manifest_file="$2"

    awk -F': ' -v key="$key" '$1 == key { print $2; exit }' "$manifest_file"
}

download_release_asset() {
    local url="$1"
    local dest="$2"

    if command -v curl &> /dev/null; then
        curl -fsSL "$url" -o "$dest"
    elif command -v wget &> /dev/null; then
        wget -q "$url" -O "$dest"
    else
        return 1
    fi
}

verify_signer() {
    local fingerprint="$1" signature="$2" artifact="$3" status
    status=$(gpg --no-options --homedir "$VERIFY_GNUPG_HOME" --batch \
        --no-auto-key-retrieve --status-fd 1 --verify "$signature" "$artifact" 2>/dev/null) ||
        return 1

    # VALIDSIG reports the signing fingerprint and, for a subkey, its primary.
    awk -v expected="$fingerprint" '
        $1 != "[GNUPG:]" { next }
        $2 ~ /^(REVKEYSIG|EXPKEYSIG|EXPSIG|KEYREVOKED|KEYEXPIRED|SIGEXPIRED)$/ {
            unusable = 1
        }
        $2 == "VALIDSIG" {
            valid++
            primary = ($12 == "" ? $3 : $12)
        }
        END { exit !(valid == 1 && !unusable && primary == expected) }
    ' <<< "$status"
}

sha256_of_file() {
    if command -v sha256sum &> /dev/null; then
        sha256sum < "$1" | awk '{print $1}'
    elif command -v shasum &> /dev/null; then
        shasum -a 256 < "$1" | awk '{print $1}'
    else
        return 1
    fi
}

section_image_name() {
    sed -E 's/-(amd64|arm64|arm-v7)-(layers|config)$//' <<< "$1"
}

manifest_section() {
    sed -n "/^### $1\$/,/^###/{/^sha256:/p}" "$2" | sort
}

is_skipped_section() {
    local section="$1"
    local image
    image=$(section_image_name "$section")

    for skip in "${SKIP_VERIFY_IMAGES[@]}"; do
        if [[ "$image" == "$skip" ]]; then
            return 0
        fi
    done

    return 1
}

# A signer's local manifest has no published digests, only what they built. It
# supports the CI manifest when every section they signed is there unchanged and
# no published image is missing from it.
local_manifest_matches_ci() {
    local local_manifest="$1" section image sibling matches=true

    while IFS= read -r section; do
        if is_skipped_section "$section"; then
            log_warn "  Skipping local-vs-CI check for $section (currently non-deterministic)"
            continue
        fi
        if [[ -z "$(manifest_section "$section" "$local_manifest")" ]] ||
            [[ "$(manifest_section "$section" "$local_manifest")" != "$(manifest_section "$section" "$MANIFEST_FILE")" ]]; then
            log_error "  Digest mismatch for $section!"
            matches=false
        fi
        sibling="${section%-layers}-config"
        if [[ "$section" == *-layers ]] && grep -q "^### ${sibling}\$" "$MANIFEST_FILE" &&
            ! grep -q "^### ${sibling}\$" "$local_manifest"; then
            log_error "  Signer manifest has no $sibling section!"
            matches=false
        fi
    done < <(sed -n 's/^### //p' "$local_manifest")

    while IFS= read -r image; do
        is_skipped_section "$image" && continue
        if ! grep -qE "^### ${image}-(amd64|arm64|arm-v7)-layers\$" "$local_manifest"; then
            log_error "  Signer manifest does not cover $image!"
            matches=false
        fi
    done < <(sed -nE 's/^(.+)-manifest: sha256:.*$/\1/p' "$MANIFEST_FILE")

    [[ "$matches" == true ]]
}

fetch_raw_manifest() {
    local reference="$1" dest="$2"
    docker buildx imagetools inspect "$reference" --raw > "$dest" 2>/dev/null && [[ -s "$dest" ]]
}

# The published digest names an index. Follow it to each platform image and
# compare what the registry serves with the sections that were signed.
# Returns 1 on a mismatch and 2 when the registry could not be read.
verify_platform_images() {
    local image="$1" index_file="$2" ref="${REGISTRY}/${REPO}/$1"
    local platforms digest platform arch served="$WORK_DIR/platform.json" expected section

    if ! platforms=$(jq -er '.manifests | select(length > 0) | .[] | [.digest,
        .platform.os + "/" + .platform.architecture + (.platform.variant // "" | if . == "" then "" else "-" + . end)]
        | @tsv' "$index_file" 2>/dev/null); then
        log_error "  $image is not a multi-platform image index"
        return 1
    fi

    while IFS=$'\t' read -r digest platform; do
        arch="${platform#linux/}"
        [[ "$arch" == "arm64-v8" ]] && arch="arm64"
        section="${image}-${arch}"
        expected=$(manifest_section "${section}-layers" "$MANIFEST_FILE")
        if [[ -z "$expected" ]]; then
            log_error "  Published platform $platform has no layer digests in the manifest"
            return 1
        fi
        fetch_raw_manifest "${ref}@${digest}" "$served" || return 2
        if [[ "sha256:$(sha256_of_file "$served")" != "$digest" ]] ||
            [[ "$(jq -r '.layers[].digest' "$served" | sort)" != "$expected" ]]; then
            log_error "  Published $platform layers do not match the manifest"
            return 1
        fi
        expected=$(manifest_section "${section}-config" "$MANIFEST_FILE")
        if [[ -z "$expected" ]]; then
            UNCOVERED_CONFIGS=$((UNCOVERED_CONFIGS + 1))
        elif [[ "$(jq -r '.config.digest' "$served")" != "$expected" ]]; then
            log_error "  Published $platform config does not match the manifest"
            return 1
        fi
    done <<< "$platforms"
}

usage() {
    cat << EOF
Usage: $(basename "$0") <version> [options]

Verify JoinMarket NG release signatures and optionally reproduce builds.

Arguments:
  version         Release version to verify (e.g., 1.0.0)

Options:
  --reproduce         Attempt to reproduce the Docker builds locally
  --min-sigs N        Require at least N valid signatures (default: 2)
  --require-installer Fail when the release has no install.sh asset
                      (default: warn and skip for historical releases)
  --flatpak FILE      Verify a local Flatpak bundle against the release signatures.
                      FILE must be named org.joinmarketng.JamNG-<version>-x86_64.flatpak
  --require-flatpak   Fail unless the Flatpak bundle is verified; downloads the
                      release asset when --flatpak is not given
                      (default: Flatpak is reported as NOT verified)
  --skip-signatures   Skip GPG signature verification (for testing reproducibility)
  --write-verified-manifest FILE
                      After every requested check passes, write the exact manifest
                      bytes that were verified to FILE (used by the promotion
                      workflow to publish Docker tags by digest). Cannot be
                      combined with --skip-signatures
  --help              Show this help message

A trusted signer's Flatpak vote comes from a legacy <fingerprint>.flatpak.sig
over the bundle SHA-256, or from their signed manifest's flatpak-x86_64-commit
matching the OSTree commit the bundle installs (needs python3 with PyGObject).

Docker images are checked by digest (IMAGE@sha256:...) against the signed
manifest. A version tag that already exists must resolve to the same digest;
a missing version tag is fine because stable tags are only published after the
signature quorum. Unreachable registries only produce warnings, except with
--write-verified-manifest.

The --reproduce flag builds images for your current architecture only and
compares layer digests against the release manifest. Layer digests are
content-addressable and identical regardless of manifest format.

Reproduction uses Dockerfiles from the release commit to ensure strict
historical accuracy.

Examples:
  $(basename "$0") 1.0.0
  $(basename "$0") 1.0.0 --reproduce
  $(basename "$0") 1.0.0 --min-sigs 2
  $(basename "$0") 1.0.0 --flatpak ~/Downloads/org.joinmarketng.JamNG-1.0.0-x86_64.flatpak
EOF
    exit 1
}

# Parse arguments
VERSION=""
REPRODUCE=false
MIN_SIGS=2
SKIP_SIGNATURES=false
REQUIRE_INSTALLER=false
FLATPAK_FILE=""
REQUIRE_FLATPAK=false
VERIFIED_MANIFEST_OUT=""

while [[ $# -gt 0 ]]; do
    case $1 in
        --reproduce)
            REPRODUCE=true
            shift
            ;;
        --min-sigs)
            MIN_SIGS="$2"
            shift 2
            ;;
        --require-installer)
            REQUIRE_INSTALLER=true
            shift
            ;;
        --flatpak)
            if [[ $# -lt 2 || -z "$2" ]]; then
                log_error "--flatpak requires a bundle path"
                usage
            fi
            FLATPAK_FILE="$2"
            shift 2
            ;;
        --require-flatpak)
            REQUIRE_FLATPAK=true
            shift
            ;;
        --skip-signatures)
            SKIP_SIGNATURES=true
            shift
            ;;
        --write-verified-manifest)
            if [[ $# -lt 2 || -z "$2" ]]; then
                log_error "--write-verified-manifest requires a file path"
                usage
            fi
            VERIFIED_MANIFEST_OUT="$2"
            [[ "$VERIFIED_MANIFEST_OUT" == /* ]] || VERIFIED_MANIFEST_OUT="$PWD/$VERIFIED_MANIFEST_OUT"
            shift 2
            ;;
        --help|-h)
            usage
            ;;
        *)
            if [[ -z "$VERSION" ]]; then
                VERSION="$1"
            else
                log_error "Unknown argument: $1"
                usage
            fi
            shift
            ;;
    esac
done

if [[ -z "$VERSION" ]]; then
    log_error "Version is required"
    usage
fi

FLATPAK_NAME="org.joinmarketng.JamNG-${VERSION}-x86_64.flatpak"
FLATPAK_REQUESTED=false
if [[ -n "$FLATPAK_FILE" || "$REQUIRE_FLATPAK" == true ]]; then
    FLATPAK_REQUESTED=true
fi

if [[ "$FLATPAK_REQUESTED" == true && "$SKIP_SIGNATURES" == true ]]; then
    log_error "Flatpak verification cannot be combined with --skip-signatures"
    exit 1
fi

if [[ -n "$VERIFIED_MANIFEST_OUT" && "$SKIP_SIGNATURES" == true ]]; then
    log_error "--write-verified-manifest cannot be combined with --skip-signatures"
    exit 1
fi

if [[ -n "$FLATPAK_FILE" ]]; then
    if [[ "$(basename "$FLATPAK_FILE")" != "$FLATPAK_NAME" ]]; then
        log_error "Flatpak bundle must be named $FLATPAK_NAME"
        exit 1
    fi
    if [[ ! -f "$FLATPAK_FILE" || ! -r "$FLATPAK_FILE" ]]; then
        log_error "Cannot read Flatpak bundle: $FLATPAK_FILE"
        exit 1
    fi
fi

# Check for jq (required for all operations now)
if ! command -v jq &> /dev/null; then
    log_error "jq is required. Please install it."
    exit 1
fi

# Check/setup buildx builder with docker-container driver for OCI export support
# The default 'docker' driver doesn't support OCI export format
setup_buildx_builder() {
    local builder_name="jmng-verify"

    # First, check if we already have a working builder by checking the driver
    # Use awk for compatibility (grep -oP not available everywhere)
    local current_driver
    current_driver=$(docker buildx inspect 2>/dev/null | awk '/^Driver:/{print $2}' || true)

    if [[ "$current_driver" != "docker-container" ]] && \
       docker buildx inspect "$builder_name" &>/dev/null; then
        docker buildx use "$builder_name" >/dev/null 2>&1
        log_info "Using buildx builder: $builder_name"
    elif [[ "$current_driver" != "docker-container" ]]; then
        log_info "Creating buildx builder with docker-container driver..."
        log_info "The default 'docker' driver doesn't support OCI export format."
        if ! docker buildx create --name "$builder_name" --driver docker-container --use; then
            log_error "Failed to create buildx builder."
            log_error "You can manually create one with:"
            log_error "  docker buildx create --name $builder_name --driver docker-container --use"
            log_error "Or enable the containerd image store in Docker Desktop settings."
            return 1
        fi
        log_info "Created and activated buildx builder: $builder_name"
    fi

    if ! docker buildx inspect --bootstrap >/dev/null; then
        log_error "Failed to start buildx builder."
        return 1
    fi

    return 0
}

# Create temp directory for verification
WORK_DIR=$(mktemp -d)
trap 'rm -rf "$WORK_DIR"' EXIT

log_info "Verifying JoinMarket NG release $VERSION"
log_info "Working directory: $WORK_DIR"

# =============================================================================
# Step 1: Download release manifest
# =============================================================================
log_info "Downloading release manifest..."

MANIFEST_URL="https://github.com/${REPO}/releases/download/${VERSION}/release-manifest-${VERSION}.txt"
MANIFEST_FILE="$WORK_DIR/release-manifest-${VERSION}.txt"

if command -v curl &> /dev/null; then
    curl -fsSL "$MANIFEST_URL" -o "$MANIFEST_FILE" || {
        log_error "Failed to download release manifest from $MANIFEST_URL"
        exit 1
    }
elif command -v wget &> /dev/null; then
    wget -q "$MANIFEST_URL" -O "$MANIFEST_FILE" || {
        log_error "Failed to download release manifest from $MANIFEST_URL"
        exit 1
    }
else
    log_error "Neither curl nor wget found. Please install one of them."
    exit 1
fi

log_info "Downloaded release manifest"

# =============================================================================
# Step 2: Fetch and verify GPG signatures
# =============================================================================
if [[ "$SKIP_SIGNATURES" == true ]]; then
    log_warn "Skipping GPG signature verification (--skip-signatures)"
else
    log_info "Checking GPG signatures..."

    SIG_DIR="$PROJECT_ROOT/signatures/$VERSION"
    VALID_SIGS=0
    SIGNERS=()
    # Manifest bytes each fingerprint validly signed (CI or local copy), used
    # for the Flatpak commit attestation independently of the Docker checks.
    declare -A SIGNED_MANIFESTS=()

    TRUSTED_KEYS="$PROJECT_ROOT/signatures/trusted-keys.txt"
    if [[ ! -f "$TRUSTED_KEYS" || ! -r "$TRUSTED_KEYS" ]]; then
        log_error "Cannot read trusted signer list: $TRUSTED_KEYS"
        exit 1
    fi
    TRUSTED_FINGERPRINTS=()
    while read -r fingerprint; do
        TRUSTED_FINGERPRINTS+=("$fingerprint")
    done < <(awk 'length($1) == 40 && $1 ~ /^[0-9A-F]+$/ && !seen[$1]++ { print $1 }' "$TRUSTED_KEYS")
    if [[ -z "${TRUSTED_FINGERPRINTS[*]:-}" ]]; then
        log_error "No trusted signer fingerprints in $TRUSTED_KEYS"
        exit 1
    fi

    VERIFY_GNUPG_HOME="$WORK_DIR/gnupg"
    mkdir -m 700 "$VERIFY_GNUPG_HOME"

    if [[ -d "$SIG_DIR" ]]; then
        log_info "Importing trusted keys..."
        for fingerprint in "${TRUSTED_FINGERPRINTS[@]}"; do
            committed_key="$PROJECT_ROOT/signatures/pubkeys/${fingerprint}.asc"
            if [[ -f "$committed_key" ]]; then
                gpg --no-options --homedir "$VERIFY_GNUPG_HOME" --batch \
                    --import "$committed_key" 2>/dev/null ||
                    log_warn "Could not import committed key $fingerprint"
            else
                gpg --no-options --homedir "$VERIFY_GNUPG_HOME" --batch \
                    --keyserver hkps://keys.openpgp.org --recv-keys "$fingerprint" 2>/dev/null ||
                gpg --no-options --homedir "$VERIFY_GNUPG_HOME" --batch \
                    --keyserver hkps://keyserver.ubuntu.com --recv-keys "$fingerprint" 2>/dev/null ||
                    log_warn "Could not import key $fingerprint"
            fi
        done

        # Each allowlisted primary fingerprint gets at most one vote.
        for fingerprint in "${TRUSTED_FINGERPRINTS[@]}"; do
            sig_file="$SIG_DIR/$fingerprint.sig"
            [[ -f "$sig_file" ]] || continue

            log_info "Verifying signature from $fingerprint..."

            if verify_signer "$fingerprint" "$sig_file" "$MANIFEST_FILE"; then
                # Signature matches the CI manifest directly
                log_info "Valid signature from $fingerprint (verified against CI manifest)"
                VALID_SIGS=$((VALID_SIGS + 1))
                SIGNERS+=("$fingerprint")
                SIGNED_MANIFESTS["$fingerprint"]="$MANIFEST_FILE"
            else
                # Check if signer used local-first workflow (signed a local manifest)
                local_manifest="$SIG_DIR/${fingerprint}-manifest.txt"
                if [[ -f "$local_manifest" ]] && verify_signer "$fingerprint" "$sig_file" "$local_manifest"; then
                    log_info "Valid signature from $fingerprint (verified against local manifest)"
                    SIGNED_MANIFESTS["$fingerprint"]="$local_manifest"

                    # Cross-check: verify local manifest layer digests match CI manifest
                    local_match=true
                    local_commit=$(extract_manifest_value "commit" "$local_manifest")
                    ci_commit=$(extract_manifest_value "commit" "$MANIFEST_FILE")

                    if [[ -n "$local_commit" && -n "$ci_commit" && "$local_commit" != "$ci_commit" ]]; then
                        log_error "  Manifest commit mismatch!"
                        log_error "    Signer local manifest commit: $local_commit"
                        log_error "    CI release manifest commit:   $ci_commit"
                        log_error "  The signature was made for a different release commit."
                        local_match=false
                    else
                        local_manifest_matches_ci "$local_manifest" || local_match=false
                    fi

                    if $local_match; then
                        log_info "  Local manifest digests match CI manifest"
                        VALID_SIGS=$((VALID_SIGS + 1))
                        SIGNERS+=("$fingerprint")
                    else
                        log_error "  Local manifest digests do NOT match CI manifest!"
                        log_error "  The signer's local build produced different results than CI."
                    fi
                else
                    log_warn "Invalid signature from $fingerprint"
                fi
            fi
        done
    else
        log_warn "No signatures found for version $VERSION"
        log_warn "Signature directory: $SIG_DIR"
    fi

    log_info "Valid signatures: $VALID_SIGS"

    if [[ $VALID_SIGS -lt $MIN_SIGS ]]; then
        log_error "Insufficient valid signatures. Required: $MIN_SIGS, Found: $VALID_SIGS"
        log_error "This release has not been verified by enough trusted parties."
        exit 1
    fi
fi

# =============================================================================
# Step 2b: Verify installer signatures (trusted-copy update path)
# =============================================================================
# Saved installers only update through a release install.sh asset carrying a
# quorum of detached signatures. Releases that ship the asset must therefore
# also meet the installer signature quorum before they count as verified.
INSTALLER_SIGS=0
INSTALLER_SIGNERS=()
INSTALLER_CHECKED=false

if [[ "$SKIP_SIGNATURES" != true ]]; then
    INSTALLER_URL="https://github.com/${REPO}/releases/download/${VERSION}/install.sh"
    INSTALLER_FILE="$WORK_DIR/install.sh"

    if download_release_asset "$INSTALLER_URL" "$INSTALLER_FILE"; then
        INSTALLER_CHECKED=true
        log_info "Checking installer signatures..."

        # The published asset must be the installer attested by the release
        # commit; the asset itself is distribution convenience, not a trust
        # source.
        MANIFEST_COMMIT=$(extract_manifest_value "commit" "$MANIFEST_FILE")
        if [[ -n "$MANIFEST_COMMIT" ]] && \
            git -C "$PROJECT_ROOT" cat-file -e "${MANIFEST_COMMIT}:install.sh" 2>/dev/null; then
            if ! git -C "$PROJECT_ROOT" show "${MANIFEST_COMMIT}:install.sh" | \
                diff -q - "$INSTALLER_FILE" > /dev/null; then
                log_error "install.sh release asset does not match install.sh at commit $MANIFEST_COMMIT"
                exit 1
            fi
            log_info "Installer asset matches install.sh at the release commit"
        else
            log_warn "Release commit not available locally; skipping installer/commit comparison"
        fi

        for fingerprint in "${TRUSTED_FINGERPRINTS[@]}"; do
            sig_file="$SIG_DIR/$fingerprint.install.sh.sig"
            [[ -f "$sig_file" ]] || continue
            log_info "Verifying installer signature from $fingerprint..."

            if verify_signer "$fingerprint" "$sig_file" "$INSTALLER_FILE"; then
                log_info "Valid installer signature from $fingerprint"
                INSTALLER_SIGS=$((INSTALLER_SIGS + 1))
                INSTALLER_SIGNERS+=("$fingerprint")
            else
                log_warn "Invalid installer signature from $fingerprint"
            fi
        done

        log_info "Valid installer signatures: $INSTALLER_SIGS"

        if [[ $INSTALLER_SIGS -lt $MIN_SIGS ]]; then
            log_error "Insufficient valid installer signatures. Required: $MIN_SIGS, Found: $INSTALLER_SIGS"
            log_error "Saved installers refuse to update to this release until the quorum lands."
            exit 1
        fi
    elif [[ "$REQUIRE_INSTALLER" == true ]]; then
        log_error "Release $VERSION has no install.sh asset (required by --require-installer)"
        exit 1
    else
        log_warn "Release $VERSION has no install.sh asset (predates trusted installer updates)"
        log_warn "Skipping installer signature verification"
    fi
fi

# =============================================================================
# Step 2c: Verify Flatpak bundle signatures
# =============================================================================
# Each trusted fingerprint gets at most one Flatpak vote, from either:
# - a signed canonical statement binding the bundle SHA-256 to its release
#   asset name (<fp>.flatpak.sig, rebuilt locally), or
# - a manifest it validly signed for this version and release commit whose
#   flatpak-x86_64-commit equals the OSTree commit the bundle installs. The
#   bundle header outside that commit must pass strict policy checks.
FLATPAK_SIGS=0
FLATPAK_SIGNERS=()
FLATPAK_CHECKED=false
BUNDLE_COMMIT=""
BUNDLE_COMMIT_READ=false

# Prints the Flatpak commit a signed manifest attests, or nothing when it has
# none. Fails when the attestation is malformed or bound to another release.
manifest_flatpak_commit() {
    local manifest="$1" ci_commit
    if ! grep -q '^flatpak-x86_64-commit:' "$manifest"; then
        return 0
    fi
    ci_commit=$(extract_manifest_value "commit" "$MANIFEST_FILE")
    if [[ "$(grep -c '^flatpak-x86_64-commit:' "$manifest")" != 1 ]] ||
        [[ "$(grep -cE '^flatpak-x86_64-commit: [0-9a-f]{64}$' "$manifest")" != 1 ]] ||
        [[ "$(grep -c '^# Version:' "$manifest")" != 1 ]] ||
        [[ "$(extract_manifest_value "# Version" "$manifest")" != "$VERSION" ]] ||
        [[ "$(grep -c '^commit:' "$manifest")" != 1 ]] ||
        [[ -z "$ci_commit" ]] ||
        [[ "$(extract_manifest_value "commit" "$manifest")" != "$ci_commit" ]]; then
        return 1
    fi
    extract_manifest_value "flatpak-x86_64-commit" "$manifest"
}

# Reads the OSTree commit installed by the bundle once, after the header passes
# scripts/flatpak-bundle-commit.py (needs python3 with PyGObject).
read_bundle_commit() {
    local python output status
    if [[ "$BUNDLE_COMMIT_READ" == true ]]; then
        [[ -n "$BUNDLE_COMMIT" ]]
        return
    fi
    BUNDLE_COMMIT_READ=true
    for python in python3 /usr/bin/python3; do
        command -v "$python" &> /dev/null || continue
        status=0
        output=$("$python" "$SCRIPT_DIR/flatpak-bundle-commit.py" "$FLATPAK_FILE") || status=$?
        if [[ $status -eq 3 ]]; then
            continue
        fi
        if [[ $status -eq 0 && "$output" =~ ^[0-9a-f]{64}$ ]]; then
            BUNDLE_COMMIT="$output"
            log_info "Flatpak bundle installs OSTree commit $BUNDLE_COMMIT"
            return 0
        fi
        log_error "Flatpak bundle failed header checks; manifest attestations cannot count"
        return 1
    done
    log_warn "python3 with PyGObject (python3-gi) is required to check manifest Flatpak attestations"
    return 1
}

if [[ "$FLATPAK_REQUESTED" == true ]]; then
    if [[ -z "$FLATPAK_FILE" ]]; then
        FLATPAK_FILE="$WORK_DIR/$FLATPAK_NAME"
        FLATPAK_URL="https://github.com/${REPO}/releases/download/${VERSION}/${FLATPAK_NAME}"
        log_info "Downloading Flatpak bundle..."
        if ! download_release_asset "$FLATPAK_URL" "$FLATPAK_FILE"; then
            log_error "Failed to download Flatpak bundle from $FLATPAK_URL"
            exit 1
        fi
    fi

    log_info "Checking Flatpak signatures..."
    if ! flatpak_sha=$(sha256_of_file "$FLATPAK_FILE") || [[ ! "$flatpak_sha" =~ ^[0-9a-f]{64}$ ]]; then
        log_error "Could not compute SHA-256 of $FLATPAK_FILE (need sha256sum or shasum)"
        exit 1
    fi

    FLATPAK_STATEMENT="$WORK_DIR/flatpak-statement.txt"
    printf '%s  %s\n' "$flatpak_sha" "$FLATPAK_NAME" > "$FLATPAK_STATEMENT"

    for fingerprint in "${TRUSTED_FINGERPRINTS[@]}"; do
        sig_file="$SIG_DIR/$fingerprint.flatpak.sig"
        if [[ -f "$sig_file" ]]; then
            log_info "Verifying Flatpak signature from $fingerprint..."
            if verify_signer "$fingerprint" "$sig_file" "$FLATPAK_STATEMENT"; then
                log_info "Valid Flatpak signature from $fingerprint"
                FLATPAK_SIGS=$((FLATPAK_SIGS + 1))
                FLATPAK_SIGNERS+=("$fingerprint")
                continue
            fi
            log_warn "Invalid Flatpak signature from $fingerprint"
        fi

        signed_manifest="${SIGNED_MANIFESTS[$fingerprint]:-}"
        [[ -n "$signed_manifest" ]] || continue
        if ! attested_commit=$(manifest_flatpak_commit "$signed_manifest"); then
            log_warn "Manifest signed by $fingerprint has an invalid Flatpak attestation for $VERSION"
            continue
        fi
        [[ -n "$attested_commit" ]] || continue
        read_bundle_commit || continue

        if [[ "$attested_commit" == "$BUNDLE_COMMIT" ]]; then
            log_info "Flatpak commit matches the manifest signed by $fingerprint"
            FLATPAK_SIGS=$((FLATPAK_SIGS + 1))
            FLATPAK_SIGNERS+=("$fingerprint")
        else
            log_warn "Flatpak commit does not match the manifest signed by $fingerprint"
            log_warn "  Signed: $attested_commit"
        fi
    done

    log_info "Valid Flatpak signatures: $FLATPAK_SIGS"

    if [[ $FLATPAK_SIGS -lt $MIN_SIGS ]]; then
        log_error "Insufficient valid Flatpak signatures. Required: $MIN_SIGS, Found: $FLATPAK_SIGS"
        log_error "The Flatpak bundle has not been verified by enough trusted parties."
        exit 1
    fi
    FLATPAK_CHECKED=true
fi

# =============================================================================
# Step 3: Verify Docker image digests from registry
# =============================================================================
log_info "Verifying Docker image manifest digests from registry..."

# Extract manifest digests from manifest file
declare -A EXPECTED_MANIFEST_DIGESTS
while IFS=': ' read -r key value || [[ -n "$key" ]]; do
    # Skip comments and non-digest lines
    [[ "$key" =~ ^#.*$ || -z "$value" ]] && continue
    [[ "$key" == "commit" || "$key" == "source_date_epoch" ]] && continue

    if [[ "$key" =~ -manifest$ && "$value" =~ ^sha256: ]]; then
        EXPECTED_MANIFEST_DIGESTS["$key"]="$value"
    fi
done < "$MANIFEST_FILE"

DIGEST_ERRORS=0
UNREACHABLE=0
UNCOVERED_CONFIGS=0

for key in "${!EXPECTED_MANIFEST_DIGESTS[@]}"; do
    expected="${EXPECTED_MANIFEST_DIGESTS[$key]}"
    # Extract image name from key (remove -manifest suffix)
    image="${key%-manifest}"

    image_ref="${REGISTRY}/${REPO}/${image}"
    log_info "Checking $image..."

    # Stable tags only exist after the signature quorum, so the signed digest
    # is the primary reference and the version tag is checked when present.
    if fetch_raw_manifest "${image_ref}@${expected}" "$WORK_DIR/index.json"; then
        actual="sha256:$(sha256_of_file "$WORK_DIR/index.json")"
        if [[ "$actual" == "$expected" ]]; then
            log_info "  Manifest digest matches: $expected"
            platform_status=0
            is_skipped_section "$image" ||
                verify_platform_images "$image" "$WORK_DIR/index.json" || platform_status=$?
            case "$platform_status" in
                0) log_info "  Published platform images match the manifest" ;;
                2)
                    log_warn "  Could not read the platform images of ${image_ref} from registry"
                    UNREACHABLE=$((UNREACHABLE + 1))
                    ;;
                *) DIGEST_ERRORS=$((DIGEST_ERRORS + 1)) ;;
            esac
        else
            log_error "  Manifest digest mismatch for ${image_ref}@${expected}!"
            log_error "    Expected: $expected"
            log_error "    Actual:   $actual"
            DIGEST_ERRORS=$((DIGEST_ERRORS + 1))
        fi
    else
        log_warn "  Could not fetch ${image_ref}@${expected} from registry"
        log_warn "  Image may not exist or you may need to authenticate"
        UNREACHABLE=$((UNREACHABLE + 1))
    fi

    if tag_actual=$(docker buildx imagetools inspect "${image_ref}:${VERSION}" --raw 2>/dev/null | \
                    sha256sum | cut -d' ' -f1 | sed 's/^/sha256:/') && [[ -n "$tag_actual" ]]; then
        if [[ "$tag_actual" == "$expected" ]]; then
            log_info "  Tag ${VERSION} matches signed digest"
        else
            log_error "  Tag ${image_ref}:${VERSION} does not match the signed digest!"
            log_error "    Expected: $expected"
            log_error "    Actual:   $tag_actual"
            DIGEST_ERRORS=$((DIGEST_ERRORS + 1))
        fi
    else
        log_info "  Tag ${VERSION} not published (yet); checked by digest only"
    fi
done

if [[ $DIGEST_ERRORS -gt 0 ]]; then
    log_error "Found $DIGEST_ERRORS digest mismatches!"
    exit 1
fi

if [[ $UNREACHABLE -gt 0 && -n "$VERIFIED_MANIFEST_OUT" ]]; then
    log_error "$UNREACHABLE image(s) could not be checked in the registry; not writing a verified manifest."
    exit 1
fi

if [[ $UNCOVERED_CONFIGS -gt 0 ]]; then
    log_warn "This release predates signed image configs: entrypoint, user and environment"
    log_warn "of the published images were not compared with a signer's build."
fi

# =============================================================================
# Step 4: Optionally reproduce the build (current architecture only)
# =============================================================================
REPRODUCE_ERRORS=0
REPRODUCE_SUCCESS=0

if [[ "$REPRODUCE" == true ]]; then
    # Ensure buildx builder supports OCI export
    if ! setup_buildx_builder; then
        exit 1
    fi

    # Detect current architecture
    CURRENT_ARCH=$(detect_arch)
    case "$CURRENT_ARCH" in
        amd64)  PLATFORM="linux/amd64" ;;
        arm64)  PLATFORM="linux/arm64" ;;
        arm-v7) PLATFORM="linux/arm/v7" ;;
        *)
            log_error "Unsupported architecture: $CURRENT_ARCH"
            exit 1
            ;;
    esac

    log_info "Reproducing Docker builds for $CURRENT_ARCH..."
    log_info "Comparing layer digests (content-addressable, format-independent)"

    # Extract commit and SOURCE_DATE_EPOCH from manifest
    COMMIT=$(grep "^commit:" "$MANIFEST_FILE" | cut -d' ' -f2)
    SOURCE_DATE_EPOCH=$(grep "^source_date_epoch:" "$MANIFEST_FILE" | cut -d' ' -f2)

    if [[ -z "$COMMIT" || -z "$SOURCE_DATE_EPOCH" ]]; then
        log_error "Could not extract commit or SOURCE_DATE_EPOCH from manifest"
        exit 1
    fi

    log_info "Commit: $COMMIT"
    log_info "SOURCE_DATE_EPOCH: $SOURCE_DATE_EPOCH"
    log_info "Platform: $PLATFORM"

    # Resolve build ref to mirror CI's ${{ github.ref_name }} (the tag for a
    # release build). jmcore/setup.py reads JOINMARKET_BUILD_COMMIT/REF and
    # writes _build_info.py into the wheel; without these args the resulting
    # /root/.local layer diverges from CI. Prefer a tag pointing at COMMIT
    # (release case), fall back to VERSION as supplied on the command line.
    BUILD_REF=$(git -C "$PROJECT_ROOT" tag --points-at "$COMMIT" | head -n 1)
    if [[ -z "$BUILD_REF" ]]; then
        BUILD_REF="$VERSION"
    fi
    log_info "Build ref: $BUILD_REF"

    # Use git worktree from local repo (faster and more secure than cloning)
    # This uses locally verified code instead of trusting remote blindly
    REPO_DIR="$WORK_DIR/repo"

    # Check if commit exists locally
    if ! git -C "$PROJECT_ROOT" cat-file -e "$COMMIT^{commit}" 2>/dev/null; then
        log_error "Commit $COMMIT not found locally."
        log_error "Please fetch it first: git fetch origin"
        log_error "Or fetch the specific tag: git fetch origin tag $VERSION"
        exit 1
    fi

    # Create worktree at the specific commit
    log_info "Creating git worktree at commit $COMMIT..."
    git -C "$PROJECT_ROOT" worktree add --detach "$REPO_DIR" "$COMMIT"
    # Clean up worktree on exit
    trap "rm -rf '$WORK_DIR'; git -C '$PROJECT_ROOT' worktree remove --force '$REPO_DIR' 2>/dev/null || true" EXIT

    cd "$REPO_DIR"

    # Build images for current architecture only
    # Images and their corresponding targets (must match CI workflow matrix)
    IMAGES=("directory-server" "directory-server-debug" "maker" "taker" "orderbook-watcher" "jmwalletd")
    DOCKERFILES=("./directory_server/Dockerfile" "./directory_server/Dockerfile" "./maker/Dockerfile" "./taker/Dockerfile" "./orderbook_watcher/Dockerfile" "./jmwalletd/Dockerfile")
    TARGETS=("production" "debug" "" "" "" "jmwalletd")  # Empty string means no --target (uses default)

    # Create OCI output directory
    OCI_DIR="$WORK_DIR/oci"
    mkdir -p "$OCI_DIR"

    for i in "${!IMAGES[@]}"; do
        image="${IMAGES[$i]}"
        dockerfile="${DOCKERFILES[$i]}"
        target="${TARGETS[$i]}"
        layers_key="${image}-${CURRENT_ARCH}-layers"

        log_info "Building $image for $PLATFORM..."

        # Build to OCI tar format
        OCI_TAR="$OCI_DIR/${image}.tar"
        OCI_EXTRACT="$OCI_DIR/${image}"
        mkdir -p "$OCI_EXTRACT"

        # Build command with optional --target
        # Use rewrite-timestamp to clamp file timestamps to SOURCE_DATE_EPOCH for reproducibility
        BUILD_CMD=(docker buildx build
            --file "$dockerfile"
            --build-arg SOURCE_DATE_EPOCH="$SOURCE_DATE_EPOCH"
            --build-arg VERSION="$VERSION"
            --build-arg JOINMARKET_BUILD_COMMIT="$COMMIT"
            --build-arg JOINMARKET_BUILD_REF="$BUILD_REF"
            --platform "$PLATFORM"
            --output "type=oci,dest=${OCI_TAR},rewrite-timestamp=true"
            --no-cache)
        if [[ -n "$target" ]]; then
            BUILD_CMD+=(--target "$target")
        fi

        if ! SOURCE_DATE_EPOCH="$SOURCE_DATE_EPOCH" "${BUILD_CMD[@]}" \
            . 2>&1 | tee "$WORK_DIR/${image}-build.log"; then
            log_error "  Build failed for $image"
            REPRODUCE_ERRORS=$((REPRODUCE_ERRORS + 1))
            continue
        fi

        # Extract OCI tar and get layer digests
        tar -xf "$OCI_TAR" -C "$OCI_EXTRACT"

        # Get the manifest digest from OCI index.json
        manifest_digest=$(jq -r '.manifests[0].digest' "$OCI_EXTRACT/index.json")
        manifest_file="$OCI_EXTRACT/blobs/sha256/${manifest_digest#sha256:}"

        # Extract layer digests from the manifest
        built_layers=$(jq -r '.layers[].digest' "$manifest_file" | sort)
        built_layers_file="$WORK_DIR/${image}-built-layers.txt"
        echo "$built_layers" > "$built_layers_file"
        built_config=$(jq -r '.config.digest' "$manifest_file")
        expected_config=$(sed -n "/^### ${image}-${CURRENT_ARCH}-config\$/,/^###/{/^sha256:/p}" "$MANIFEST_FILE")

        # Extract expected layers from manifest file
        # Look for section starting with "### ${image}-${CURRENT_ARCH}-layers"
        expected_layers_file="$WORK_DIR/${image}-expected-layers.txt"
        sed -n "/^### ${image}-${CURRENT_ARCH}-layers\$/,/^###/{/^sha256:/p}" "$MANIFEST_FILE" | \
            sort > "$expected_layers_file"

        # Compare layer digests
        skip_verify=false
        for skip in "${SKIP_VERIFY_IMAGES[@]}"; do
            if [[ "$image" == "$skip" ]]; then
                skip_verify=true
                break
            fi
        done

        if $skip_verify; then
            log_warn "  Skipping layer verification for $image (non-reproducible upstream build)"
            REPRODUCE_SUCCESS=$((REPRODUCE_SUCCESS + 1))
        elif [[ -n "$expected_config" && "$expected_config" != "$built_config" ]]; then
            log_error "  Image config digest mismatch (entrypoint, user or environment differ)!"
            log_error "    Expected: $expected_config"
            log_error "    Built:    $built_config"
            REPRODUCE_ERRORS=$((REPRODUCE_ERRORS + 1))
        elif [[ -s "$expected_layers_file" ]]; then
            if diff -q "$expected_layers_file" "$built_layers_file" > /dev/null 2>&1; then
                layer_count=$(wc -l < "$built_layers_file")
                log_info "  Reproduced successfully! ($layer_count layers match)"
                REPRODUCE_SUCCESS=$((REPRODUCE_SUCCESS + 1))
            else
                log_error "  Layer digest mismatch!"
                log_error "  Expected layers:"
                cat "$expected_layers_file" | sed 's/^/    /'
                log_error "  Built layers:"
                cat "$built_layers_file" | sed 's/^/    /'
                REPRODUCE_ERRORS=$((REPRODUCE_ERRORS + 1))
            fi
        else
            log_warn "  No layer digests found in manifest for $layers_key"
            log_warn "  Manifest may be old format - skipping layer comparison"
        fi

        # Clean up OCI files
        rm -rf "$OCI_TAR" "$OCI_EXTRACT"
    done
fi

# =============================================================================
# Summary
# =============================================================================
echo ""
echo "=============================================="
log_info "Verification Summary for $VERSION"
echo "=============================================="
if [[ "$SKIP_SIGNATURES" == true ]]; then
    echo "GPG signature verification: SKIPPED"
else
    echo "Valid GPG signatures: $VALID_SIGS"
    if [[ ${#SIGNERS[@]} -gt 0 ]]; then
        echo "Signers:"
        for signer in "${SIGNERS[@]}"; do
            echo "  - $signer"
        done
    fi
    if [[ "$INSTALLER_CHECKED" == true ]]; then
        echo "Valid installer signatures: $INSTALLER_SIGS"
        if [[ ${#INSTALLER_SIGNERS[@]} -gt 0 ]]; then
            echo "Installer signers:"
            for signer in "${INSTALLER_SIGNERS[@]}"; do
                echo "  - $signer"
            done
        fi
    else
        echo "Installer signature verification: SKIPPED (no install.sh asset)"
    fi
    if [[ "$FLATPAK_CHECKED" == true ]]; then
        echo "Valid Flatpak signatures: $FLATPAK_SIGS"
        echo "Flatpak signers:"
        for signer in "${FLATPAK_SIGNERS[@]}"; do
            echo "  - $signer"
        done
    fi
fi
if [[ "$FLATPAK_CHECKED" != true ]]; then
    echo "Flatpak bundle: NOT verified (use --flatpak FILE or --require-flatpak)"
fi
echo "Digest verification: PASSED"
if [[ "$REPRODUCE" == true ]]; then
    if [[ $REPRODUCE_ERRORS -gt 0 ]]; then
        echo "Reproducibility check: FAILED ($REPRODUCE_ERRORS errors, $REPRODUCE_SUCCESS succeeded)"
    else
        echo "Reproducibility check: PASSED ($REPRODUCE_SUCCESS images reproduced)"
    fi
fi
echo ""

# Fail if reproducibility was requested and failed
if [[ "$REPRODUCE" == true && $REPRODUCE_ERRORS -gt 0 ]]; then
    log_error "Reproducibility verification failed!"
    log_error "The builds could not be reproduced locally."
    log_error "Possible causes:"
    log_error "  - Different BuildKit version than CI"
    log_error "  - Platform differences"
    log_error "  - Non-deterministic build steps in Dockerfiles"
    exit 1
fi

if [[ -n "$VERIFIED_MANIFEST_OUT" ]]; then
    cp "$MANIFEST_FILE" "$VERIFIED_MANIFEST_OUT"
    log_info "Wrote verified manifest to $VERIFIED_MANIFEST_OUT"
fi

log_info "Release verification completed successfully!"
