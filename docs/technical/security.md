# Security

This page summarizes practical security properties and controls. For the
full adversary model and per-threat mitigations, see
[Threat Model](threat-model.md).

## Threat Model (High Level)

Primary adversaries:

- malicious peers
- network observers
- malicious or degraded infrastructure nodes

Primary goals:

- protect funds from unauthorized signing
- reduce linkability between participant activity
- preserve availability under spam/DoS pressure

## Core Controls

- transaction verification before maker signing (see
  [Maker Verification Checklist](maker-verification-checklist.md))
- PoDLE anti-abuse commitments
- Tor-based transport and hidden-service support
- rate limiting and message validation in directory/maker paths
- fidelity bond weighting as Sybil-cost mechanism

## Automated Vulnerability Scanning

GitHub Actions applies complementary scanners to source, dependencies, and
published images:

- CodeQL runs extended security queries against Python, JavaScript/TypeScript,
  and GitHub Actions workflows on pull requests, main-branch updates, and a
  weekly schedule.
- Dependency review blocks pull requests that introduce high or critical
  vulnerabilities. `pip-audit` checks every production lock file and a fresh
  resolution of the package set used by unsigned development installs.
- Trivy scans every container candidate before it is promoted. Pull requests
  cover amd64; main and release promotion cover amd64, arm64, and arm/v7.
- A daily job re-scans both the moving `main` images and the current `latest`
  release images so newly published advisories are detected between builds.

Automated dependency update pull requests are intentionally disabled. Maintainers
refresh dependencies with the repository update scripts before releases, while
GitHub vulnerability alerts and scheduled audits report issues between releases.

Third-party GitHub Actions are pinned to full commit SHAs with the release
version in a trailing comment, so a moved or compromised tag cannot change the
code a workflow runs. Maintainers advance the pins deliberately, as with other
dependencies.

The release workflow pushes only the scanned `release-candidate-<sha>` images.
Stable Docker tags (`X.Y.Z`, `X.Y`, `latest`) are created only by
`promote-release.yaml`, by digest, after the trusted signature quorum has
verified the release manifest that records those digests.

All high and critical image findings are retained in the workflow artifacts.
Findings with a published fix block image promotion; findings without a fix
produce warnings for maintainer review. Scanner matches identify affected
package versions, not exploitability, so maintainers must evaluate whether the
affected code is reachable in JoinMarket's runtime and threat model.

## Randomness and Key Material

Wallet mnemonics are encoded from explicit entropy bytes obtained through
Python's `secrets` API, which delegates to the operating system CSPRNG. The
command-line wallet requests 256 bits by default; jmwalletd requests 128 bits.
Both sizes are valid BIP39 entropy lengths. Entropy acquisition errors abort
wallet creation before backend initialization or wallet-file persistence, and
there is no weaker fallback.

Private wallet and TLS key files are created through owner-only temporary files
and atomically installed with mode `0600`. Daemon wallet and TLS directories are
mode `0700`. These permissions protect against other unprivileged local users;
they do not protect against the wallet process's own user, root, backups, swap,
or a compromised host.

Config, nick state, and wallet metadata are also written atomically with mode
`0600`. Reads tighten existing regular files when permitted. For these state
files, configured symlinks remain supported and updates preserve their targets.
Readable administrator-owned or read-only files remain usable if permissions
cannot be tightened; a warning asks the operator to address the exposure.
Wallet key and TLS files retain their stricter no-follow rules.

Atomic writes sync file contents before replacement, then sync the parent
directory on supported platforms. Unsupported directory sync emits a warning;
Windows retains its existing behavior. Other sync failures are reported even
if replacement already installed the new bytes, so a reported failure does not
mean the previous contents remain. Existing files need no format migration.

An upgrade preserves existing file contents, metadata records, and directory
permissions. Missing default data and state directories are created with mode
`0700`; existing shared or symlinked directories are not changed. This permission
hardening does not trigger rescans, metadata reconstruction, or new migrations.

Newly generated wallets can initialize an unused commitment history, but that
history carries an automatic-use restriction. Durable, owner-only records in
`cmtdata/generated-wallets/` authorize only the freshly generated mnemonic
families (including BIP39 passphrase identities), using full domain-separated
hashes rather than short wallet fingerprints. Recovery never creates these records.
An explicit request on the unlocked wallet can add one for that passphrase identity
only, after merging its trusted history or confirming that it never attempted a
CoinJoin. Missing, partial, or unknown authorization state stops the taker;
startup never repairs it. Additional generated wallets do not rewrite shared
commitments. Existing history formats remain usable without migration.
Other clients sharing the history may not enforce this JoinMarket NG
authorization check and still require a complete, trusted commitment record.

