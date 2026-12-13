#!/usr/bin/env bash
set -euo pipefail

if [[ $# != 3 || ! "$1" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ || ! "$2" =~ ^[A-F0-9]{40}$ ]]; then
    echo "Usage: $0 VERSION PRIMARY_FINGERPRINT REVIEWED_BUNDLE" >&2
    exit 1
fi

version=$1
fingerprint=$2
bundle=$3
name="org.joinmarketng.JamNG-$version-x86_64.flatpak"
if [[ "${bundle##*/}" != "$name" || ! -f "$bundle" || ! -s "$bundle" ]]; then
    echo "Expected a nonempty bundle named $name" >&2
    exit 1
fi

root=$(cd "$(dirname "$0")/.." && pwd)
directory="$root/signatures/$version"
mkdir -p "$directory"
signature="$directory/$fingerprint.flatpak.sig"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

if command -v sha256sum >/dev/null; then
    digest=$(sha256sum < "$bundle")
else
    digest=$(shasum -a 256 < "$bundle")
fi
printf '%s  %s\n' "${digest%% *}" "$name" > "$work/statement"
gpg --local-user "$fingerprint" --armor --detach-sign --output "$work/signature" "$work/statement"
gpg --verify "$work/signature" "$work/statement"
cp "$work/signature" "$signature"
echo "Review and commit $signature"
