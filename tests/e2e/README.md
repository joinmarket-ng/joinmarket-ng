# End-to-End Tests

Docker-backed end-to-end tests live in `tests/e2e/` and are controlled by pytest markers.

## Recommended Path

Use the orchestrated runner from repository root:

```bash
./scripts/run_parallel_tests.sh                 # all suites in parallel
./scripts/run_parallel_tests.sh --suite e2e     # a single suite
```

The script handles startup order, waits, profile transitions, and `--fail-on-skip`.
The parallel runner uses Docker Compose project isolation (unique project names and port
offsets) so every suite gets its own containers and network.

## Manual Profile Runs

If you want to run only one profile locally, use the root `docker-compose.yml`.

### E2E profile (our implementation)

```bash
docker compose --profile e2e down -v
docker compose --profile e2e up -d --build
pytest -m e2e --fail-on-skip
docker compose --profile e2e down -v
```

### Reference profile (JAM compatibility)

```bash
docker compose --profile reference down -v
docker compose --profile reference up -d --build
pytest -m reference --fail-on-skip
docker compose --profile reference down -v
```

### Neutrino profile

```bash
docker compose --profile neutrino down -v
docker compose --profile neutrino up -d --build
pytest -m neutrino --fail-on-skip
docker compose --profile neutrino down -v
```

### Reference-maker profile (our taker vs JAM makers)

```bash
docker compose --profile reference-maker down -v
docker compose --profile reference-maker up -d --build
pytest -m reference_maker --fail-on-skip
docker compose --profile reference-maker down -v
```

### Release-compat profile (this tree vs the previous NG release)

Runs `maker1` from this tree next to `maker-prev`, the published maker image of the
last release, then completes one CoinJoin with an in-process taker from this tree and
one with `taker-prev`, the release taker. Every round therefore mixes versions.
The release images are pulled, never built. Set `JM_COMPAT_RELEASE=<tag>` to pin a
release instead of `latest`.

```bash
./scripts/run_parallel_tests.sh --suite release-compat
JM_COMPAT_RELEASE=0.44.1 ./scripts/run_parallel_tests.sh --suite release-compat
```

`maker-prev` and `taker-prev` reuse e2e test wallets, so do not run this profile in the
same Compose project as `e2e`. Their commands and environment may only use settings
that exist in the previous release. When a setting is renamed, update them after the
next release ships.

## Marker Reference

Main markers in `pytest.ini`:

- `docker`: any Docker-dependent test (excluded by default)
- `e2e`: our maker/taker stack
- `reference`: JAM reference compatibility
- `neutrino`: BIP157/BIP158 backend tests
- `reference_maker`: JAM makers with our taker
- `release_compat`: mixed-version rounds with the previous NG release
- `slow`: long-running tests

Examples:

```bash
# default behavior: non-Docker tests only
pytest

# one profile
pytest -m e2e --fail-on-skip

# profile without slow tests
pytest -m "neutrino and not slow" --fail-on-skip
```

## Reference-Test Prerequisite

Some `reference` tests import the upstream reference implementation. Clone it at repo root:

```bash
git clone --depth 1 https://github.com/JoinMarket-Org/joinmarket-clientserver.git
```

`scripts/run_parallel_tests.sh` will also set this up automatically.

## Practical Troubleshooting

- Always start clean when debugging flaky state: `docker compose --profile <profile> down -v`
- Check status/logs: `docker compose --profile <profile> ps` and `docker compose logs <service>`
- If Neutrino tests stall, verify sync: `curl -s http://localhost:8334/v1/status`
- If makers look stale after refunding, restart them: `docker compose restart maker1 maker2 maker3 maker-neutrino`

## Safety Note

These stacks are for regtest development only. Do not reuse test mnemonics or settings on mainnet.
