# GPG Signatures for JoinMarket NG Releases

This directory contains GPG signatures from trusted parties who have verified
and attested to specific releases of JoinMarket NG.

## Structure

```
signatures/
  pubkeys/
    <fingerprint>.asc      # Full GPG public keys
  <version>/
    <fingerprint>.sig      # Detached signature of the release manifest
    <fingerprint>.install.sh.sig  # Detached signature of the release installer asset
    <fingerprint>-manifest.txt  # Local manifest (local-first workflow only)
```

## How Signing Works

1. A release is created with Docker images and a release manifest
2. The release manifest contains:
   - Git commit hash
   - SOURCE_DATE_EPOCH used for reproducible builds
   - Docker image digests (sha256)
   - The OSTree commit installed by the x86_64 Flatpak bundle
3. Trusted parties independently:
   - Verify they can reproduce the same image digests and Flatpak commit from source
   - Sign the release manifest with their GPG key
   - Submit a PR with their signature

Two workflows are supported:

- **Local-first**: Build locally with `build-release.sh`, sign with
  `sign-release.sh --manifest`, push tag. CI verifies independently.
- **CI-first**: Wait for CI, then `sign-release.sh` reproduces and signs.

## Installer Signatures

The initial installer bootstrap downloads the versioned GitHub Release
`install.sh` asset. Its detached signatures are committed on `main` at
`signatures/<version>/<fingerprint>.install.sh.sig`, rather than uploaded as
release assets. A saved installer accepts only signatures made by its embedded
primary fingerprints; downloaded public-key bytes and signature filenames never
choose trusted identities.

The release signing workflow obtains `install.sh` from the Git commit attested
by the manifest and automatically writes `<fingerprint>.install.sh.sig`. CI
publishes that commit-derived `install.sh` as the release asset. A release is
ready for trusted installation only when the asset and the required installer
and manifest signature quorum are available; missing signatures fail closed.

## For Signers

See [Sign](../docs/technical/development.md#sign-a-release) for instructions on how to sign a release.

## For Verifiers

See [Verify](../docs/technical/development.md#verify-a-release) for instructions on how to verify signatures.

## Trusted Keys

| Fingerprint | Name | Since |
|-------------|------|-------|
| 1C53A412D11EF3051704419C44912E1E03005B31 | m0wer | 2026-01-17 |
| 9253062A4F92D63459085CA62D230520212A5901 | /dev/fd0 | 2026-07-13 |

`trusted-keys.txt` lists release signers for the maintainer tools. Installed
copies of `install.sh` pin their own fingerprints; editing this list alone
cannot authorize a new installer signer.

Full public keys are stored in `pubkeys/<fingerprint>.asc` for convenience.

## Trust Scope and Key Changes

The local installer's fingerprint list is the trust anchor. Verification does
not protect a compromised local machine, a compromised signing quorum, or a
release/service freeze. Key migration is planned to require the old quorum's
signatures, with manual recovery until then; there is no automatic custom key
rotation mechanism.