PoDLE proof nonces use a domain-separated RFC 6979-style HMAC-SHA256 derivation
keyed by the UTXO private key and bound to the proof transcript. Proof generation
therefore does not depend on runtime randomness, avoiding private-key exposure
if an operating-system RNG later repeats a nonce. Maker selection, transaction
ordering, fee variation, and other adversary-relevant choices use
`secrets.SystemRandom`. Explicit tumbler seeds remain deterministic only for
reproducible plans.

## Directory and Messaging

- use multiple directory servers where possible
- prefer direct maker/taker channels when available
- enforce per-message signatures and a strict session state machine during the CoinJoin flow (takers may switch transport mid-session)

Peerlist nicknames, locations, and feature identifiers cannot contain wire
delimiters or control/whitespace characters. Unknown safe feature names remain
supported. Directory operators must upgrade as well as clients: a client cannot
distinguish a syntactically valid forged disconnect record from a genuine record
sent by an unpatched directory.

### Resource Limits

The following implementation limits bound work from untrusted peers without
changing private transaction message sizes or signed-input lock policy:

| Boundary | Limit |
| --- | --- |
| Directory pending handshakes | At most 128, or `max_peers` when smaller; separate from established capacity. At the cap, a new connection replaces the one the directory has waited on longest |
| Public broadcast ingress | 32 KiB/s per connection generation, 256 KiB burst |
| Public broadcast forwarding | 16 MiB/s across recipients, 64 MiB burst; a sender whose recent fan-out exceeds an equal share of the refill cannot use the lower half of the burst, which stays available to lighter senders. That share shrinks for new connections while new connections together are sending a lot, so reconnecting does not reset the limit |
| Directory backlog per recipient | 1 MiB of relayed messages waiting for a slow reader, shared equally between the peers sending to it, or 128 KiB while all backlogs together exceed 512 MiB; a recipient too slow to take its next message within 30 seconds is disconnected |
| Tracked directory offers | 256 per connection generation; order IDs at most 64 characters |
| Maker direct sockets | 256 across all identity generations; 60-second receive-idle and initial authentication deadlines; at the limit the oldest socket that does not carry an active CoinJoin session is closed to admit the newcomer |
| Maker active sessions | 128; at the cap, an accepted new `!fill` may expire the oldest idle preauth session, never one with admitted handlers |
| Directory client buffered messages | 1,024 messages and 8 MiB serialized data |
| Taker direct-peer queue | 1,024 messages and 8 MiB per assigned peer identity; 2,048 messages and 16 MiB total |
| Client message collection | 10,000 messages and 32 MiB per collection/fetch |
| Client retained state | 10,000 offers and 20,000 peers per directory; 64 features per peer. When the offer cache is full, new offers are ignored without disconnecting |
| Client retained offers per nick | 256 distinct order IDs across public and private offers; excess new IDs are ignored without disconnecting, existing offers remain updatable |
| Feature metadata | 128 UTF-8 bytes per identifier; directory admission also retains 32 keys and 64 characters per identifier |
| Watcher bond caches | 4,096 positive entries and 4,096 short-lived retry entries |
| Watcher mempool verification | At most 256 claims per update, five concurrent lookups, 60-second retry cooldown |
| Notification deliveries | 32 queued or in flight per process, retries included; excess notifications are dropped |

A directory never waits for a recipient before handling a sender's next message,
so a peer that stops reading delays only itself. Senders to a slow recipient take
turns, and when its backlog is full, those using more than an equal share of it
lose messages first. A flood can still delay the messages of others to the same
recipient, and enough flooding identities shrink every sender's share. The
periodic traffic summary reports these losses as `backlog_drops`.

Excess public broadcasts are dropped. While fetching a peerlist or orderbook, a
client also drops relayed traffic beyond its buffer and collection limits, so any
peer's flood cannot disconnect it; the orderbook may then be partial.

Individual feature violations do not close healthy directory connections.
Malformed peerlist entries make a snapshot non-authoritative; a well-formed
peer whose cumulative feature union exceeds the cap retains its presence while
the feature update is skipped. Probe enrichment validates cached metadata and
prospective unions before mutation, so one invalid probe cannot amplify responses
or prevent other probes from enriching valid offers. Other aggregate
client collection/state exhaustion closes the connection and reports failure
rather than accepting a partial authoritative peerlist. Maker deadlines do not
impose a 60-second limit on verified CoinJoin work. These bounds reduce resource
exhaustion; they do not prevent Sybil attacks
or guarantee admission while an adversary continuously occupies available slots.

