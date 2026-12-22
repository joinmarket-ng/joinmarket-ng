# Development

## Local Setup

From repository root:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip

python -m pip install --upgrade --upgrade-strategy eager -e './jmcore[dev]' -e './jmwallet[dev]' -e './maker[dev]' -e './taker[dev]' -e './directory_server[dev]' -e './orderbook_watcher[dev]' -e './jmwalletd[dev]' -e './tumbler[dev]'
```

CI's unit jobs install dependencies in a fresh environment. Repeat the install
command above before local CI-parity testing: without dependency upgrades, an
existing environment can hide compatibility regressions.

## Lint / Format / Type Check

Install and enable [prek](https://github.com/j178/prek) to run checks automatically on commit:

```bash
pip install prek
prek install -t pre-commit -t commit-msg
```

Run all checks manually:

```bash
prek run --all-files
```

The complexity gate uses `complexipy`:

```bash
complexipy . --failed --suggest-refactors
```

Fallback (if prek is unavailable):

```bash
pre-commit run --all-files
```

## Commit Conventions

All commits must follow [Conventional Commits](https://www.conventionalcommits.org/).

Format: `<type>(<scope>): <description>`

Common types: `feat`, `fix`, `refactor`, `test`, `docs`, `build`, `ci`, `chore`.

Use the component as scope (e.g. `fix(jmwallet): ...`, `feat(taker): ...`).

For `feat:` and `fix:` commits, include at least one user-oriented `Changelog:` trailer in the commit body:

```
feat(taker): add fee estimation fallback

