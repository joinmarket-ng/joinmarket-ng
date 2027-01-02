# jmwalletd

JAM-compatible HTTP and WebSocket daemon for JoinMarket NG.

## Overview

`jmwalletd` exposes wallet, transaction, and CoinJoin operations over a FastAPI API
compatible with the reference JoinMarket `jmwalletd`, so JAM can talk to JoinMarket NG.

## Documentation

For full documentation, see
[jmwalletd Documentation](https://joinmarket-ng.github.io/joinmarket-ng/README-jmwalletd/).

## What It Provides

- REST API under `/api/v1`
- WebSocket notifications on `/ws`, `/api/v1/ws`, and `/jmws`
- JWT auth (access and refresh tokens)
- Orderbook proxy endpoints under `/obwatch/*`

## Run

Install in a virtualenv from repo root (jmwalletd uses the maker, taker, and
tumbler components at runtime):

```bash
python -m pip install -e ./jmcore -e ./jmwallet -e ./maker -e ./taker \
    -e ./tumbler -e ./jmwalletd
```

Start the daemon:

```bash
jmwalletd
```

See `jmwalletd --help` for listener and TLS options. Auto-generated TLS certificates
are self-signed.

Common options:

```bash
# run plain HTTP on loopback (for a local TLS-terminating reverse proxy)
jmwalletd --no-tls

# listen on all interfaces with TLS enabled
jmwalletd --host 0.0.0.0

# custom data dir
jmwalletd --data-dir /path/to/data
```

Creating the first wallet in a data directory with no other wallet, transaction
history or `cmtdata` files also creates an empty commitment history. Otherwise,
before the first CoinJoin in a new, unused data directory, run
`jm-taker init-commitment-history --data-dir /path/to/data` in the daemon's
environment, using the same data directory or container volume. For the supplied
Docker service, run `docker compose exec jmwalletd jm-taker init-commitment-history
--data-dir /root/.joinmarket-ng` and explicitly confirm. Startup and wallet recovery
do not create history automatically. Previously used wallets require trusted history recovery,
not empty initialization; see [taker recovery guidance](../taker/README.md#commitment-history-and-recovery).
History failures stop CoinJoins and tumbles without maker retries; status endpoints
report the operator-action error. Wallet reads and direct sends do not require this history.

Automatic history authorizes only mnemonics generated locally. To use a recovered
wallet for CoinJoins, unlock it and call `/api/v1/wallet/{walletname}/commitment-history`:

- `GET` returns `status`: `ready`, `missing`, `unauthorized` (the history does not
  cover this wallet) or `invalid`.
- `POST` takes either `commitments_json`, the text of the wallet's complete
  `commitments.json` (joinmarket-clientserver files work), or
  `never_attempted_coinjoin: true`. Ask the user before sending the latter: failed
  taker attempts count too, and a wrong answer can link rounds.

Imports only add entries, and each request authorizes only the unlocked wallet and
its BIP39 passphrase. Back up `cmtdata/generated-wallets/`, which holds these
authorizations, together with the history. Missing records fail closed; valid
histories from earlier releases do not require them.

The wallet API accepts passwords and returns bearer tokens. Never expose it over
plain HTTP to an untrusted network. `--no-tls` should be used only on loopback,
or on an isolated container network behind an access-controlled, TLS-terminating
reverse proxy. Binding to `0.0.0.0` makes the API reachable on any interface
allowed by the firewall; clients must verify the daemon's TLS certificate.

Locking revokes pending wallet requests and direct sends that have not started
submission. It cannot recall an already-submitted transaction. If submission's
outcome is uncertain, check the original wallet's history and transaction status
before retrying. Completion notifications are not forwarded to a later wallet session.

## Configuration

Config responses mask notification URLs and Bitcoin RPC URLs, including runtime
overrides, because credentials may appear anywhere in those URLs. Stored values
remain unchanged; masked responses are not configuration backups.

### BIP39 Wallet Identity

Create, recover, and unlock accept an optional `bip39_passphrase`, separate from
the encryption password. Existing clients retain empty-passphrase behavior.
New nonempty-passphrase containers require current software; old containers are
not migrated on unlock. See [BIP39 API and upgrade guidance](../docs/README-jmwalletd.md#bip39-passphrases)
before using passphrase wallets with external clients.

`jmwalletd` uses the shared JoinMarket NG config (`~/.joinmarket-ng/config.toml`) and
the same environment override model as other components.

Important settings usually come from these sections:

- `[network_config]` for network selection (`network`, `bitcoin_network`)
- `[bitcoin]` for backend config (`descriptor_wallet` or `neutrino`)
- `[tor]` for SOCKS and control settings

Fee policy set at runtime through the API (`POST /configset`, as done by JAM's
fee settings modal) takes precedence over the config file for direct sends,
coinjoins, and tumbles. The reference `[POLICY] tx_fees` semantics apply:
values from 1 to 1000 are a block confirmation target, values above 1000 are a
fee rate in sat/kvB (for example `5000` means 5 sat/vB). These overrides are
in-memory only and are cleared when the wallet is locked. A `txfee` sent with a
single `taker/direct-send` or `taker/coinjoin` request uses the same semantics
and takes precedence over `[POLICY] tx_fees` for that request only; omit it or
send `0` to use the configured value, and note that a value beyond the money
supply is rejected rather than falling back to it. On the neutrino
backend, block-target estimation uses the external fee source configured via
`bitcoin.fee_estimate_url`.
Multiple comma-separated URLs are tried in order. When external estimation is
disabled and no Tor proxy is available, set a sat/kvB value instead. External
estimates remain subject to `wallet.max_fee_rate_sat_vb`.

Set `OBWATCH_URL` to override the configured orderbook watcher endpoint.

## Development

Run unit tests for this component:

```bash
pytest jmwalletd
```

For Docker-backed integration/e2e coverage, use the root test workflow:

```bash
./scripts/run_parallel_tests.sh
```
