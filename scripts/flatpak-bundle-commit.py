#!/usr/bin/env python3
"""Print the OSTree commit of a JAM NG Flatpak bundle after strict header checks.

A bundle is a single OSTree static delta. Its installed content is fully
determined by the target commit checksum, but the header outside that commit
can make `flatpak install` add an update remote, a runtime repository or a
different ref. This accepts only headers that `flatpak build-bundle` writes
without --repo-url, --runtime-repo or --gpg-keys for the expected ref, and
prints the commit checksum the header declares and embeds.

The header is parsed with GLib, the same parser flatpak uses.

Exit status: 0 accepted, 1 rejected, 3 PyGObject (gi) is unavailable.
"""

from __future__ import annotations

import base64
import hashlib
import re
import sys
from pathlib import Path
from typing import Any

EXPECTED_REF = "app/org.joinmarketng.JamNG/x86_64/master"
SUPERBLOCK_TYPE = "(a{sv}tayay(a{sv}aya(say)sstayay)aya(uayttay)a(yaytt))"
FLATPAK_BUNDLE_MAGIC = 0xE5890001
LITTLE_ENDIAN_MARKER = ord("l")
OPTIONAL_BYTESTRING_KEY_RE = re.compile(r"appdata|icon-[0-9]+")
EXIT_REJECTED = 1
EXIT_MISSING_GI = 3


class BundleRejected(Exception):
    pass


def _variant_bytes(variant: Any) -> bytes:
    return bytes(variant.get_data_as_bytes().get_data())


def _delta_part_keys(commit: bytes, parts: int) -> set[str]:
    name = base64.b64encode(commit).decode().rstrip("=").replace("/", "_")
    return {f"deltas/{name[:2]}/{name[2:]}/{index}" for index in range(parts)}


def bundle_commit(data: bytes) -> str:
    from gi.repository import GLib

    if sys.byteorder != "little":
        raise BundleRejected("verification requires a little-endian host")

    superblock = GLib.Variant.new_from_bytes(
        GLib.VariantType(SUPERBLOCK_TYPE), GLib.Bytes.new(data), False
    )
    if not superblock.is_normal_form():
        raise BundleRejected("bundle is not a well-formed static delta")

    header = superblock.get_child_value(0)
    from_commit = superblock.get_child_value(2)
    to_commit = _variant_bytes(superblock.get_child_value(3))
    commit = superblock.get_child_value(4)
    part_headers = superblock.get_child_value(6)

    if from_commit.n_children() != 0:
        raise BundleRejected("bundle is a delta from another commit")
    if len(to_commit) != 32:
        raise BundleRejected("bundle target commit is not a SHA-256 checksum")
    if hashlib.sha256(_variant_bytes(commit)).digest() != to_commit:
        raise BundleRejected("embedded commit does not match the target commit")
    if superblock.get_child_value(5).n_children() != 0:
        raise BundleRejected("bundle has delta prerequisites")
    if superblock.get_child_value(7).n_children() != 0:
        raise BundleRejected("bundle has fallback objects")
    if part_headers.n_children() == 0:
        raise BundleRejected("bundle has no delta parts")

    commit_metadata = commit.get_child_value(0).lookup_value(
        "xa.metadata", GLib.VariantType("s")
    )
    expected_parts = _delta_part_keys(to_commit, part_headers.n_children())
    expected_strings = {
        "ref": EXPECTED_REF,
        "collection-id": "",
        "metadata": commit_metadata.get_string() if commit_metadata else None,
    }

    seen: set[str] = set()
    for index in range(header.n_children()):
        entry = header.get_child_value(index)
        key = entry.get_child_value(0).get_string()
        value = entry.get_child_value(1).get_variant()
        value_type = value.get_type_string()
        if key in seen:
            raise BundleRejected(f"duplicate header key {key!r}")
        seen.add(key)

        if key in expected_strings:
            if value_type != "s" or value.get_string() != expected_strings[key]:
                raise BundleRejected(f"unexpected header value for {key!r}")
        elif key == "flatpak":
            if value_type != "u" or value.get_uint32() != FLATPAK_BUNDLE_MAGIC:
                raise BundleRejected("not a Flatpak bundle")
        elif key == "ostree.endianness":
            if value_type != "y" or value.get_byte() != LITTLE_ENDIAN_MARKER:
                raise BundleRejected("bundle is not little-endian")
        elif key in expected_parts:
            if value_type != "(yay)":
                raise BundleRejected(f"malformed delta part {key!r}")
        elif OPTIONAL_BYTESTRING_KEY_RE.fullmatch(key):
            if value_type != "ay":
                raise BundleRejected(f"malformed header value for {key!r}")
        else:
            raise BundleRejected(f"unexpected header key {key!r}")

    missing = (
        {"flatpak", "ostree.endianness"} | set(expected_strings) | expected_parts
    ) - seen
    if missing:
        raise BundleRejected(f"missing header keys: {', '.join(sorted(missing))}")

    return to_commit.hex()


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(f"usage: {Path(argv[0]).name} BUNDLE", file=sys.stderr)
        return 2
    try:
        import gi

        gi.require_version("GLib", "2.0")
        from gi.repository import GLib  # noqa: F401
    except (ImportError, ValueError):
        print(
            "PyGObject (python3-gi) is required to read Flatpak bundles",
            file=sys.stderr,
        )
        return EXIT_MISSING_GI
    try:
        print(bundle_commit(Path(argv[1]).read_bytes()))
    except (BundleRejected, OSError) as exc:
        print(f"Flatpak bundle rejected: {exc}", file=sys.stderr)
        return EXIT_REJECTED
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