Changelog: Taker now estimates fees when the maker's quote is unavailable.
```

`Changelog:` trailers are not required (and should be omitted) for `docs:`, `test:`, `build:`, `refactor:`, `chore:`, and `ci:` commits.

Changelog entries are generated automatically at release time from these trailers — do not edit `CHANGELOG.md` manually during development.

## Tests

Fast unit test run (per-component packages plus the repo-root `tests/`
directory, which holds the TUI script tests, release/changelog/flatpak
helper tests, and the finalize-bond-psbt tests):

```bash
pytest jmcore directory_server orderbook_watcher maker taker jmwallet jmwalletd tumbler
pytest --ignore=tests/playwright tests
```

The two invocations are required because each component ships its own
`tests` package and pytest's collector cannot reconcile the duplicated
top-level module name in a single run.

Full orchestrated suite (unit + Docker-backed suites, in parallel):

```bash
./scripts/run_parallel_tests.sh
```

When selecting Docker-marked tests manually, use `--fail-on-skip`.

The `release-compat` suite runs CoinJoins that mix this tree with the last
published release (maker and taker images). It blocks CI like the other suites.
If a change intentionally breaks compatibility with the previous release, mark
the affected test `xfail` with the issue reference and explain the break in the
commit, instead of deleting the test. See `tests/e2e/README.md` for details.

### Rootless Docker Port Forwarding

With rootless Docker using pasta and `--port-driver=implicit`, recent pasta
versions exclude ephemeral ports from automatic forwarding (`--tcp-ports=auto`).
Bitcoin RPC can therefore be healthy inside its container while the runner reports
`Bitcoin RPC not ready on host port ...`. See the
[pasta port-forwarding documentation](https://passt.top/builds/latest/web/passt.1.html).

Check the host's ephemeral range and existing listeners:

```bash
sysctl net.ipv4.ip_local_port_range
ss -ltn
docker ps
```

By default, an instance's E2E Bitcoin RPC port is `20000 + instance * 2000`;
other services and suites use offsets within that instance's port band. For an
ephemeral range of `32768-60999`, instance 18 uses the excluded port `56000`,
while instance 3 uses `26000`. Choose an unused instance whose published ports
are outside the host's ephemeral range and do not overlap existing listeners:

```bash
./scripts/run_parallel_tests.sh --instance 3 --suite e2e
```

This workaround does not require restarting Docker or changing host networking.

## Documentation

Use one canonical page per topic. User guides describe goals and necessary
actions; concepts explain custody, CoinJoin, and privacy limits; reference owns
exact options and internals. A new option usually needs a reference update,
not a new guide or another quick start.

- Give each page a concrete user question or task and a clear next step.
- Put prerequisites, irreversible consequences, and recovery requirements before
  commands. Include how to recognize success or diagnose failure.
- Keep defaults and flag inventories in `--help` and `config.toml.template`.
  Refresh component command reference with `python scripts/update_readme_help.py`;
  do not paste generated help into user guides.
- Link to existing explanations instead of repeating them. Use descriptive
  headings that match user vocabulary, including common error messages.
- Preserve published paths and useful anchors when moving content. Check internal
  links, search results, and narrow-screen navigation before merging.
- Remove stale claims and unnecessary prose. Avoid privacy guarantees, speculative
  feature descriptions, and changelog-style implementation narratives.

These conventions follow [Diataxis how-to guidance](https://diataxis.fr/how-to-guides/)
and [Write the Docs principles](https://www.writethedocs.org/guide/writing/docs-principles/).

Build from the repository root in an activated Python virtual environment:

```bash
python scripts/build_docs.py
```

What this does:

- installs docs dependencies from `requirements-docs.txt`
- installs editable project packages used by API doc generation
- runs the documentation build and writes output to `site/`

If you want to run the steps manually:

```bash
python -m pip install -r requirements-docs.txt
python -m pip install -e jmcore -e jmwallet -e taker -e maker -e directory_server -e orderbook_watcher -e jmwalletd -e tumbler
python -m properdocs build --strict -f properdocs.yml
```

For local preview:

```bash
python -m properdocs serve -f properdocs.yml -a 127.0.0.1:8000
```

Open <http://127.0.0.1:8000/joinmarket-ng/>. The documentation workflow checks pull requests
with a strict build and deploys only outside pull requests. Changes that only
affect wording need a docs build and link review, not transaction tests.

## Reference Compatibility Tests

Some e2e tests require a local clone of the reference implementation at repository root:

```bash
git clone --depth 1 https://github.com/JoinMarket-Org/joinmarket-clientserver.git
```

Then run marker-specific tests as needed (`-m reference`, `-m reference_maker`).

## Releases and Signatures

Reproducible release verification and signing workflows:

- verify: `scripts/verify-release.sh`
- build locally: `scripts/build-release.sh`
- sign: `scripts/sign-release.sh`

See [Signatures](../README-signatures.md) for repository signature layout.

### Pre-Release Preparation

Update dependencies, regenerate help text, run the full test suite, then
commit the resulting changes manually before bumping the version:

`scripts/update-deps.sh` also advances the maintained `python-bitcointx` release
wheel URL and SHA-256 pin everywhere it is referenced before regenerating locks.
Its default and `--dev-only` modes regenerate both documentation and security-tool
locks. Images and the installer install several component locks together, so each
component lock is constrained by the locks compiled before it (starting with
`jmcore`). A compile failure there means two components need incompatible versions. The security input allows newer `pip-audit` versions, while its generated
lock keeps exact versions and hashes for reproducible CI installations.

From the repository root, in an activated development environment:

```bash
scripts/update-base-images.sh \
  && scripts/update-deps.sh \
  && prek autoupdate \
  && prek clean \
  && python -m pip install --upgrade --upgrade-strategy eager \
    -e './jmcore[dev]' -e './jmwallet[dev]' -e './maker[dev]' -e './taker[dev]' \
    -e './directory_server[dev]' -e './orderbook_watcher[dev]' \
    -e './jmwalletd[dev]' -e './tumbler[dev]' \
  && scripts/update_readme_help.py --exit-zero-on-changes \
  && scripts/generate_completions.py \
  && prek run --all-files