Directory discovery also has absolute deadlines. A peerlist request's total
budget begins before GETPEERLIST is sent and combines its first-response and
inter-chunk quiet allowances. Sending, processing chunks, and replying to PING
cannot reset that budget. Total expiry retains partial discoveries but never
produces an authoritative snapshot, so watcher refreshes cannot prune peers
based on the incomplete response. A normally completed empty snapshot still
permits cleanup.

After the independently bounded peerlist request, the orderbook wait budget
covers sending the public request and collecting replies, including PONG sends.
Deadline expiry retains offers from the final collection chunk; a stalled
request send reports a directory failure. Slow endpoints cannot indefinitely
delay healthy directories' results. Resource-limit failures abort the transport
without awaiting a blocked writer, while ordinary shutdown remains graceful.

Direct-response quotas are charged to the connection identity assigned by the
taker, never to sender claims inside a message. Each peer retains the old full
queue capacity, and the aggregate budget permits another peer's full burst beside
one flooder. Queued early replies and their charges survive disconnects, so idle
socket closure does not lose signatures and reconnecting cannot refresh a quota.
Dequeue releases each stored charge, including invalid or unwanted replies;
shutdown drains all queued messages and resets accounting. Multiple flooding
peers can still exhaust the bounded aggregate budget.

Maker candidates finish preparation before eviction. Admission rechecks the
current generation and capacity at installation, and protects both running and
queued session handlers, including against same-nick replacement. Rejected
candidates leave existing sessions intact; the handler and session limits do
not change.

### Flood Behavior and Log Volume

Under a message flood the limits above hold CPU and memory flat; the first
resource to go is usually log retention, because an attacker controls how many
lines are written per second. The components therefore keep per-message
handling quiet and report in aggregate:

- A maker closes a direct socket after a handful of lines without a handshake,
  or after a bounded run of lines rejected by its per-socket token bucket.
  Both counts are per socket, so a conforming client that reconnects starts
  clean. Flood logging is rate limited per peer, not per line.
- A directory logs relayed, unknown-target, invalid, and failed private
  messages at DEBUG and prints one INFO summary line per minute when there was
  traffic. Per-connection rate-limit drops appear in the same line.

Retention is an operator setting. The repository Compose files rotate
container logs by size with compression. systemd users should bound the
journal (`SystemMaxUse=` in `journald.conf`) and may lower the per-service
rate with `LogRateLimitIntervalSec=`/`LogRateLimitBurst=` in the unit; plain
CLI users should not redirect stderr to an unbounded file, and should prefer
the INFO level in production because DEBUG scales with peer traffic.

### Tor Onion Service Defenses

A maker requests Tor's proof-of-work defense for its ephemeral onion through
ADD_ONION (Tor 0.4.9.2+). Tor accepts the request and returns success even on
builds without the `pow` module, and offers no control-port query for it, so
the maker reports the defense as requested rather than active. Check
`tor --list-modules` on the Tor host: PoW only takes effect when it shows
`pow: yes`, which requires a Tor built with `--enable-gpl`. The directory
server's vendored `torrc` enables introduction-point rate limiting
unconditionally and ships the PoW options commented out, because Tor refuses
to start when they are set on a build without the module.

Introduction limits and PoW only price new rendezvous circuits. A client can
open any number of connections over one circuit, so a sybil flood can hold
thousands of directory peers on a handful of circuits without paying either
cost. Both the maker's ephemeral onion and the directory's vendored `torrc`
therefore cap concurrent streams per rendezvous circuit at ten and close a
circuit that exceeds it. Honest peers open one connection per circuit; the
headroom covers several bots sharing one Tor client without stream isolation.

### Wallet Daemon Admission

Create, recover, and unlock share a serialized lifecycle with at most eight
active or waiting requests. Excess requests receive HTTP 429. Request bodies
larger than 1 MiB receive HTTP 413 before they are buffered. Password failures
also retain per-wallet retry backoff. While a maker, taker or tumbler runs,
unlocking a different wallet requires the active session's access token, so an
unauthenticated client cannot stop those services. Expensive wallet-file
cryptography runs outside the event loop; cancellation waits for that work to
finish before releasing lifecycle ownership. Wallet formats and KDF parameters
are unchanged.

