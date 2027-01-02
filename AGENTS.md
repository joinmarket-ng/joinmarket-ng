# JoinMarket NG

## Overview

Modern, secure implementation of JoinMarket components using Python 3.14+, Pydantic v2, and AsyncIO.

**JoinMarket is a decentralized CoinJoin protocol for Bitcoin privacy.**

CoinJoin transactions combine multiple users' funds into a single transaction, making it difficult to trace the the coins. This enhances financial privacy.

How it works is by crafting a transaction with several equal amount outputs from inputs belonging to different users. This way, an outside observer cannot determine which input corresponds to which equal amount output, effectively obfuscating the transaction history.
Change outputs are also included, but they are of different amounts and can be easily identified as change and sometimes matched to inputs using heuristics. However, the equal amount outputs remain ambiguous.

## Key Constraints

- **Python**: 3.14+ required. Strict type hinting (Mypy) mandated.
- **Database**: No BerkeleyDB. Use direct RPC or Mempool API.
- **Privacy**: Tor integration is core architecture.

## Commands

- **Test (unit, per-component)**: `pytest jmcore directory_server orderbook_watcher maker taker jmwallet jmwalletd tumbler` (excludes Docker tests by default)
- **Test (unit, repo root)**: `pytest --ignore=tests/playwright tests` (TUI script, release/changelog/flatpak helpers, finalize-bond-psbt; cannot be merged with the per-component invocation because each component ships its own `tests` package and the duplicated module names trip pytest's collector)
- **Test (frontend, orderbook watcher UI)**: `cd tests/playwright && npm run test:obwatcher` - Headless browser tests for the static web UI, no Docker needed
- **Test (full suite)**: `./scripts/run_parallel_tests.sh` - Runs all suites (unit + Docker) in parallel via Compose project isolation; `--suite <name>` runs a single suite
- **Test (specific marker)**: `pytest -m e2e --fail-on-skip` - Uses `--fail-on-skip` to catch missing setup
- **Lint/Format**: `prek run --all-files` (Recommended; fallback: `pre-commit run --all-files`).
  - Manual: `ruff check .` / `ruff format .` / `mypy .`
- **Docker**: `docker-compose up -d` (several profiles available).

## Test Markers

Tests use pytest markers to organize by Docker profile:
- Default: `-m "not docker"` excludes all Docker tests
- `e2e`: Our maker/taker implementation
- `reference`: JAM compatibility tests
- `neutrino`: Light client tests
- `reference_maker`: JAM makers + our taker
- `docker`: Base marker for any Docker test

**Important:** CI and `run_parallel_tests.sh` use `--fail-on-skip` to fail instead of skip when setup is missing.

## Code Style
- **Formatting**: Line length 100. Follow Ruff defaults.
- **Typing**: `disallow_untyped_defs = true`. Use `typing` module or modern `|` syntax.
- **Imports**: Sorted (Stdlib → Third-party → Local). `from __future__ import annotations`.
- **Naming**: `snake_case` for functions/vars, `PascalCase` for classes/models.
- **Error Handling**: Use descriptive custom exceptions (inheriting from `Exception`).

## General Guidelines

- Check the documentation at README.md and docs/.
- Add or update tests in proportion to the behavior and risk being changed. Use the Docker
  Compose setup when integration coverage is needed, not automatically for every edit.
- Improve the documentation as needed.
- Don't break backwards compatibility even with the reference implementation. Use feature flags if needed.
- Don't use real mainnet transactions or addresses in tests or examples for privacy reasons.
- Use external reputable libraries when appropriate, avoid reinventing the wheel.
- If you add or change settings, update config.toml.template
- When adding a new field to `MakerSettings` / `TakerSettings` / etc., also wire it through the corresponding `build_*_config` in the component's `cli.py` into the runtime `MakerConfig` / `TakerConfig` (and any nested `OfferConfig`s), and add a settings -> config round-trip test. Defining a setting without wiring it makes the documented config key silently ignored.
- Do not manually edit CHANGELOG.md during normal development.
- Follow CONTRIBUTING.md and SECURITY.md before opening issues, pull requests, or advisories.

## Test Design and Maintenance

- Test observable behavior, meaningful cross-file consistency, and consequential safety or
  compatibility policies. Do not add tests merely to increase the test count or check off a task.
- Avoid assertions that just repeat dependency versions, commit hashes, command text, or
  implementation structure. Those assertions create maintenance churn without demonstrating
  correctness. Fixed protocol constants, security boundaries, and deliberate compatibility
  fixtures can justify exact expectations.
- Existing tests are evidence about the intended contract, not immutable specifications. When
  an authorized change intentionally supersedes an expectation, update or replace that test
  after understanding what it protects. Explain consequential behavior changes; do not
  mechanically rewrite expected values, relax security checks, or discard failures to get green.
- Prefer a few focused regression checks that can catch a plausible failure. Add unit and
  integration coverage where each provides distinct evidence, rather than duplicating the same
  assertion at multiple levels. Documentation-only edits do not need dedicated tests.

## Commit and Changelog Policy

- Follow Conventional Commits for all commit titles.
- When work addresses a known issue, include its reference in the commit body by default (for example, `Fixes #644` when resolving it or `Refs #644` for related work). Use the full issue URL for issues in another repository.
- Use component scopes that match the code you changed (for example, `fix(jmwallet): ...`, `fix(jmwalletd): ...`, `fix(taker): ...`). Do not use sub-scopes like `jmwallet-history`.
- Pick the commit type by intent:
  - `test:` for tests, fixtures, or changes that make tests deterministic.
  - `build:` for dependency/packaging/update-script/manifest changes.
  - `fix:` only for runtime bug fixes in product behavior.
- For `feat:` and `fix:` commits, include at least one `Changelog:` trailer in the commit body/footer.
  - Example: `Changelog: Improve reconnect handling when directory nodes flap`
- Never add `Changelog:` trailers to `docs:`, `test:`, `build:`, `refactor:`, `chore:`, or `ci:` commits.
- Changelog entries are generated at release time from commit trailers via `scripts/generate_changelog.py` (called by `scripts/bump_version.py`) to avoid merge conflicts in `CHANGELOG.md` during normal feature/fix development.
- Keep commit messages concise. Subject line under 72 chars. Body (when needed) explains the why and the user-visible effect in a few sentences; do not narrate intermediate phases, list every file touched, or paste test counts.
- Prefer one well-scoped commit over a chain of mechanical phases. Squash related WIP/phase commits before merging so the history reads as a sequence of intentional changes.

## Project Structure
Monorepo with `src/` layout. Root `pytest.ini` handles global tests.
Components: `jmcore` (Lib), `directory_server`, `jmwallet`, `maker`, `taker`, `orderbook_watcher`.

## Documentation

- Technical docs are split under docs/technical/ for architecture, protocols, and design decisions.
  - Focus on high-level concepts over implementation details.
  - Don't use more than 3 levels of headings.
- Component-specific READMEs for setup and usage.
- Treat `config.toml.template` as the canonical reference for configurable settings and their
  current defaults. Document straightforward options there with short comments; do not duplicate
  exact defaults in documentation prose, tables, or README option inventories.
- Keep component READMEs concise: setup, usage, essential behavior, and safety guidance. Refer to
  the config template or CLI help instead of explaining every option or internal timing detail.
- Preserve deliberate examples, fixed protocol constants, security and recovery warnings, and
  generated CLI reference blocks when removing redundant documentation. Less is more, but not
  at the expense of safe operation.
- For docs-only fixes (typos/wording/example paths), do not add dedicated tests unless runtime behavior changes.

## References

https://github.com/JoinMarket-Org/joinmarket-clientserver/ -> reference implementation (legacy)
https://github.com/JoinMarket-Org/JoinMarket-Docs -> protocol documentation