```

The base-image and dependency updaters already refresh Flatpak sources, so no
separate Flatpak update is needed. Installing the updated dependencies ensures
help and completions are generated by the current CLI code and libraries.
Native libsecp256k1 release commits advance together in the Flatpak manifest,
Windows CI, and Windows installation instructions. Review native-library and
binding compatibility before publishing updated artifacts.
The help flag treats successful documentation changes as success; without it,
the script retains its check-mode exit status of 1 when files change.
Maintenance mode exits nonzero if required help or a target README is unavailable,
and failed generation leaves that README's existing help unchanged.
If Prek modifies files, review those changes and rerun it until all checks pass.
Hook upgrades can also change lint rules or type-checker behavior. Investigate
remaining failures instead of applying unsafe fixes indiscriminately. The root
`ruff.toml` explicitly preserves the pre-0.16 default lint policy for scripts and
tests; components use their own `pyproject.toml` configurations. Review newly
enabled rules in those configurations when upgrading Ruff.

`prek autoupdate` refreshes remote hook revisions, not every tool pin. Review
local hook dependencies, CI tool versions, and action references separately.
Complexipy runs from its versioned hook repository, so `prek autoupdate` bumps it
and local runs score complexity exactly like CI; a new release may need the
`complexipy.toml` threshold rebaselined. Cleaning hook environments resolves
unpinned tools (such as mypy's additional dependencies) again, so do not skip
`prek clean`. CI uses fresh hook environments on every run; third-party Actions
remain SHA-pinned for security.

Frontend test tooling resolves current Node and Playwright versions rather than
using a dependency lockfile. The shared Playwright setup also refreshes existing
local installs. JAM v2 remains pinned while it is in beta; the dependency updaters
advance its release and Docker build-context pins together.

After reviewing the update diff and passing Prek, run the parallel suite to check
unit tests, Docker builds, and Docker-backed integration tests:

```bash
mkdir -p tmp
set -o pipefail
scripts/run_parallel_tests.sh 2>&1 | tee tmp/run_parallel_tests.log
```

Review `tmp/run_parallel_tests.log`, then commit:

```bash
git add -p && git commit
```

### Local-First Workflow (Recommended for Release Managers)

Build, sign locally, then push. CI verifies independently against your
signed manifest.

```bash
# 1. Bump version — opens $EDITOR on CHANGELOG.md before committing/tagging
# Select patch/minor/major as appropriate for the release.
scripts/bump_version.py patch --no-push

# 2. Build release images and, on x86_64, the Flatpak locally
#    (generates release-manifest-<version>.txt)
scripts/build-release.sh

# 3. Sign the locally-built manifest
VERSION=$(grep -oP '__version__\s*=\s*"\K[^"]+' jmcore/src/jmcore/version.py)
scripts/sign-release.sh "$VERSION" \
  --manifest "release-manifest-$VERSION.txt" \
  --key 1C53A412D11EF3051704419C44912E1E03005B31