Wallet-bound handlers revalidate the raw token and wallet name inside the
handler and after wallet-related awaits. Lock requests revalidate while holding
the lifecycle mutex. Direct sends check authorization again immediately before
signing and separately before submission. Once submission starts, revocation
cannot recall the transaction: its original wallet's history is finalized and
no automatic retry occurs. Completion events and deduplication remain bound to
the originating generation, including when the same wallet is unlocked again.
Tumbler plan creation rechecks session and replacement protections after
collecting balances. Existing wallet and history formats are unchanged on upgrade.

Authentication failures and filesystem errors return generic details. Config
responses mask backend tokens and password fields, including in-memory overrides;
config updates do not log submitted values. These controls do not change the
reference-compatible unauthenticated session/list/bootstrap API. Do not expose
the daemon to untrusted clients without an appropriate access-control boundary.

## Neutrino Notes

- neutrino is convenient, but full-node backends remain the strongest default for verification and compatibility
- run neutrino infrastructure you trust and route traffic with Tor where possible
- neutrino-api supports TLS with certificate pinning and bearer-token authentication, enabled by default; see [Neutrino TLS](neutrino-tls.md) for setup details
- the TLS certificate is self-signed and pinned on first use (TOFU model), so only the specific neutrino-api instance that generated it is trusted
- a Neutrino taker verifies counterparty fidelity bonds by scanning compact filters forward from a start height, so it only sees bonds confirmed inside that window. When the neutrino-api server supports batch lookups (`POST /v1/utxos/lookup`) and its filter prefetch reaches the tip, all bonds are checked in one pass from the server's prefetch start, down to the bond epoch, which covers every bond for a server prefetching from the epoch. Otherwise each bond is looked up separately over at least the last ~2 years (105120 blocks); the window is never narrowed by the wallet's own creation height, and an earlier `scan_start_height` widens it down to the bond epoch. Bonds that cannot be verified (older than the window, or lookups that time out) give their makers no selection weight, and the taker logs a warning with the count. A full-node backend has no such limit, so with per-bond lookups large and old bonds weigh less against Sybil makers for Neutrino takers

## Operational Advice

- treat mnemonics and wallet files as high-value secrets
- keep software updated
- test operational setup on testnet/signet/regtest before production use

### Process Memory Hardening

Each long-running daemon (jmwalletd, maker, taker, directory server,
orderbook watcher) calls `jmcore.process_hardening.harden_current_process`
at startup, as does the `jm-wallet` command-line entry point. This applies
two cheap, OS-level mitigations on Linux to keep
secrets (mnemonic, BIP32 extended keys, derived private keys, NaCl session
keys, signed PSBTs) from leaking on crash or live introspection:

- `RLIMIT_CORE = 0` disables core dumps for the process, preventing tools
  like `systemd-coredump(8)` from writing the address space to disk
- `prctl(PR_SET_DUMPABLE, 0)` blocks non-privileged `ptrace` and
  `/proc/$pid/mem` reads from peer processes in the same user namespace

Set `JOINMARKET_DISABLE_PROCESS_HARDENING=1` to opt out (only useful when
debugging with gdb or rr).

`verify-password` and `showseed` warn on stderr when a password is supplied as a
command-line argument. Prefer their hidden prompt; argument values can remain
visible in process listings and shell history despite the warning. Direct
Bitcoin Core and Neutrino backends also warn for non-loopback HTTP endpoints,
including private LAN/container names. Such endpoints need a trusted transport
or HTTPS; the warning does not change routing or reject the configuration.

These mitigations do not protect anonymous pages that get paged out to
swap or written to a hibernation image. Operators who hold non-trivial
funds should also:

- enable encrypted swap (for example LUKS-backed swap with a random key
  on each boot, or zram-swap, so paged-out pages never persist plaintext)
- disable hibernation, or back the hibernation partition with the same
  encrypted volume as `/`
- avoid running daemons on systems with `kernel.yama.ptrace_scope = 0`
  (Ubuntu's default is `1`, which is fine; RHEL-style systems should
  set this in `/etc/sysctl.d/`)
- prefer running daemons under a dedicated unprivileged user account
  and, where possible, a `systemd` unit with
  `ProtectKernelTunables=`, `ProtectControlGroups=`,
  `PrivateTmp=`, and `NoNewPrivileges=`

For protocol-level details, see [Protocol](protocol.md) and [Privacy](privacy.md).
For the maker-side pre-sign checklist, see
[Maker Verification Checklist](maker-verification-checklist.md).