# 4. Push commit, tag, and signature to trigger CI
git push && git push --tags
```

CI builds the same images independently and creates the GitHub release as a
**pre-release**: it stays invisible to `releases/latest` (the resolution
point for the installer, the TUI, and the update check) until the trusted
signature quorum exists. Nothing further is required from the release
manager: once the remaining signatures land on `main`,
`promote-release.yaml` runs `verify-release.sh` (manifest signature quorum
with local-manifest cross-check, installer signature quorum, installer
asset vs release commit, Flatpak signature quorum, published images) and automatically promotes the
release to the published latest release. The same workflow publishes the stable
Docker tags (`X.Y.Z`, `X.Y`, `latest`) by digest from the verified manifest;
the release workflow itself only pushes the scanned `release-candidate-<sha>`
images.

The version bump also compares the bundled `config.toml.template` with the
previous release. It adds the complete commented diff to the changelog, or an
explicit unchanged notice, so the same configuration guidance is included in
the GitHub release notes. Each hunk includes its TOML section in the `@@` header,
including old and new section names when they differ. Existing user
configuration files are never modified, and existing release notes are not
automatically backfilled when the diff formatter changes.

To preview GitHub release-note synchronization from the committed changelog:

```bash
scripts/sync_github_release_notes.py
```

Review the listed tags, then apply all published release updates or selected
ones:

```bash
scripts/sync_github_release_notes.py --apply
scripts/sync_github_release_notes.py 0.34.0 0.33.0 --apply
```

This requires an authenticated GitHub CLI session with permission to edit
releases in `joinmarket-ng/joinmarket-ng`.

`release-manifest-<version>.txt` is gitignored — it is a build artefact
and is not committed to the repository.

`build-release.sh` starts its BuildKit builder before launching parallel
builds. It retains each run's output under
`tmp/release-build-<version>.*`; use the reported per-image log path to
diagnose a failed build. OCI export intermediates are still removed on exit.

**LEVEL**: `bump_version.py` accepts `patch`, `minor`, or `major` as its
positional argument. Set `LEVEL` as a shell variable if you want to
parameterise it:

```bash
LEVEL=minor  # or patch / major
scripts/bump_version.py "$LEVEL" --no-push
```

The JAM standalone image is built and published by
[`jam-docker`](https://github.com/joinmarket-webui/jam-docker/tree/master/standalone-ng),
so it is not included in JoinMarket NG release manifests. Historical manifests
that included `jam-ng` still skip its non-deterministic frontend layers during
verification.

Playwright builds pin both the JAM release and the `jam-docker` build context in
`docker-compose.yml`. Update those pins together with the Flatpak JAM source by
running `scripts/update-flatpak-deps.py`; do not advance them manually. The pinned
standalone image is a build-only base. A local Playwright Dockerfile overlays the
current JoinMarket NG working tree so local runs and CI test the same checkout,
even when the base image's remote clone layer is cached. Set `JAM_NG_PULL_POLICY`
explicitly only when testing a pre-built `JAM_NG_IMAGE` override.

#### How reproducibility is achieved

Three inputs must match between local builds and CI builds for layer and image
config digests to be byte-identical:

- `SOURCE_DATE_EPOCH`: derived from the release commit's timestamp.
- `JOINMARKET_BUILD_COMMIT` / `JOINMARKET_BUILD_REF`: stamped into wheel
  metadata via `jmcore/setup.py` (writes `_build_info.py`). When unset,
  `setup.py` falls back to `git rev-parse`, but the docker build sandbox
  has no `.git` directory, so passing these explicitly is required.
- Pinned base image digests, the Debian archive snapshot, and pip build
  constraints (`setuptools`, `wheel`), all enforced in the Dockerfiles.

Apt packages are installed through `scripts/docker-apt-install.sh`, which
points apt at `snapshot.debian.org` at the timestamp in `ARG DEBIAN_SNAPSHOT`
instead of the live Debian archive. Debian mirrors only serve the current
version of each package, so a build that resolves against the live archive
stops reproducing (or, with per-package version pins, stops building) as soon
as any package in the transitive closure is rebuilt. The snapshot pins the
whole closure, including unpinned transitive dependencies, so a release keeps
reproducing indefinitely. The pin is an explicit value in the Dockerfiles
rather than being derived from `SOURCE_DATE_EPOCH` so that apt layers stay
cached across commits and the Dockerfile is the single source of truth.
`scripts/update-base-images.sh` advances it, together with the base image
digests, only when the installed package set actually changes at the latest
snapshot.

`build-release.sh` derives commit/ref from the local git state and passes
them as `--build-arg` to `docker buildx build`, mirroring CI's
`release.yaml` invocation. `verify-release.sh --reproduce` does the same,
deriving the commit from the manifest and the ref from the tag pointing at
that commit (falling back to the supplied version). If you invoke
`docker buildx build` directly you must replicate this manually or
local/CI digests will diverge.

The manifest lists the layer digests and the config digest of every platform
image. The config holds what layers do not show: entrypoint, command, user, and
environment. Image labels are part of it, so they are set in the Dockerfiles
from build arguments and must never contain a build time. `verify-release.sh`
follows each published digest to its platform images and compares both with the
manifest, and it requires every signer's local manifest to agree with CI's.
Signers usually build only their own architecture (amd64 so far), so images for
other architectures are compared with the CI manifest but not with an
independent build. Releases without config digests only produce a warning.

#### Flatpak reproducibility

`scripts/build-flatpak.sh` builds the x86_64 Flatpak from a clean `git archive`
of one commit, so the release manifest can attest it as
`flatpak-x86_64-commit` (the OSTree commit the bundle installs). CI's
`flatpak.yaml`, `build-release.sh`, and `sign-release.sh --reproduce` all call
it. The OSTree commit depends on:

- The `flatpak` and `flatpak-builder` versions: they run in
  `flatpak/builder.Dockerfile`, pinned like the release Dockerfiles and
  advanced by `scripts/update-base-images.sh`.
- The Flathub runtime and SDK builds: pinned by commit in
  `flatpak/runtime-commits.txt` and advanced by `scripts/update-flatpak-deps.py`.
- The sources and the Python build toolchain: hash-locked in the Flatpak
  manifest, with our packages built against `requirements-build.txt`.
- `SOURCE_DATE_EPOCH`, the commit subject, and the commit body: the commit
  time and fixed values.

The bundle file embeds its creation time, so only the OSTree commit is
comparable. `verify-release.sh` reads it from the bundle with
`scripts/flatpak-bundle-commit.py`, which also rejects bundle headers that
could change installation (remote URLs, GPG keys, another ref). Each trusted
fingerprint counts once toward the Flatpak quorum, through either its signed
manifest or a legacy `sign-flatpak.sh` signature.

The build runs unprivileged in the container, but bubblewrap needs user
namespaces there (Docker runs it with `seccomp=unconfined`). On hosts whose
AppArmor policy restricts unprivileged user namespaces (Ubuntu 23.10 and
newer), set `kernel.apparmor_restrict_unprivileged_userns=0` for the build.

### CI-First Workflow (For Additional Signers)

Wait for the Release workflow to complete (the release appears as a
pre-release), then reproduce and sign:

```bash
git pull
VERSION=<version>
scripts/sign-release.sh "$VERSION" --key <fingerprint>
```

This downloads the CI manifest, rebuilds locally, and signs both the manifest
and the release installer if digests match. When merging via pull request
instead of pushing directly, pass `--no-push` and commit the signature files
on a branch:

```bash
scripts/sign-release.sh "$VERSION" --key <fingerprint> --no-push
git checkout -b "sign-$VERSION"
git add "signatures/$VERSION/"
git commit -m "build: add GPG signature for release $VERSION"
# push the branch and open a pull request
```

Once the signatures merge to `main` (direct push or a `/fast-forward <commit>`
comment on the pull request, with the full hash of the reviewed commit), `promote-release.yaml` verifies the quorum and promotes the
pre-release automatically; no manual release edits are needed. If it ever
does not run, trigger it from the Actions tab (`workflow_dispatch`).

## Verify a Release

```bash
./scripts/verify-release.sh <version>

# with local reproduction check
./scripts/verify-release.sh <version> --reproduce
```

Reproduction uses Dockerfiles from the release commit to ensure strict
historical accuracy.

## Sign a Release

```bash
# Sign a CI-built release (downloads manifest, reproduces, signs)
./scripts/sign-release.sh <version> --key <gpg-key-id>

# Sign a locally-built manifest (from build-release.sh)
./scripts/sign-release.sh <version> --manifest release-manifest-<version>.txt --key <gpg-key-id>
```

For the local-first workflow, the manifest must come from the same release
commit as the local tag created by `bump_version.py`. `sign-release.sh` refuses
to sign a local manifest if its embedded `commit:` does not match the release
tag (or `HEAD` when no local tag exists).

When another signer already stored an identical manifest, the script omits a
new signer-specific copy only after confirming the published release manifest
has the exact signed bytes. If that check is unavailable or differs, it keeps
the copy for compatibility with existing verifiers and saved installers.
Existing committed manifests are not removed.
