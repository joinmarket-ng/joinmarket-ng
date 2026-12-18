"""
Neutrino (BIP157/BIP158) light client blockchain backend.

Lightweight alternative to running a full Bitcoin node.
Uses compact block filters for privacy-preserving SPV operation.

The Neutrino client runs as a separate Go process and communicates via gRPC.
This backend wraps the neutrino gRPC API for the JoinMarket wallet.

Reference: https://github.com/lightninglabs/neutrino

Neutrino-compatible Protocol Support:
This backend implements verify_utxo_with_metadata() for Neutrino-compatible
UTXO verification. When peers provide scriptPubKey and blockheight hints
(via neutrino_compat feature flag), this backend can verify UTXOs without
arbitrary queries by:
1. Adding the scriptPubKey to the watch list
2. Rescanning from the hinted blockheight
3. Downloading matching blocks via compact block filters
4. Extracting and verifying the UTXO
"""

from __future__ import annotations

import asyncio
import math
import ssl
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TypeGuard
from urllib.parse import urlsplit

import httpx
from jmcore.constants import MAX_MONEY
from jmcore.secure_files import atomic_write_private
from loguru import logger

from jmwallet.backends._transport_security import warn_if_unencrypted_remote_http
from jmwallet.backends.base import (
    UTXO,
    BlockchainBackend,
    BondVerificationRequest,
    BondVerificationResult,
    Transaction,
    UTXOVerificationResult,
    WalletTxEntry,
)

# Genesis block hashes per Bitcoin network. Used to detect when the neutrino
# server is serving a different chain than JoinMarket is configured for, which
# would otherwise silently produce an empty wallet on the wrong network.
GENESIS_BLOCK_HASHES: dict[str, str] = {
    "mainnet": "000000000019d6689c085ae165831e934ff763ae46a2a6c172b3f1b60a8ce26f",
    "testnet": "000000000933ea01ad0ee984209779baaec3ced90fa3f408719526f8d77f4943",
    "signet": "00000008819873e925422c1ff0f99f7cc9bbb232af63a077a480a3633bee1ef6",
    "regtest": "0f9188f13cb7b2c71f2a335e3a4fc328bf5beb436012afca590b1a11466e2206",
}

_HASH_TO_NETWORK: dict[str, str] = {h: n for n, h in GENESIS_BLOCK_HASHES.items()}

# Fidelity bond timelocks start at timenumber 0 (January 2020) and mainnet block
# 610000 was mined in late December 2019. Locktimes only constrain spending, so
# this is a policy floor rather than proof: a bond address funded before it,
# which predates the bond format itself, is treated as not found.
FIDELITY_BOND_EPOCH_HEIGHT_MAINNET = 610_000

# POST /v1/utxos/lookup accepts at most this many outpoints per request.
_BOND_BATCH_MAX_OUTPOINTS = 1000
# The server's filter prefetch must be this close to the tip before a batch
# lookup reaches down to the prefetch start; otherwise deep filters may have to
# be fetched from peers one at a time.
_BOND_BATCH_PREFETCH_TIP_SLACK = 144
# Upper bound on honoring Retry-After from a busy batch lookup before falling
# back to per-bond lookups.
_BOND_BATCH_MAX_RETRY_AFTER_SECONDS = 30.0

# Counterparty fidelity bonds are looked up at least this far back from the
# tip, whatever the wallet's own scan settings. It matches the neutrino-api
# default compact filter prefetch window (about two years).
PEER_BOND_LOOKBACK_BLOCKS = 105_120


class NeutrinoNetworkMismatchError(Exception):
    """Raised when the neutrino server is serving a different network."""


class NeutrinoTOFUPinningError(Exception):
    """Raised when HTTPS certificate trust-on-first-use pinning fails."""


class _UTXOVerificationUnavailableError(Exception):
    """Raised when a single-outpoint verification cannot reach the backend."""


def _is_valid_money(value: Any, *, positive: bool = False) -> TypeGuard[int]:
    """Return whether an API-supplied satoshi value is within Bitcoin's money range."""
    return type(value) is int and value <= MAX_MONEY and (value > 0 if positive else value >= 0)


@dataclass
class ServerCapabilities:
    """Detected capabilities of the neutrino-api server.

    Populated once on first successful connection via
    ``NeutrinoBackend._detect_server_capabilities()``.  Provides
    feature-flag information that allows the backend to degrade
    gracefully when running against older server versions.
    """

    #: True once detection has run (even if probes failed).
    detected: bool = False

    #: ``GET /v1/rescan/status`` is available (v0.7.0+).
    has_rescan_status: bool = False

    #: Rescan status includes ``last_start_height``/``last_scanned_tip``
    #: (v0.9.0+ with persistent state).
    has_persistent_rescan_state: bool = False

    #: ``POST /v1/rescan`` accepts ``force: true`` to bypass global
    #: persisted-range skipping for newly watched addresses.
    has_force_rescan: bool = False

    #: Server runs the watched-only mempool tracker (neutrino-api 1.3.0+).
    #: When true, ``/v1/utxos`` accepts ``include_mempool``, the response
    #: may contain unconfirmed entries with ``height == 0``, and
    #: ``/v1/tx/{txid}`` is implemented for watched mempool txs.
    has_mempool_tracker: bool = False

    #: Server persists confirmed transaction history and serves
    #: ``GET /v1/transactions`` (neutrino-api 1.4.0+). When true, the daemon
    #: transaction monitor can enumerate wallet transactions for WebSocket
    #: notifications; otherwise it stays idle for this backend.
    has_tx_enumeration: bool = False

    #: Extra fields returned by ``/v1/status`` (informational).
    status_fields: dict[str, Any] = field(default_factory=dict)


class NeutrinoBackend(BlockchainBackend):
    """
    Blockchain backend using Neutrino light client.

    Neutrino is a privacy-preserving Bitcoin light client that uses
    BIP157/BIP158 compact block filters instead of traditional SPV.

    Communication with the neutrino daemon is via REST API.
    The neutrino daemon should be running alongside this client.
    """

    supports_watch_address: bool = True
    # The client implements the enumeration protocol; whether the *connected*
    # server actually supports it (neutrino-api 1.4.0+, tx_history_enabled) is
    # resolved at call time in ``list_wallet_transactions_since``, which
    # degrades to an empty result with a one-time warning against old servers.
    supports_tx_enumeration: bool = True
    supports_address_usage: bool = True
    _INITIAL_RESCAN_TIMEOUT_SECONDS: float = 1800.0
    _EXPLICIT_RESCAN_POLL_SECONDS: float = 5.0
    _ONGOING_INITIAL_RESCAN_CHECK_TIMEOUT_SECONDS: float = 30.0
    _TRIVIAL_RESCAN_BLOCKS: int = 1000
    _UTXO_VERIFICATION_ATTEMPTS: int = 3
    # A 504 consumes the server's full 25-second historical lookup budget.
    # More than one retry would exceed the taker's default 60-second response
    # timeout before the maker can return a protocol error.
    _UTXO_VERIFICATION_ATTEMPTS_AFTER_GATEWAY_TIMEOUT: int = 2
    # New neutrino-api servers budget 25 seconds for a lookup, then finish the
    # current bounded peer query before returning. Leave enough client time to
    # receive that retryable response while still bounding older servers.
    _UTXO_VERIFICATION_ATTEMPT_TIMEOUT_SECONDS: float = 65.0
    _UTXO_VERIFICATION_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({408, 425, 429})
    _WATCH_ADDRESS_REMOVAL_BATCH_SIZE: int = 1000

    def __init__(
        self,
        neutrino_url: str = "http://127.0.0.1:8334",
        network: str = "mainnet",
        add_peers: list[str] | None = None,
        data_dir: str = "/data/neutrino",
        scan_start_height: int | None = None,
        scan_lookback_blocks: int = 105120,
        tls_cert_path: str | None = None,
        auth_token: str | None = None,
        include_mempool: bool = True,
        fee_estimate_url: str | None = None,
        fee_estimate_proxy: str | None = None,
    ):
        """
        Initialize Neutrino backend.

        Args:
            neutrino_url: URL of the neutrino REST API (default port 8334)
            network: Bitcoin network (mainnet, testnet, regtest, signet)
            add_peers: Preferred peer addresses to add (optional)
            data_dir: Directory for neutrino data (headers, filters)
            scan_start_height: Block height to start initial rescan from (optional).
                If set, skips scanning blocks before this height during initial wallet sync.
                Critical for performance on mainnet/signet where scanning from genesis is slow.
                If None, a smart default is computed at first sync using scan_lookback_blocks.
            scan_lookback_blocks: Number of blocks to look back from the chain tip when
                scan_start_height is not set. Defaults to 105120 (~2 years of blocks).
                The window start is floored at SegWit activation (_min_valid_blockheight),
                which also applies on mainnet.
            tls_cert_path: Path to neutrino-api TLS certificate for HTTPS verification.
                When set, the client connects over HTTPS and pins the server certificate.
            auth_token: API bearer token for neutrino-api authentication.
                Sent as ``Authorization: Bearer <token>`` on every request.
            include_mempool: When true (default), include unconfirmed entries from the
                neutrino-api watched-mempool tracker in UTXO listings, and overlay
                mempool spends on single-UTXO checks. Has no effect when the server
                does not expose the tracker (older neutrino-api or operator-disabled).
            fee_estimate_url: External HTTP fee estimate source (mempool.space
                recommended, Esplora /fee-estimates, or LND fee.url JSON format).
                Several comma-separated URLs are tried in order. ``None`` selects
                the network's onion-first fallback chain, but only when
                ``fee_estimate_proxy`` is available, so no third-party clearnet
                request happens by default. ``"off"`` (or empty) disables external
                fee estimation entirely.
            fee_estimate_proxy: SOCKS proxy URL (``socks5h://host:port``) used for
                fee source requests, typically the Tor SOCKS port.
        """
        self.neutrino_url = neutrino_url.rstrip("/")
        warn_if_unencrypted_remote_http(self.neutrino_url)
        self.network = network
        self.add_peers = add_peers or []
        self.data_dir = data_dir
        self.include_mempool = include_mempool

        # Store auth settings for client (re-)creation in close().
        self._tls_cert_path = tls_cert_path
        self._auth_token = auth_token

        # TLS trust-on-first-use (TOFU) state.
        # When the URL is HTTPS but no pinned certificate is available yet, the
        # backend fetches the server's certificate on the first request and pins
        # it (persisting to ``tls_cert_path`` when set, otherwise in memory).
        self._is_https = urlsplit(self.neutrino_url).scheme == "https"
        self._pinned_cert_pem: str | None = None
        self._tofu_pending = self._is_https and not self._has_pinned_cert_file()
        self._tofu_lock = asyncio.Lock()

        # Network verification (genesis hash) runs once on first sync.
        self._network_verified = False

        self.client = self._build_http_client()

        # Cache for watched addresses (neutrino needs to know what to scan for)
        self._watched_addresses: set[str] = set()
        self._watched_outpoints: set[tuple[str, int]] = set()
        self._address_usage_cache: set[str] | None = None

        # Security limits to prevent DoS via excessive watch list / rescan abuse
        self._max_watched_addresses: int = 10000  # Maximum addresses to track
        self._max_rescan_depth: int = 100000  # Maximum blocks to rescan (roughly 2 years)
        self._min_valid_blockheight: int = 481824  # SegWit activation (mainnet)
        # For testnet/regtest, this will be adjusted based on network

        # Block filter cache
        self._filter_header_tip: int = 0
        self._synced: bool = False

        # Track if we've done the initial rescan
        self._initial_rescan_done: bool = False
        self._initial_rescan_started: bool = False

        # Track the last block height we rescanned to (for incremental rescans)
        self._last_rescan_height: int = 0

        # Track if we just triggered a rescan (to avoid waiting multiple times)
        self._rescan_in_progress: bool = False

        # Track if we just completed a rescan (to enable retry logic for async UTXO lookups)
        self._just_rescanned: bool = False

        # Serializes newly-watched-address backfills within this process so
        # concurrent callers cannot query half-scanned state.
        self._ensure_scan_lock = asyncio.Lock()

        # Adjust minimum blockheight based on network
        if network == "regtest":
            self._min_valid_blockheight = 0  # Regtest can have any height
        elif network == "testnet":
            self._min_valid_blockheight = 834624  # Approximate SegWit on testnet
        elif network == "signet":
            self._min_valid_blockheight = 0  # Signet started with SegWit
        self._bond_epoch_height: int = (
            FIDELITY_BOND_EPOCH_HEIGHT_MAINNET
            if network == "mainnet"
            else self._min_valid_blockheight
        )

        # Store the explicit user override (may be None).
        self._explicit_scan_start_height: int | None = scan_start_height
        self._scan_lookback_blocks: int = scan_lookback_blocks

        # External fee estimation (issue #566 follow-up). Resolved once here;
        # an empty list means disabled and estimate_fee() falls back to
        # conservative static defaults.
        self._fee_estimate_proxy = fee_estimate_proxy
        self._fee_estimate_urls = self._resolve_fee_estimate_urls(fee_estimate_url)
        self._fee_estimates_cache: dict[int, float] | None = None
        self._fee_estimates_fetched_at: float = 0.0
        self._fee_estimates_ttl_seconds: float = 300.0

        # Wallet creation height hint (set later via set_wallet_creation_height).
        self._wallet_creation_height: int | None = None

        # Widen-only scan floor from a completed explicit rescan (set via
        # set_wallet_scan_floor). Later default scan starts use min(default, floor).
        self._wallet_scan_floor: int | None = None

        # _scan_start_height is resolved lazily in _resolve_scan_start_height()
        # once we know the chain tip.  For now, use the explicit value or a
        # placeholder that will be overwritten before the first rescan.
        self._scan_start_height: int = (
            scan_start_height if scan_start_height is not None else self._min_valid_blockheight
        )

        # Server capability detection (populated once on first connection).
        self._server_capabilities = ServerCapabilities()
        # One-time warning guard when the server lacks tx-history support.
        self._warned_no_tx_enumeration = False

    def _has_pinned_cert_file(self) -> bool:
        """Return True when a usable pinned TLS certificate file is configured."""
        if not self._tls_cert_path:
            return False
        return Path(self._tls_cert_path).expanduser().is_file()

    def _build_ssl_context(self) -> ssl.SSLContext | bool:
        """Build the TLS verification setting for the HTTPS client.

        Returns an ``ssl.SSLContext`` that pins the neutrino-api certificate
        when pin material is available, or ``False`` (verification disabled)
        as a placeholder while TOFU pinning is still pending. The placeholder
        client is never used for a real request: ``_maybe_pin_certificate()``
        runs before the first call and rebuilds the client with a real pin.
        """
        cadata: str | None = None
        cafile: str | None = None
        if self._pinned_cert_pem is not None:
            cadata = self._pinned_cert_pem
        elif self._has_pinned_cert_file():
            cafile = str(Path(self._tls_cert_path).expanduser())  # type: ignore[arg-type]
        else:
            return False

        ctx = ssl.create_default_context(cafile=cafile, cadata=cadata)
        # The neutrino-api self-signed certificate only contains SANs for
        # localhost/127.0.0.1/::1. When connecting via a Docker service name the
        # hostname won't match. Since we pin the exact certificate (TOFU model,
        # like SSH), hostname verification is redundant: the certificate itself
        # is the identity.
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
        logger.debug(f"Neutrino HTTPS pinned to {'in-memory cert' if cadata else cafile}")
        return ctx

    def _build_http_client(self) -> httpx.AsyncClient:
        """Create an ``httpx.AsyncClient`` with optional TLS pinning and auth."""
        kwargs: dict[str, Any] = {"timeout": 300.0, "trust_env": False}

        if self._is_https:
            kwargs["verify"] = self._build_ssl_context()

        if self._auth_token:
            kwargs["headers"] = {"Authorization": f"Bearer {self._auth_token}"}
            logger.debug("Neutrino API authentication enabled (Bearer token)")

        return httpx.AsyncClient(**kwargs)

    async def _maybe_pin_certificate(self) -> None:
        """Fetch and pin the neutrino TLS certificate on first use (TOFU).

        Runs at most once. When ``tls_cert_path`` is configured the fetched
        certificate is persisted there so future connections verify against it;
        otherwise it is pinned in memory for the current session only. A failed
        fetch or configured-path write raises before the API client can make an
        HTTPS request.
        """
        if not self._tofu_pending:
            return
        async with self._tofu_lock:
            if not self._tofu_pending:
                return

            split = urlsplit(self.neutrino_url)
            host = split.hostname or "127.0.0.1"
            port = split.port or 443
            try:
                pem = await asyncio.to_thread(ssl.get_server_certificate, (host, port), timeout=10)
            except Exception as exc:
                logger.warning(
                    f"Could not fetch neutrino TLS certificate from {host}:{port} "
                    f"for trust-on-first-use pinning: {exc}"
                )
                raise NeutrinoTOFUPinningError(
                    f"Could not pin the neutrino TLS certificate from {host}:{port}; "
                    "refusing the HTTPS API request."
                ) from exc

            persisted_to: str | None = None
            if self._tls_cert_path:
                cert_path = Path(self._tls_cert_path).expanduser()
                try:
                    atomic_write_private(cert_path, pem.encode("ascii"))
                    persisted_to = str(cert_path)
                except (OSError, UnicodeError, ValueError) as exc:
                    logger.warning(
                        f"Could not persist pinned neutrino certificate to {cert_path}: {exc}"
                    )
                    raise NeutrinoTOFUPinningError(
                        f"Could not persist the neutrino TLS certificate to {cert_path}; "
                        "refusing the HTTPS API request."
                    ) from exc

            if persisted_to is None:
                self._pinned_cert_pem = pem

            # Rebuild the client so subsequent requests use the pinned cert.
            old_client = self.client
            try:
                self.client = self._build_http_client()
            except Exception as exc:
                if persisted_to is None:
                    self._pinned_cert_pem = None
                raise NeutrinoTOFUPinningError(
                    "Could not create a pinned Neutrino HTTPS client; refusing the API request."
                ) from exc
            self._tofu_pending = False
            await old_client.aclose()

            if persisted_to:
                logger.info(
                    "Pinned neutrino TLS certificate (trust-on-first-use) and saved "
                    f"it to {persisted_to}. Future connections verify against it."
                )
            else:
                logger.info(
                    "Pinned neutrino TLS certificate (trust-on-first-use) for this session."
                )

    async def _verify_network(self, *, require_success: bool = False) -> None:
        """Abort if the neutrino server serves a different network (genesis hash).

        Normal sync treats a failed genesis lookup as retryable. Destructive
        operations pass ``require_success=True`` so no state changes can reach
        an unverified server. A confirmed mismatch always raises
        ``NeutrinoNetworkMismatchError``.
        """
        if self._network_verified:
            return
        expected = GENESIS_BLOCK_HASHES.get(self.network)
        if expected is None:
            self._network_verified = True
            return
        try:
            genesis = await self.get_block_hash(0)
        except Exception as exc:
            logger.warning(f"Could not verify neutrino network (genesis fetch failed): {exc}")
            if require_success:
                raise RuntimeError(
                    "Could not verify the Neutrino server network; refusing destructive cleanup"
                ) from exc
            return
        if genesis.lower() != expected.lower():
            actual = _HASH_TO_NETWORK.get(genesis.lower(), "unknown")
            raise NeutrinoNetworkMismatchError(
                f"Neutrino server is on the '{actual}' network but JoinMarket is "
                f"configured for '{self.network}' (genesis {genesis} != {expected}). "
                f"Point neutrino_url at a '{self.network}' neutrino-api instance or "
                "set the matching network in your configuration."
            )
        self._network_verified = True
        logger.debug(f"Neutrino network verified: {self.network}")

    def set_wallet_creation_height(self, height: int | None) -> None:
        """Use wallet creation height as scan start if no explicit override.

        When the wallet was created at a known block height, there is no
        need to scan blocks before that point.  This takes priority over
        the lookback-based default but NOT over an explicit
        ``scan_start_height`` set by the user in config.

        Passing ``None`` clears any previously set creation height hint.
        """
        if height is None:
            self._wallet_creation_height = None
            logger.debug("Cleared wallet creation height hint")
            return

        if not isinstance(height, int) or isinstance(height, bool):
            logger.warning(f"Ignoring non-integer creation_height={height!r}")
            return

        if height < 0:
            logger.warning(f"Ignoring invalid negative creation_height={height}")
            return

        if self._explicit_scan_start_height is not None:
            logger.debug(
                f"Ignoring creation_height={height}, "
                f"explicit scan_start_height={self._explicit_scan_start_height} takes priority"
            )
            return
        self._wallet_creation_height = height
        logger.info(f"Wallet creation height set to {height} (will use as scan start hint)")

    def set_wallet_scan_floor(self, height: int | None) -> None:
        """Widen later default scan starts down to ``height``.

        The floor is the lowest height a completed explicit rescan covered. It
        only ever lowers a default start and never raises one, so it is applied
        as ``min(default, floor)``. A wallet creation height still takes
        priority over it.

        Passing ``None`` clears any previously set floor.
        """
        if height is None:
            self._wallet_scan_floor = None
            logger.debug("Cleared wallet scan floor")
            return

        if not isinstance(height, int) or isinstance(height, bool):
            logger.warning(f"Ignoring non-integer scan floor={height!r}")
            return

        if height < 0:
            logger.warning(f"Ignoring invalid negative scan floor={height}")
            return

        self._wallet_scan_floor = max(height, self._min_valid_blockheight)
        logger.debug(f"Wallet scan floor set to {self._wallet_scan_floor}")

    @property
    def server_capabilities(self) -> ServerCapabilities:
        """Return the detected server capabilities (read-only)."""
        return self._server_capabilities

    async def _detect_server_capabilities(self) -> None:
        """Probe neutrino-api endpoints once to determine server capabilities.

        Called automatically during the first ``wait_for_sync()`` call.
        Results are cached in ``_server_capabilities`` for the lifetime
        of the backend instance (reset on ``close()``).

        The detection is best-effort: network errors are logged as
        warnings and treated as "capability not available".
        """
        if self._server_capabilities.detected:
            return

        caps = self._server_capabilities

        # --- Probe /v1/status (always available) ---
        try:
            status = await self._api_call("GET", "v1/status")
            caps.status_fields = dict(status) if isinstance(status, dict) else {}
            # neutrino-api 1.3.0+ exposes the watched-only mempool tracker.
            # We only consider it available when the server explicitly says
            # mempool_enabled is true; the mere presence of the field means
            # the server is new enough but the operator may have disabled
            # the tracker, in which case we fall back to chain-only.
            caps.has_mempool_tracker = bool(status.get("mempool_enabled", False))
            # neutrino-api 1.4.0+ persists confirmed tx history and serves
            # GET /v1/transactions.
            caps.has_tx_enumeration = bool(status.get("tx_history_enabled", False))
            logger.debug(
                "Neutrino server: block_height={}, filter_height={}, synced={}, "
                "mempool_tracker={}, tx_history={}",
                status.get("block_height", "?"),
                status.get("filter_height", "?"),
                status.get("synced", "?"),
                caps.has_mempool_tracker,
                caps.has_tx_enumeration,
            )
        except Exception as exc:
            logger.warning(f"Could not probe neutrino-api /v1/status: {exc}")
            return

        # --- Probe /v1/rescan/status (v0.7.0+) ---
        try:
            rescan_status = await self._api_call("GET", "v1/rescan/status")
            caps.has_rescan_status = True
            caps.has_force_rescan = bool(rescan_status.get("force_rescan_supported", False))

            # Check for persistent state fields (v0.9.0+)
            if "last_start_height" in rescan_status and "last_scanned_tip" in rescan_status:
                caps.has_persistent_rescan_state = True
                logger.debug(
                    "Neutrino rescan state: last_start={}, last_tip={}, in_progress={}",
                    rescan_status.get("last_start_height", 0),
                    rescan_status.get("last_scanned_tip", 0),
                    rescan_status.get("in_progress", False),
                )
            else:
                logger.debug(
                    "Neutrino rescan status available (no persistent state -- "
                    "server older than v0.9.0)"
                )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                logger.warning(
                    "GET /v1/rescan/status returned 404 -- neutrino-api may be "
                    "older than v0.7.0. Rescan completion polling will not work; "
                    "consider upgrading to v0.9.0+."
                )
            else:
                logger.warning(f"Rescan status probe failed: {exc}")
        except Exception as exc:
            logger.warning(f"Rescan status probe failed: {exc}")

        caps.detected = True

        # Summary log line
        features = []
        if caps.has_rescan_status:
            features.append("rescan-status")
        if caps.has_persistent_rescan_state:
            features.append("persistent-state")
        if caps.has_force_rescan:
            features.append("force-rescan")
        if caps.has_mempool_tracker:
            features.append("mempool-tracker")
        if caps.has_tx_enumeration:
            features.append("tx-history")
        if features:
            logger.info(f"Neutrino server capabilities: {', '.join(features)}")
        else:
            logger.warning(
                "Neutrino server has no detected advanced capabilities. "
                "Upgrade to neutrino-api v0.9.0+ for best performance."
            )

    async def list_wallet_transactions_since(
        self, cursor: str | None
    ) -> tuple[list[WalletTxEntry], str | None]:
        """Enumerate watched transactions via ``GET /v1/transactions``.

        The cursor is the ``since_height`` as a decimal string; ``None`` starts
        from height 0. Confirmed records include raw hex inline (so the tx
        monitor need not fetch them separately, which neutrino cannot do for
        confirmed txs). Returns an empty result -- with a one-time warning --
        when the connected server predates neutrino-api 1.4.0 and does not
        advertise ``tx_history_enabled``.
        """
        if not self._server_capabilities.detected:
            await self._detect_server_capabilities()
        if not self._server_capabilities.detected:
            # A transient status failure must not permanently cache the server
            # as incapable. The monitor will retry capability detection on its
            # next poll.
            return [], cursor
        if not self._server_capabilities.has_tx_enumeration:
            if not self._warned_no_tx_enumeration:
                logger.warning(
                    "Neutrino server does not support transaction history "
                    "(GET /v1/transactions); upgrade to neutrino-api 1.4.0+ for "
                    "WebSocket transaction notifications. Monitoring stays idle."
                )
                self._warned_no_tx_enumeration = True
            # A successful capability probe is a complete baseline even when
            # this server cannot enumerate transactions. Return a stable
            # sentinel so lifecycle callers do not wait for readiness forever.
            return [], cursor or "unsupported"

        since_height = 0
        if cursor:
            try:
                since_height = int(cursor)
            except ValueError:
                since_height = 0

        try:
            result = await self._api_call(
                "GET", "v1/transactions", params={"since_height": since_height}
            )
        except Exception as exc:
            logger.debug("Neutrino transaction enumeration failed")
            logger.bind(sensitive=True).debug("Neutrino /v1/transactions failure detail: {}", exc)
            return [], cursor

        if not isinstance(result, dict):
            return [], cursor

        entries: list[WalletTxEntry] = []
        for rec in result.get("transactions", []):
            if not isinstance(rec, dict):
                continue
            record_addresses = rec.get("addresses", [])
            if isinstance(record_addresses, str):
                record_addresses = [record_addresses]
            if (
                isinstance(record_addresses, list)
                and record_addresses
                and self._watched_addresses.isdisjoint(
                    address for address in record_addresses if isinstance(address, str)
                )
            ):
                # Transaction history is daemon-global. Exclude records that
                # explicitly belong only to other wallets sharing the server.
                # Address-less spend records remain candidates because a sweep
                # can have no output back to this wallet.
                continue
            txid = rec.get("txid")
            if not txid:
                continue
            confirmed = bool(rec.get("confirmed", False))
            height = int(rec.get("height", 0) or 0)
            entries.append(
                WalletTxEntry(
                    txid=txid,
                    # Confirmations are not reported per-record; 1 is enough for
                    # the monitor to distinguish confirmed from mempool (0).
                    confirmations=1 if confirmed else 0,
                    block_height=height if confirmed else None,
                    category=str(rec.get("direction", "")),
                    raw=str(rec.get("hex", "")),
                )
            )

        new_cursor = result.get("cursor")
        cursor_str = str(new_cursor) if isinstance(new_cursor, int) else cursor
        return entries, cursor_str

    async def address_has_history(self, address: str) -> bool | None:
        """Verify receive history after establishing historical scan coverage."""
        if not self._server_capabilities.detected:
            await self._detect_server_capabilities()
        if (
            not self._server_capabilities.detected
            or not self._server_capabilities.has_tx_enumeration
        ):
            return None

        try:
            await self.ensure_addresses_scanned([address])
        except Exception as exc:
            logger.warning("Could not establish Neutrino history coverage for an address")
            logger.bind(sensitive=True).warning(
                "Could not establish Neutrino history coverage for {}: {}", address, exc
            )
            return None
        return await super().address_has_history(address)

    async def get_address_usage(self, addresses: list[str]) -> set[str] | None:
        """Return watched addresses with receive history, including spent outputs."""
        if not addresses:
            return set()
        if not self._server_capabilities.detected:
            await self._detect_server_capabilities()
        if not self._server_capabilities.detected:
            return None
        if not self._server_capabilities.has_tx_enumeration:
            return None

        if self._address_usage_cache is None:
            try:
                result = await self._api_call("GET", "v1/transactions", params={"since_height": 0})
            except Exception as exc:
                logger.warning("Could not enumerate Neutrino address history")
                logger.bind(sensitive=True).warning(
                    "Neutrino address history enumeration detail: {}", exc
                )
                return None
            if not isinstance(result, dict):
                return None

            used: set[str] = set()
            for record in result.get("transactions", []):
                if not isinstance(record, dict):
                    continue
                record_addresses = record.get("addresses", [])
                if isinstance(record_addresses, str):
                    record_addresses = [record_addresses]
                if isinstance(record_addresses, list):
                    used.update(address for address in record_addresses if isinstance(address, str))
            self._address_usage_cache = used

        return set(addresses) & self._address_usage_cache

    async def _api_call(
        self,
        method: str,
        endpoint: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        expected_status_codes: frozenset[int] | None = None,
    ) -> Any:
        """Make an API call to the neutrino daemon.

        Args:
            expected_status_codes: HTTP status codes the caller handles as a
                normal "miss" rather than a failure. They are logged at debug
                instead of error so they do not alarm operators; the exception
                is still raised for the caller to handle. ``404`` is always
                treated this way. For example ``GET /v1/tx/{txid}`` returns
                ``501 Not Implemented`` for any txid that is not a currently
                watched mempool transaction, which ``get_transaction`` declares
                as expected.
        """
        # Pin the TLS certificate on first use before any real request.
        await self._maybe_pin_certificate()

        url = f"{self.neutrino_url}/{endpoint}"

        try:
            if method == "GET":
                response = await self.client.get(url, params=params)
            elif method == "POST":
                response = await self.client.post(url, json=data)
            elif method == "DELETE":
                response = await self.client.request("DELETE", url, params=params, json=data)
            else:
                raise ValueError(f"Unsupported HTTP method: {method}")

            response.raise_for_status()
            return response.json()

        except httpx.HTTPStatusError as e:
            # 404 responses are expected during normal operation (unconfirmed
            # txs, spent UTXOs). Callers may declare additional codes they treat
            # as a miss (e.g. 501 from /v1/tx/{txid} for a non-watched tx). Log
            # those at debug to avoid confusing users; the exception is still
            # raised so the caller can handle the miss.
            status_code = e.response.status_code
            expected = expected_status_codes or frozenset()
            if status_code == 404 or status_code in expected:
                logger.debug(f"Neutrino API returned {status_code}: {endpoint}")
            else:
                logger.error("Neutrino API call failed")
                logger.bind(sensitive=True).error(
                    f"Neutrino API call failed: {endpoint} - {type(e).__name__}: {e}"
                )
            raise
        except httpx.HTTPError as e:
            logger.error("Neutrino API call failed")
            logger.bind(sensitive=True).error(
                f"Neutrino API call failed: {endpoint} - {type(e).__name__}: {e}"
            )
            raise

    async def remove_watch_addresses(self, addresses: list[str]) -> tuple[int, int]:
        """Remove persisted Neutrino watch state in bounded idempotent batches.

        Returns the aggregate ``(removed_addresses, removed_utxos)`` reported by
        the server. A server without the endpoint, or one currently rescanning,
        is surfaced as an actionable error so callers can preserve local wallet
        state and retry later.
        """
        if not addresses:
            return 0, 0
        await self._verify_network(require_success=True)

        removed_addresses = 0
        removed_utxos = 0
        for offset in range(0, len(addresses), self._WATCH_ADDRESS_REMOVAL_BATCH_SIZE):
            chunk = addresses[offset : offset + self._WATCH_ADDRESS_REMOVAL_BATCH_SIZE]
            try:
                response = await self._api_call(
                    "DELETE",
                    "v1/watch/addresses",
                    data={"addresses": chunk},
                )
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                if status_code == 404:
                    raise RuntimeError(
                        "The configured neutrino-api does not support watched-address removal. "
                        "Upgrade neutrino-api before deleting this wallet."
                    ) from exc
                if status_code == 409:
                    raise RuntimeError(
                        "Neutrino watched-address cleanup cannot run while a rescan is active. "
                        "Wait for the rescan to finish and retry wallet deletion."
                    ) from exc
                raise

            if not isinstance(response, dict):
                raise ValueError("Invalid Neutrino watched-address removal response")
            counts: list[int] = []
            for response_field in ("removed_addresses", "removed_utxos"):
                value = response.get(response_field)
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError(
                        "Invalid Neutrino watched-address removal response field "
                        f"{response_field!r}"
                    )
                counts.append(value)
            removed_addresses += counts[0]
            removed_utxos += counts[1]
            self._watched_addresses.difference_update(chunk)
            self._address_usage_cache = None

        return removed_addresses, removed_utxos

    async def _wait_for_rescan(
        self,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        require_started: bool = False,
        start_timeout: float = 10.0,
    ) -> bool:
        """Wait for rescan completion and report whether it was confirmed."""
        status = await self._wait_for_rescan_status(
            timeout=timeout,
            poll_interval=poll_interval,
            require_started=require_started,
            start_timeout=start_timeout,
        )
        return status is not None

    async def _wait_for_rescan_status(
        self,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        require_started: bool = False,
        start_timeout: float = 10.0,
    ) -> dict[str, Any] | None:
        """
        Wait until the neutrino daemon reports no rescan is in progress.

        Polls ``GET /v1/rescan/status`` every *poll_interval* seconds until
        ``in_progress`` is False or *timeout* is exceeded.

        Args:
            timeout: Maximum seconds to wait (default 300 s / 5 min).
            poll_interval: Seconds between status polls (default 2 s).
            require_started: If True, require observing ``in_progress=True`` at
                least once before accepting completion.
            start_timeout: Seconds to wait for ``in_progress=True`` to appear
                when ``require_started`` is enabled.

        Returns:
            The terminal status response if completion was confirmed, otherwise
            None (timeout or endpoint error).
        """
        # When the server does not expose /v1/rescan/status, polling is
        # pointless.  Fall back immediately so the caller uses a fixed delay.
        if self._server_capabilities.detected and not self._server_capabilities.has_rescan_status:
            logger.debug("Server lacks /v1/rescan/status; cannot poll for completion")
            return None

        start = asyncio.get_event_loop().time()
        saw_in_progress = False
        while True:
            try:
                status = await self._api_call("GET", "v1/rescan/status")
                in_progress = bool(status.get("in_progress", False))
                if in_progress:
                    saw_in_progress = True
                elif require_started and not saw_in_progress:
                    elapsed = asyncio.get_event_loop().time() - start
                    if elapsed < start_timeout:
                        await asyncio.sleep(poll_interval)
                        continue
                    logger.warning(
                        "Rescan status never entered in_progress=true; "
                        "treating completion as unconfirmed"
                    )
                    return None

                if not in_progress:
                    return status
            except Exception as e:
                # Endpoint not available (old server version or any error) –
                # do not assume completion.
                if isinstance(e, httpx.HTTPStatusError) and e.response.status_code == 404:
                    logger.warning("GET /v1/rescan/status not available")
                else:
                    logger.warning(f"GET /v1/rescan/status failed ({e})")
                return None

            elapsed = asyncio.get_event_loop().time() - start
            if elapsed >= timeout:
                logger.warning(f"Rescan did not complete within {timeout:.0f}s; proceeding anyway")
                return None

            await asyncio.sleep(poll_interval)

    async def wait_for_sync(self, timeout: float = 300.0) -> bool:
        """
        Wait for neutrino to sync block headers and filters.

        Args:
            timeout: Maximum time to wait in seconds

        Returns:
            True if synced, False if timeout
        """
        start_time = asyncio.get_event_loop().time()
        last_progress_log = start_time

        # Detect server capabilities once on the first sync attempt.
        if not self._server_capabilities.detected:
            await self._detect_server_capabilities()

        while True:
            try:
                status = await self._api_call("GET", "v1/status")

                # Abort early if the server is on the wrong network. Raised
                # past the generic handler below so the mismatch is fatal.
                await self._verify_network()

                synced = status.get("synced", False)
                block_height = status.get("block_height", 0)
                filter_height = status.get("filter_height", 0)

                if synced and block_height == filter_height:
                    self._synced = True
                    self._filter_header_tip = block_height
                    logger.info(f"Neutrino synced at height {block_height}")
                    return True

                now = asyncio.get_event_loop().time()
                # Log progress every 30 seconds at INFO level for user visibility
                if now - last_progress_log >= 30.0:
                    elapsed = now - start_time
                    logger.info(
                        f"Neutrino syncing... headers: {block_height}, "
                        f"filters: {filter_height} ({elapsed:.0f}s elapsed)"
                    )
                    last_progress_log = now
                else:
                    logger.debug(f"Syncing... blocks: {block_height}, filters: {filter_height}")

            except NeutrinoNetworkMismatchError:
                raise
            except Exception as e:
                logger.warning(f"Waiting for neutrino daemon: {e}")

            elapsed = asyncio.get_event_loop().time() - start_time
            if elapsed > timeout:
                logger.error("Neutrino sync timeout")
                return False

            await asyncio.sleep(2.0)

    async def add_watch_address(self, address: str) -> None:
        """
        Add an address to the local watch list.

        In neutrino-api v0.4, address watching is implicit - you just query
        UTXOs or do rescans with the addresses you care about. This method
        tracks addresses locally for convenience.

        Security: Limits the number of watched addresses to prevent memory
        exhaustion attacks.

        Args:
            address: Bitcoin address to watch

        Raises:
            ValueError: If watch list limit exceeded
        """
        if address in self._watched_addresses:
            return

        if len(self._watched_addresses) >= self._max_watched_addresses:
            logger.warning(
                f"Watch list limit reached ({self._max_watched_addresses}). "
                f"Cannot add address: {address[:20]}..."
            )
            raise ValueError(f"Watch list limit ({self._max_watched_addresses}) exceeded")

        self._watched_addresses.add(address)
        logger.bind(sensitive=True).trace(f"Watching address: {address}")

    def get_history_state_id(self) -> str:
        """Scope durable history state to this Neutrino API instance."""
        return f"{super().get_history_state_id()}|{self.neutrino_url}"

    async def add_watch_outpoint(self, txid: str, vout: int) -> None:
        """
        Add an outpoint to the local watch list.

        In neutrino-api v0.4, outpoint watching is done via UTXO queries
        with the address parameter. This method tracks outpoints locally.

        Args:
            txid: Transaction ID
            vout: Output index
        """
        outpoint = (txid, vout)
        if outpoint in self._watched_outpoints:
            return

        self._watched_outpoints.add(outpoint)
        logger.bind(sensitive=True).debug(f"Watching outpoint: {txid}:{vout}")

    async def _get_rescan_coverage(self) -> tuple[int, int]:
        """Query neutrino-api for persisted rescan coverage.

        The neutrino-api ``GET /v1/rescan/status`` endpoint returns metadata
        about the most recent rescan: ``last_start_height`` and
        ``last_scanned_tip``.  These are persisted to disk and survive
        neutrino-api restarts.

        On servers older than v0.9.0 (no persistent state fields), this
        always returns ``(0, 0)`` which forces a fresh rescan -- the safe
        fallback when we cannot know what has been scanned previously.

        Returns:
            ``(last_start_height, last_scanned_tip)``.  Both are 0 when no
            prior rescan has been performed or the endpoint is unavailable.
        """
        # Short-circuit when we already know the server cannot provide this.
        if (
            self._server_capabilities.detected
            and not self._server_capabilities.has_persistent_rescan_state
        ):
            return (0, 0)

        try:
            status = await self._api_call("GET", "v1/rescan/status")
            return (
                int(status.get("last_start_height", 0)),
                int(status.get("last_scanned_tip", 0)),
            )
        except Exception:
            return (0, 0)

    async def _resolve_scan_start_height(
        self, tip_height: int, *, bond_recovery: bool = False
    ) -> int:
        """Compute the effective scan start height for the initial rescan.

        Priority order:
        1. Explicit ``scan_start_height`` from config (widened by the scan floor).
        2. ``creation_height`` from wallet file (if wallet was created at a
           known block height, no need to scan before that; the floor is ignored).
        3. Lookback window from the current chain tip, floored at
           ``_min_valid_blockheight`` and widened by the scan floor.
        4. ``_min_valid_blockheight`` (SegWit activation).

        With ``bond_recovery`` the lookback window never starts after the
        fidelity bond timelock epoch, since a bond can be older than it. The
        scan floor is applied first, so it can only widen that window.

        Returns:
            The block height to start the initial rescan from.
        """
        floor = self._wallet_scan_floor
        if self._explicit_scan_start_height is not None:
            if floor is not None:
                return min(self._explicit_scan_start_height, floor)
            return self._explicit_scan_start_height

        if self._wallet_creation_height is not None:
            start = max(self._wallet_creation_height, self._min_valid_blockheight)
            logger.debug(
                f"Using wallet creation height as scan start: {start} "
                f"(creation={self._wallet_creation_height}, "
                f"min_valid={self._min_valid_blockheight})"
            )
            return start

        if self._scan_lookback_blocks > 0 and tip_height > self._scan_lookback_blocks:
            lookback_height = tip_height - self._scan_lookback_blocks
            start = max(lookback_height, self._min_valid_blockheight)
            if floor is not None:
                start = min(start, floor)
            if bond_recovery:
                start = min(start, self._bond_epoch_height)
        else:
            start = self._min_valid_blockheight

        logger.debug(
            f"Computed scan start height: {start} "
            f"(tip={tip_height}, lookback={self._scan_lookback_blocks}, "
            f"min_valid={self._min_valid_blockheight})"
        )
        return start

    def _peer_bond_scan_start(self, tip_height: int) -> int:
        """Lowest height to look up counterparty fidelity bonds from.

        A peer's bond can be older than this wallet, so the wallet creation
        height never narrows the window. An explicit ``scan_start_height`` or a
        completed scan floor can only widen it, down to the bond epoch.
        """
        lookback = max(self._scan_lookback_blocks, PEER_BOND_LOOKBACK_BLOCKS)
        start = tip_height - lookback
        if self._explicit_scan_start_height is not None:
            start = min(start, self._explicit_scan_start_height)
        if self._wallet_scan_floor is not None:
            start = min(start, self._wallet_scan_floor)
        return max(start, self._bond_epoch_height, 0)

    async def get_utxos(self, addresses: list[str]) -> list[UTXO]:
        """
        Get UTXOs for given addresses using neutrino's rescan capability.

        Neutrino will scan the blockchain using compact block filters
        to find transactions relevant to the watched addresses.

        On first call, ensures the neutrino node is fully synced (headers +
        compact block filters up to the chain tip) before triggering a
        blockchain rescan.  This is critical because scanBlocks() can only
        check filters it has already downloaded -- if the node is still
        syncing, blocks containing funded transactions will be silently missed.

        After initial rescan, automatically rescans if new blocks have arrived
        to detect transactions that occurred after the last scan.
        """
        utxos: list[UTXO] = []

        # Add addresses to watch list
        for address in addresses:
            await self.add_watch_address(address)

        # ---- Ensure neutrino is synced before initial rescan ----
        # Without this, the rescan may run against an incomplete filter set
        # and silently miss blocks that contain our funded transactions.
        if not self._initial_rescan_done and not self._synced:
            logger.info("Waiting for neutrino to sync headers and filters before initial rescan...")
            synced = await self.wait_for_sync(timeout=self._INITIAL_RESCAN_TIMEOUT_SECONDS)
            if not synced:
                logger.warning(
                    "Neutrino did not fully sync within timeout; "
                    "proceeding with rescan on partial filter set "
                    "(balance may be incomplete until next sync)"
                )

        # Get current tip height to check if new blocks have arrived
        current_height = await self.get_block_height()

        # On first UTXO query, trigger a full blockchain rescan to find existing UTXOs
        # This is critical for wallets that were funded before neutrino was watching them
        logger.debug(
            f"get_utxos: _initial_rescan_done={self._initial_rescan_done}, "
            f"watched_addresses={len(self._watched_addresses)}, "
            f"last_rescan={self._last_rescan_height}, current={current_height}"
        )
        if not self._initial_rescan_done and self._watched_addresses:
            # Resolve the scan start height now that we know the chain tip.
            self._scan_start_height = await self._resolve_scan_start_height(current_height)

            # Check if neutrino-api already has rescan coverage for our range.
            # This avoids redundant initial rescans on every CLI invocation --
            # the neutrino-api persists scan metadata to disk, so blocks scanned
            # by a prior process are not re-scanned.
            prior_start, prior_tip = await self._get_rescan_coverage()

            if (
                prior_tip >= current_height
                and prior_start > 0
                and prior_start <= self._scan_start_height
            ):
                # neutrino-api already scanned from our start height to the
                # current tip.  No rescan needed -- just query UTXOs directly.
                logger.debug(
                    f"Neutrino already scanned to tip {prior_tip} "
                    f"(from height {prior_start}); skipping initial rescan"
                )
                self._initial_rescan_done = True
                self._last_rescan_height = prior_tip
                # Don't set _just_rescanned -- no async UTXO indexing to wait for.
            else:
                completed = False
                if not self._initial_rescan_started:
                    # Estimate how many new blocks actually need scanning.
                    effective_prior_tip = max(prior_tip, self._scan_start_height)
                    blocks_to_scan = max(0, current_height - effective_prior_tip)

                    logger.info(
                        f"Performing initial blockchain rescan for "
                        f"{len(self._watched_addresses)} watched addresses "
                        f"from height {self._scan_start_height} to {current_height} "
                        f"(~{blocks_to_scan} blocks to scan)..."
                    )
                    try:
                        await self._api_call(
                            "POST",
                            "v1/rescan",
                            data={
                                "addresses": list(self._watched_addresses),
                                "start_height": self._scan_start_height,
                            },
                        )
                        self._initial_rescan_started = True
                        completed = await self._wait_for_rescan(
                            require_started=True,
                            timeout=self._INITIAL_RESCAN_TIMEOUT_SECONDS,
                        )
                    except Exception as e:
                        self._initial_rescan_started = False
                        logger.warning("Initial rescan failed, will retry on next sync")
                        logger.bind(sensitive=True).warning(
                            f"Initial rescan failed (will retry on next sync): {e}"
                        )
                else:
                    completed = await self._wait_for_rescan(
                        require_started=False,
                        timeout=self._ONGOING_INITIAL_RESCAN_CHECK_TIMEOUT_SECONDS,
                    )

                if completed:
                    self._initial_rescan_done = True
                    self._initial_rescan_started = False
                    self._rescan_in_progress = False
                    self._address_usage_cache = None

                    # Use the actual scanned tip from metadata for accuracy.
                    # This may be higher than *current_height* if new blocks
                    # arrived during the rescan.
                    _, post_tip = await self._get_rescan_coverage()
                    self._last_rescan_height = max(post_tip, current_height)

                    # Only enable UTXO retries when a significant number of
                    # blocks were actually scanned.  For trivial catch-ups
                    # (e.g. a few blocks), async indexing completes instantly
                    # and retries just waste 8-13 seconds on empty wallets.
                    blocks_actually_scanned = max(
                        0, post_tip - max(prior_tip, self._scan_start_height - 1)
                    )
                    if blocks_actually_scanned > self._TRIVIAL_RESCAN_BLOCKS:
                        self._just_rescanned = True
                        logger.info(
                            f"Initial blockchain rescan completed "
                            f"({blocks_actually_scanned} blocks scanned)"
                        )
                    else:
                        logger.info(
                            f"Initial blockchain rescan completed (trivial: "
                            f"{blocks_actually_scanned} blocks, skipping UTXO retries)"
                        )
                else:
                    logger.warning(
                        "Initial rescan completion could not be confirmed; rescan still pending"
                    )
                    self._rescan_in_progress = False
        elif current_height > self._last_rescan_height and not self._rescan_in_progress:
            # New blocks have arrived since last rescan - need to scan them.
            # neutrino-api does NOT automatically watch addresses for new
            # blocks; each rescan must be explicitly triggered.
            # We rescan ALL watched addresses, not just the ones in the
            # current query, because wallet sync happens mixdepth by mixdepth
            # and we need to find outputs to any of our addresses.
            self._rescan_in_progress = True
            logger.debug(
                f"New blocks detected ({self._last_rescan_height} -> {current_height}), "
                f"rescanning for {len(self._watched_addresses)} watched addresses..."
            )
            try:
                # Rescan from just before the last known height to catch edge cases
                start_height = max(0, self._last_rescan_height - 1)

                await self._api_call(
                    "POST",
                    "v1/rescan",
                    data={
                        "addresses": list(self._watched_addresses),
                        "start_height": start_height,
                    },
                )
                completed = await self._wait_for_rescan(require_started=True)

                if completed:
                    _, post_tip = await self._get_rescan_coverage()
                    self._last_rescan_height = max(post_tip, current_height)
                    self._rescan_in_progress = False
                    self._address_usage_cache = None

                    blocks_scanned = max(0, current_height - start_height)
                    if blocks_scanned > self._TRIVIAL_RESCAN_BLOCKS:
                        self._just_rescanned = True
                    logger.debug(
                        f"Incremental rescan completed from block "
                        f"{start_height} to {self._last_rescan_height}"
                    )
                else:
                    logger.warning(
                        "Incremental rescan completion could not be confirmed; "
                        "will retry from previous height"
                    )
                    self._rescan_in_progress = False
            except Exception as e:
                logger.warning(f"Incremental rescan failed: {e}")
                self._rescan_in_progress = False
        elif self._rescan_in_progress:
            # A rescan was just triggered by a previous get_utxos call in this batch.
            # Wait briefly for it to complete.
            logger.debug("Rescan in progress from previous query, waiting briefly...")
            await asyncio.sleep(1.0)

        try:
            # Request UTXO scan for addresses with retry logic
            # The neutrino API performs UTXO lookups asynchronously, so we may need
            # to retry if the initial query happens before async indexing completes.
            # We only retry if we just completed a rescan (indicated by _just_rescanned flag)
            # to avoid unnecessary delays when scanning addresses that have no UTXOs.
            max_retries = 5 if self._just_rescanned else 1
            result: dict[str, Any] = {"utxos": []}

            for retry in range(max_retries):
                request_body: dict[str, Any] = {"addresses": addresses}
                # Only attach include_mempool when the server advertises
                # the tracker; older servers reject unknown fields silently
                # but logging stays cleaner if we don't ask for what isn't
                # there.
                if self.has_mempool_access():
                    request_body["include_mempool"] = True
                result = await self._api_call(
                    "POST",
                    "v1/utxos",
                    data=request_body,
                )

                utxo_count = len(result.get("utxos", []))

                # If we found UTXOs or this is the last retry, proceed
                if utxo_count > 0 or retry == max_retries - 1:
                    if retry > 0 and self._just_rescanned:
                        logger.debug(f"Found {utxo_count} UTXOs after {retry + 1} attempts")
                    break

                # No UTXOs yet - wait with exponential backoff before retrying
                # This allows time for async UTXO indexing to complete
                wait_time = 1.5**retry  # 1.0s, 1.5s, 2.25s, 3.37s, 5.06s
                logger.debug(
                    f"No UTXOs found on attempt {retry + 1}/{max_retries}, "
                    f"waiting {wait_time:.2f}s for async indexing..."
                )
                await asyncio.sleep(wait_time)

            # Reset the flag after we've completed the UTXO query
            # (subsequent queries in this batch won't need full retry)
            if self._just_rescanned:
                self._just_rescanned = False

            tip_height = await self.get_block_height()

            for utxo_data in result.get("utxos", []):
                value = utxo_data.get("value")
                if not _is_valid_money(value):
                    logger.warning("Skipping UTXO with invalid value from neutrino response")
                    continue
                height = utxo_data.get("height", 0)
                if type(height) is not int or height < 0:
                    logger.warning("Skipping UTXO with invalid height from neutrino response")
                    continue
                confirmations = 0
                if height > 0:
                    confirmations = max(0, tip_height - height + 1)

                utxo = UTXO(
                    txid=utxo_data["txid"],
                    vout=utxo_data["vout"],
                    value=value,
                    address=utxo_data.get("address", ""),
                    confirmations=confirmations,
                    scriptpubkey=utxo_data.get("scriptpubkey", ""),
                    height=height if height > 0 else None,
                )
                utxos.append(utxo)

            logger.bind(sensitive=True).debug(
                f"Found {len(utxos)} UTXOs for {len(addresses)} addresses"
            )

        except Exception as e:
            logger.error("Failed to fetch UTXOs")
            logger.bind(sensitive=True).error(f"Failed to fetch UTXOs: {e}")
            raise

        return utxos

    async def get_address_balance(self, address: str) -> int:
        """Get balance for an address in satoshis."""
        utxos = await self.get_utxos([address])
        balance = sum(utxo.value for utxo in utxos)
        logger.bind(sensitive=True).debug(f"Balance for {address}: {balance} sats")
        return balance

    async def broadcast_transaction(self, tx_hex: str) -> str:
        """
        Broadcast transaction via neutrino to the P2P network.

        Neutrino maintains P2P connections and can broadcast transactions
        directly to connected peers.
        """
        try:
            result = await self._api_call(
                "POST",
                "v1/tx/broadcast",
                data={"tx_hex": tx_hex},
            )
            txid = result.get("txid", "")
            logger.bind(sensitive=True).info(f"Broadcast transaction: {txid}")
            return txid

        except Exception as e:
            logger.error("Failed to broadcast transaction")
            logger.bind(sensitive=True).error(f"Failed to broadcast transaction: {e}")
            raise ValueError(f"Broadcast failed: {e}") from e

    async def get_transaction(self, txid: str) -> Transaction | None:
        """
        Get transaction by txid.

        Neutrino uses BIP157/158 compact block filters and cannot fetch
        arbitrary historical transactions by txid alone. The neutrino-api
        watched-only mempool tracker (v1.3.0+) does, however, expose any
        transaction it has observed touching a watched script via
        ``GET /v1/tx/{txid}``. We try that endpoint when the operator has
        not disabled mempool overlay; on a miss (404 / 501) we fall back
        to ``None`` to preserve the legacy behaviour.

        Returned transactions are always unconfirmed
        (``confirmations=0``, ``block_height=None``).
        """
        if not self.include_mempool:
            return None

        try:
            # 501 is the documented response for any txid that is not a
            # currently watched mempool tx (e.g. one that already confirmed, or
            # when the server has no mempool tracker); declare it expected so it
            # is not logged as an error.
            result = await self._api_call(
                "GET", f"v1/tx/{txid}", expected_status_codes=frozenset({501})
            )
        except httpx.HTTPStatusError as e:
            # 404 (unknown txid) and 501 (txid not a watched mempool tx)
            # both indicate "we don't have this tx"; treat as miss.
            if e.response.status_code in (404, 501):
                logger.bind(sensitive=True).debug(
                    f"Mempool tx {txid} not found: HTTP {e.response.status_code}"
                )
                return None
            logger.warning("Failed to fetch mempool transaction")
            logger.bind(sensitive=True).warning(f"Failed to fetch mempool tx {txid}: {e}")
            return None
        except Exception as e:
            logger.warning("Failed to fetch mempool transaction")
            logger.bind(sensitive=True).warning(f"Failed to fetch mempool tx {txid}: {e}")
            return None

        if not isinstance(result, dict):
            return None

        raw_hex = result.get("hex", "")
        if not raw_hex:
            return None

        return Transaction(
            txid=result.get("txid", txid),
            raw=raw_hex,
            confirmations=0,
            block_height=None,
            block_time=None,
        )

    async def verify_tx_output(
        self,
        txid: str,
        vout: int,
        address: str,
        start_height: int | None = None,
        include_mempool: bool = True,
    ) -> bool:
        """
        Verify that a specific transaction output exists using neutrino's UTXO endpoint.

        Uses GET /v1/utxo/{txid}/{vout}?address=...&start_height=... to check if
        the output exists. This works because neutrino uses compact block filters
        that can match on addresses.

        Args:
            txid: Transaction ID to verify
            vout: Output index to check
            address: The address that should own this output
            start_height: Block height hint for efficient scanning (recommended)
            include_mempool: Whether an unconfirmed output counts as verified

        Returns:
            True if the output exists, False otherwise
        """
        try:
            params: dict[str, str | int] = {"address": address}
            if start_height is not None:
                params["start_height"] = start_height
            # The server defaults to include_mempool=true. Disable it when the
            # caller needs proof of block inclusion or the operator opted out.
            if not include_mempool or not self.include_mempool:
                params["include_mempool"] = "false"

            result = await self._api_call(
                "GET",
                f"v1/utxo/{txid}/{vout}",
                params=params,
            )

            # If we got a response with unspent status, the output exists
            # Note: Even spent outputs confirm the transaction was broadcast
            if result is not None:
                logger.debug(
                    f"Verified tx output {txid}:{vout} exists "
                    f"(unspent={result.get('unspent', 'unknown')})"
                )
                return True

            return False

        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                # Output not found
                logger.bind(sensitive=True).debug(f"Tx output {txid}:{vout} not found")
                return False
            logger.warning("Error verifying transaction output")
            logger.bind(sensitive=True).warning(f"Error verifying tx output {txid}:{vout}: {e}")
            return False
        except Exception as e:
            logger.warning("Error verifying transaction output")
            logger.bind(sensitive=True).warning(f"Error verifying tx output {txid}:{vout}: {e}")
            return False

    def _resolve_fee_estimate_urls(self, fee_estimate_url: str | None) -> list[str]:
        """Resolve the effective external fee source URLs (empty = disabled).

        An explicit value is always honored and may contain several URLs
        separated by commas (tried in order). ``None`` selects the network's
        default fallback chain (provider onion services, then clearnet over Tor),
        but only when a SOCKS proxy is available so that no clearnet request
        to a third party happens by default. Explicit disable sentinels
        ("off", "none", "") turn it off.
        """
        from jmcore.fee_source import default_fee_source_urls, is_fee_source_disabled

        if is_fee_source_disabled(fee_estimate_url):
            return []
        if fee_estimate_url is not None:
            return [u.strip() for u in fee_estimate_url.split(",") if u.strip()]
        if self._fee_estimate_proxy:
            return default_fee_source_urls(self.network)
        return []

    async def estimate_fee(self, target_blocks: int) -> float:
        """
        Estimate fee in sat/vbyte for target confirmation blocks.

        Neutrino itself cannot estimate fees (no mempool, no full node).
        When an external fee source is configured (``fee_estimate_url``),
        estimates are fetched from it (over Tor when a proxy is set) and
        cached briefly. Without a fee source, conservative static defaults
        are returned; use can_estimate_fee() to check whether reliable
        estimation is available.

        Note: callers (taker, direct send) additionally enforce the wallet's
        ``max_fee_rate_sat_vb`` cap on the returned rate, so a compromised
        fee source cannot push spending beyond the configured maximum.
        """
        if self._fee_estimate_urls:
            estimates = await self._get_fee_estimates()
            from jmcore.fee_source import pick_fee_rate

            rate = pick_fee_rate(estimates, target_blocks)
            logger.debug(f"External fee estimate for {target_blocks} blocks: {rate:.2f} sat/vB")
            return rate

        # No fee source configured - return conservative defaults
        if target_blocks <= 1:
            return 5.0
        elif target_blocks <= 3:
            return 2.0
        elif target_blocks <= 6:
            return 1.0
        else:
            return 1.0

    async def _get_fee_estimates(self) -> dict[int, float]:
        """Return cached external fee estimates, refreshing when stale."""
        import time as _time

        from jmcore.fee_source import fetch_fee_estimates_with_fallback

        now = _time.monotonic()
        if (
            self._fee_estimates_cache is not None
            and now - self._fee_estimates_fetched_at < self._fee_estimates_ttl_seconds
        ):
            return self._fee_estimates_cache

        result = await fetch_fee_estimates_with_fallback(
            self._fee_estimate_urls,
            socks_proxy=self._fee_estimate_proxy,
        )
        self._fee_estimates_cache = result.estimates
        self._fee_estimates_fetched_at = now
        return result.estimates

    def can_estimate_fee(self) -> bool:
        """Whether reliable fee estimation is available.

        True only when an external fee source is configured; neutrino itself
        cannot estimate fees (requires a full node).
        """
        return bool(self._fee_estimate_urls)

    def can_lookup_arbitrary_utxos(self) -> bool:
        """Neutrino cannot query a foreign prevout without its address."""
        return False

    def has_mempool_access(self) -> bool:
        """Whether this backend can observe unconfirmed transactions.

        Returns true only when (1) the operator has not disabled mempool
        overlay client-side via ``include_mempool=False``, and (2) the
        connected neutrino-api server reports the watched-only mempool
        tracker is enabled (``mempool_enabled: true`` on ``/v1/status``).

        Older neutrino-api builds (pre-1.3.0) lack the tracker and report
        false here; callers must use chain-only verification (e.g., wait
        for confirmation, trust maker ACKs, multi-maker broadcast).
        """
        return self.include_mempool and self._server_capabilities.has_mempool_tracker

    def can_get_confirmations_by_txid(self) -> bool:
        """Neutrino's ``get_transaction()`` is mempool-only and never reports
        confirmation depth.

        Even with the watched mempool tracker enabled, ``GET /v1/tx/{txid}``
        returns a transaction only while it is an unconfirmed watched entry
        (``confirmations=0``) and ``501`` once it confirms. Pending-transaction
        confirmation is therefore detected via :meth:`verify_tx_output`
        (compact block filter match on the output address), regardless of
        whether the mempool tracker is available.
        """
        return False

    async def get_block_height(self) -> int:
        """Get current blockchain height from neutrino."""
        try:
            result = await self._api_call("GET", "v1/status")
            height = result.get("block_height")
            if type(height) is not int or height < 0:
                raise ValueError(f"Invalid neutrino status 'block_height' value: {height!r}")
            logger.debug(f"Current block height: {height}")
            return height

        except Exception as e:
            logger.error(f"Failed to fetch block height: {e}")
            raise

    async def get_block_time(self, block_height: int) -> int:
        """Get block time (unix timestamp) for given height."""
        try:
            result = await self._api_call(
                "GET",
                f"v1/block/{block_height}/header",
            )
            timestamp = result.get("timestamp", 0)
            logger.debug(f"Block {block_height} timestamp: {timestamp}")
            return timestamp

        except Exception as e:
            logger.error(f"Failed to fetch block time for height {block_height}: {e}")
            raise

    async def get_block_hash(self, block_height: int) -> str:
        """Get block hash for given height."""
        try:
            result = await self._api_call(
                "GET",
                f"v1/block/{block_height}/header",
            )
            block_hash = result.get("hash", "")
            logger.debug(f"Block hash for height {block_height}: {block_hash}")
            return block_hash

        except Exception as e:
            logger.error(f"Failed to fetch block hash for height {block_height}: {e}")
            raise

    async def get_utxo(self, txid: str, vout: int) -> UTXO | None:
        """Get a specific UTXO from the blockchain.
        Returns None if the UTXO does not exist or has been spent."""
        # Neutrino uses compact block filters and cannot perform arbitrary
        # UTXO lookups without the address. The API endpoint v1/utxo/{txid}/{vout}
        # requires the 'address' parameter to scan filter matches.
        #
        # If we don't have the address, we can't look it up.
        # Callers should use verify_utxo_with_metadata() or verify_bonds() instead.
        return None

    async def verify_bonds(
        self,
        bonds: list[BondVerificationRequest],
    ) -> list[BondVerificationResult]:
        """Verify fidelity bond UTXOs using compact block filter address scanning.

        Since the neutrino backend cannot do arbitrary UTXO lookups (get_utxo returns
        None), this method uses the pre-computed bond address from each request to scan
        the UTXO set via the neutrino-api's address-based endpoint.

        For each bond:
        1. Use the pre-computed P2WSH address (derived from utxo_pub + locktime)
        2. Query ``v1/utxo/{txid}/{vout}?address={addr}&start_height={start}``
        3. Parse the response to determine value, confirmations, and block time

        neutrino-api scans forward from ``start``, so a bond confirmed before it
        is not found. ``start`` comes from :meth:`_peer_bond_scan_start`, never
        from this wallet's creation height. A miss is conclusive only when the
        scan covered every height where a bond can exist.
        """
        if not bonds:
            return []

        current_height = await self.get_block_height()
        scan_start = self._peer_bond_scan_start(current_height)
        batch_results = await self._verify_bonds_batch(bonds, current_height, scan_start)
        if batch_results is not None:
            return batch_results

        not_found_conclusive = scan_start <= self._bond_epoch_height
        not_found_error = (
            "UTXO not found"
            if not_found_conclusive
            else f"UTXO not found at or after height {scan_start}"
        )

        # Releases before the peer bond window looked up from the wallet's own
        # scan start. When that is later (a shorter, cheaper scan) and the wide
        # lookup times out, retry from it so no bond visible before is lost.
        previous_start = await self._resolve_scan_start_height(current_height)
        fallback_start = previous_start if previous_start > scan_start else None

        semaphore = asyncio.Semaphore(10)

        async def _lookup(bond: BondVerificationRequest) -> Any:
            endpoint = f"v1/utxo/{bond.txid}/{bond.vout}"
            try:
                return await self._api_call(
                    "GET", endpoint, params={"address": bond.address, "start_height": scan_start}
                )
            except (httpx.HTTPStatusError, httpx.TimeoutException) as exc:
                timed_out = isinstance(exc, httpx.TimeoutException) or (
                    exc.response.status_code in (503, 504)
                )
                if fallback_start is None or not timed_out:
                    raise
                try:
                    response = await self._api_call(
                        "GET",
                        endpoint,
                        params={"address": bond.address, "start_height": fallback_start},
                    )
                except httpx.HTTPStatusError as retry_exc:
                    if retry_exc.response.status_code == 404:
                        raise exc from retry_exc
                    raise
                if response is None:
                    raise exc
                return response

        async def _verify_one(bond: BondVerificationRequest) -> BondVerificationResult:
            async with semaphore:
                try:
                    response = await _lookup(bond)

                    return await self._evaluate_bond_response(
                        bond,
                        response,
                        not_found_error=not_found_error,
                        not_found_conclusive=not_found_conclusive,
                    )
                except httpx.HTTPStatusError as e:
                    if e.response.status_code == 404:
                        return BondVerificationResult(
                            txid=bond.txid,
                            vout=bond.vout,
                            value=0,
                            confirmations=0,
                            block_time=0,
                            valid=False,
                            error=not_found_error,
                            conclusive=not_found_conclusive,
                        )
                    logger.bind(sensitive=True).debug(
                        "Bond verification failed for {}:{}: {}", bond.txid, bond.vout, e
                    )
                    return BondVerificationResult(
                        txid=bond.txid,
                        vout=bond.vout,
                        value=0,
                        confirmations=0,
                        block_time=0,
                        valid=False,
                        error=f"HTTP {e.response.status_code}",
                        conclusive=False,
                    )
                except Exception as e:
                    logger.bind(sensitive=True).debug(
                        "Bond verification failed for {}:{}: {}", bond.txid, bond.vout, e
                    )
                    return BondVerificationResult(
                        txid=bond.txid,
                        vout=bond.vout,
                        value=0,
                        confirmations=0,
                        block_time=0,
                        valid=False,
                        error=str(e) or type(e).__name__,
                        conclusive=False,
                    )

        results = await asyncio.gather(*[_verify_one(b) for b in bonds])
        self._log_bond_summary(list(results), scan_start, "per-bond lookups")
        return list(results)

    @staticmethod
    def _log_bond_summary(
        results: list[BondVerificationResult], scan_start: int, method: str
    ) -> None:
        logger.info(
            "Verified {} bonds via neutrino {} from height {}: {} valid, {} invalid, "
            "{} without a conclusion",
            len(results),
            method,
            scan_start,
            sum(1 for r in results if r.valid),
            sum(1 for r in results if not r.valid and r.conclusive),
            sum(1 for r in results if not r.conclusive),
        )

    async def _evaluate_bond_response(
        self,
        bond: BondVerificationRequest,
        response: Any,
        *,
        not_found_error: str,
        not_found_conclusive: bool,
    ) -> BondVerificationResult:
        """Turn a single-outpoint lookup response (``None`` when not found) into a result."""
        if response is None:
            return BondVerificationResult(
                txid=bond.txid,
                vout=bond.vout,
                value=0,
                confirmations=0,
                block_time=0,
                valid=False,
                error=not_found_error,
                conclusive=not_found_conclusive,
            )

        if not response.get("unspent", False):
            return BondVerificationResult(
                txid=bond.txid,
                vout=bond.vout,
                value=0,
                confirmations=0,
                block_time=0,
                valid=False,
                error="UTXO spent",
            )

        value = response.get("value")
        if not _is_valid_money(value, positive=True):
            return BondVerificationResult(
                txid=bond.txid,
                vout=bond.vout,
                value=0,
                confirmations=0,
                block_time=0,
                valid=False,
                error="UTXO response has an invalid value",
            )

        block_height = response.get("block_height")
        if type(block_height) is not int or block_height <= 0:
            return BondVerificationResult(
                txid=bond.txid,
                vout=bond.vout,
                value=value,
                confirmations=0,
                block_time=0,
                valid=False,
                error="UTXO response has an invalid block height",
            )

        actual_spk = response.get("scriptpubkey", "")
        if not actual_spk or actual_spk.lower() != bond.scriptpubkey.lower():
            return BondVerificationResult(
                txid=bond.txid,
                vout=bond.vout,
                value=value,
                confirmations=0,
                block_time=0,
                valid=False,
                error="ScriptPubKey mismatch",
            )

        tip_height = await self.get_block_height()
        if block_height > tip_height:
            return BondVerificationResult(
                txid=bond.txid,
                vout=bond.vout,
                value=value,
                confirmations=0,
                block_time=0,
                valid=False,
                error=(f"UTXO block height {block_height} is above chain tip {tip_height}"),
            )

        confirmations = max(0, tip_height - block_height + 1)

        if confirmations <= 0:
            return BondVerificationResult(
                txid=bond.txid,
                vout=bond.vout,
                value=value,
                confirmations=0,
                block_time=0,
                valid=False,
                error="UTXO unconfirmed",
            )

        # Get block time for confirmation timestamp
        block_time = await self.get_block_time(block_height)

        return BondVerificationResult(
            txid=bond.txid,
            vout=bond.vout,
            value=value,
            confirmations=confirmations,
            block_time=block_time,
            valid=True,
        )

    async def _verify_bonds_batch(
        self,
        bonds: list[BondVerificationRequest],
        tip_height: int,
        scan_start: int,
    ) -> list[BondVerificationResult] | None:
        """Verify all bonds with ``POST /v1/utxos/lookup`` (one filter pass).

        Returns ``None`` when the server does not advertise the endpoint or any
        request fails, so the caller falls back to per-bond lookups. The scan
        starts at ``scan_start`` or lower, down to the bond epoch, when the
        server reports that its filter prefetch covers that range.
        """
        try:
            status = await self._api_call("GET", "v1/status")
        except Exception as exc:
            logger.debug(f"Batch bond lookup unavailable, cannot read status: {exc}")
            return None
        if not isinstance(status, dict) or status.get("utxo_batch_lookup") is not True:
            return None

        start = scan_start
        prefetch_start = status.get("filter_prefetch_start")
        prefetch_height = status.get("filter_prefetch_height")
        if (
            type(prefetch_start) is int
            and type(prefetch_height) is int
            and prefetch_height >= tip_height - _BOND_BATCH_PREFETCH_TIP_SLACK
        ):
            start = min(scan_start, max(prefetch_start, self._bond_epoch_height, 0))

        reports: list[dict[str, Any]] = []
        for offset in range(0, len(bonds), _BOND_BATCH_MAX_OUTPOINTS):
            chunk = bonds[offset : offset + _BOND_BATCH_MAX_OUTPOINTS]
            report = await self._post_bond_batch(chunk, start)
            if report is None:
                return None
            reports.extend(report)

        not_found_conclusive = start <= self._bond_epoch_height
        not_found_error = (
            "UTXO not found"
            if not_found_conclusive
            else f"UTXO not found at or after height {start}"
        )
        results: list[BondVerificationResult] = []
        for bond, item in zip(bonds, reports, strict=True):
            item_status = item.get("status")
            if item_status == "script_mismatch":
                results.append(
                    BondVerificationResult(
                        txid=bond.txid,
                        vout=bond.vout,
                        value=0,
                        confirmations=0,
                        block_time=0,
                        valid=False,
                        error="ScriptPubKey mismatch",
                    )
                )
                continue
            if item_status not in ("unspent", "spent", "not_found"):
                results.append(
                    BondVerificationResult(
                        txid=bond.txid,
                        vout=bond.vout,
                        value=0,
                        confirmations=0,
                        block_time=0,
                        valid=False,
                        error=f"Unknown batch lookup status: {item_status!r}",
                        conclusive=False,
                    )
                )
                continue
            response = (
                None
                if item_status == "not_found"
                else {**item, "unspent": item_status == "unspent"}
            )
            try:
                result = await self._evaluate_bond_response(
                    bond,
                    response,
                    not_found_error=not_found_error,
                    not_found_conclusive=not_found_conclusive,
                )
            except Exception as exc:
                result = BondVerificationResult(
                    txid=bond.txid,
                    vout=bond.vout,
                    value=0,
                    confirmations=0,
                    block_time=0,
                    valid=False,
                    error=str(exc) or type(exc).__name__,
                    conclusive=False,
                )
            results.append(result)

        self._log_bond_summary(results, start, "batch lookup")
        return results

    async def _post_bond_batch(
        self, bonds: list[BondVerificationRequest], start: int
    ) -> list[dict[str, Any]] | None:
        """POST one batch and return its per-outpoint results in request order.

        A busy server (429) is retried once after its ``Retry-After`` (capped)
        instead of immediately falling back to many single lookups.
        """
        payload = {
            "start_height": start,
            "outpoints": [{"txid": b.txid, "vout": b.vout, "address": b.address} for b in bonds],
            "include_mempool": False,
        }
        report: Any = None
        for attempt in range(2):
            try:
                report = await self._api_call(
                    "POST",
                    "v1/utxos/lookup",
                    data=payload,
                    expected_status_codes=frozenset({422, 429, 503, 504}),
                )
                break
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 429 and attempt == 0:
                    try:
                        delay = float(exc.response.headers.get("Retry-After", "5"))
                    except ValueError:
                        delay = 5.0
                    await asyncio.sleep(min(max(delay, 0.0), _BOND_BATCH_MAX_RETRY_AFTER_SECONDS))
                    continue
                logger.warning(
                    f"Batch bond lookup failed (HTTP {exc.response.status_code}), "
                    "falling back to per-bond lookups"
                )
                return None
            except Exception as exc:
                logger.warning(
                    f"Batch bond lookup failed ({type(exc).__name__}), "
                    "falling back to per-bond lookups"
                )
                return None

        items = report.get("results") if isinstance(report, dict) else None
        if (
            not isinstance(report, dict)
            or report.get("start_height") != start
            or not isinstance(items, list)
            or len(items) != len(bonds)
            or not all(
                isinstance(item, dict)
                and str(item.get("txid", "")).lower() == bond.txid.lower()
                and item.get("vout") == bond.vout
                for bond, item in zip(bonds, items, strict=True)
            )
        ):
            logger.warning(
                "Batch bond lookup returned a malformed report, falling back to per-bond lookups"
            )
            return None
        return items

    def requires_neutrino_metadata(self) -> bool:
        """
        Neutrino backend requires metadata for arbitrary UTXO verification.

        Without scriptPubKey and blockheight hints, Neutrino cannot verify
        UTXOs that it hasn't been watching from the start.

        Returns:
            True - Neutrino always requires metadata for counterparty UTXOs
        """
        return True

    def can_provide_neutrino_metadata(self) -> bool:
        """
        Neutrino backend CAN provide metadata for its own wallet UTXOs.

        A neutrino maker knows its own scriptpubkeys (derived from the wallet)
        and block heights (from its own transaction history). This metadata is
        included in !ioauth responses so that neutrino takers can verify the
        maker's UTXOs via compact block filters.

        Note: This is distinct from requires_neutrino_metadata(), which asks
        whether this backend needs metadata FROM counterparties to verify THEIR
        UTXOs. A neutrino backend both requires metadata from others AND can
        provide metadata about its own UTXOs.

        Returns:
            True - Neutrino can provide scriptpubkey + blockheight for own UTXOs
        """
        return True

    async def verify_utxo_with_metadata(
        self,
        txid: str,
        vout: int,
        scriptpubkey: str,
        blockheight: int,
    ) -> UTXOVerificationResult:
        """
        Verify a UTXO using provided metadata (neutrino_compat feature).

        This is the key method that enables Neutrino light clients to verify
        counterparty UTXOs in CoinJoin without arbitrary blockchain queries.

        Uses the neutrino-api v0.4 UTXO check endpoint which requires:
        - address: The Bitcoin address that owns the UTXO (derived from scriptPubKey)
        - start_height: Block height to start scanning from (for efficiency)

        The API scans from start_height to chain tip using compact block filters
        to determine if the UTXO exists and whether it has been spent.

        Security: Validates blockheight to prevent rescan abuse attacks where
        malicious peers provide very low blockheights to trigger expensive rescans.

        Args:
            txid: Transaction ID
            vout: Output index
            scriptpubkey: Expected scriptPubKey (hex) - used to derive address
            blockheight: Block height where UTXO was confirmed - scan start hint

        Returns:
            UTXOVerificationResult with verification status and UTXO data
        """
        return await self._verify_utxo_with_metadata(
            txid=txid,
            vout=vout,
            scriptpubkey=scriptpubkey,
            blockheight=blockheight,
            enforce_rescan_depth=True,
        )

    async def verify_wallet_utxo_with_metadata(
        self,
        txid: str,
        vout: int,
        scriptpubkey: str,
        blockheight: int,
    ) -> UTXOVerificationResult:
        """Verify a wallet-owned UTXO at its locally known confirmation height."""
        return await self._verify_utxo_with_metadata(
            txid=txid,
            vout=vout,
            scriptpubkey=scriptpubkey,
            blockheight=blockheight,
            enforce_rescan_depth=False,
        )

    async def _verify_utxo_with_metadata(
        self,
        txid: str,
        vout: int,
        scriptpubkey: str,
        blockheight: int,
        *,
        enforce_rescan_depth: bool,
    ) -> UTXOVerificationResult:
        # Security: Validate blockheight to prevent rescan abuse
        try:
            tip_height = await self.get_block_height()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            return UTXOVerificationResult(
                valid=False,
                error=f"Could not get chain tip while verifying UTXO: {exc}",
                conclusive=False,
            )

        if blockheight < self._min_valid_blockheight:
            return UTXOVerificationResult(
                valid=False,
                error=f"Blockheight {blockheight} is below minimum valid height "
                f"{self._min_valid_blockheight} for {self.network}",
            )

        if blockheight > tip_height:
            return UTXOVerificationResult(
                valid=False,
                error=f"Blockheight {blockheight} is in the future (tip: {tip_height})",
                conclusive=enforce_rescan_depth,
            )

        # Limit rescan depth to prevent DoS
        rescan_depth = tip_height - blockheight
        if enforce_rescan_depth and rescan_depth > self._max_rescan_depth:
            return UTXOVerificationResult(
                valid=False,
                error=f"Rescan depth {rescan_depth} exceeds max {self._max_rescan_depth}. "
                f"UTXO too old for efficient verification.",
            )

        logger.debug(
            f"Verifying UTXO {txid}:{vout} with metadata "
            f"(scriptpubkey={scriptpubkey[:20]}..., blockheight={blockheight})"
        )

        # Step 1: Derive address from scriptPubKey
        # The neutrino-api v0.4 requires the address for UTXO lookup
        address = self._scriptpubkey_to_address(scriptpubkey)
        if not address:
            return UTXOVerificationResult(
                valid=False,
                error=f"Could not derive address from scriptPubKey: {scriptpubkey[:40]}...",
            )

        logger.bind(sensitive=True).debug(f"Derived address {address} from scriptPubKey")

        try:
            # Step 2: Query the specific UTXO using the v0.4 API
            # GET /v1/utxo/{txid}/{vout}?address=...&start_height=...
            #
            # The start_height parameter is critical for performance:
            # - Scanning 1 block takes ~0.01s
            # - Scanning 100 blocks takes ~0.5s
            # - Scanning 10,000+ blocks can take minutes
            #
            # We use blockheight - 1 as a safety margin in case of reorgs
            start_height = max(0, blockheight - 1)

            result = await self._get_utxo_verification_response(
                txid=txid,
                vout=vout,
                address=address,
                start_height=start_height,
            )

            if not isinstance(result.get("unspent"), bool):
                return UTXOVerificationResult(
                    valid=False,
                    error="UTXO response is missing a valid unspent status",
                    conclusive=False,
                )

            # Check if UTXO is unspent
            if not result["unspent"]:
                spending_txid = result.get("spending_txid", "unknown")
                spending_height = result.get("spending_height", "unknown")
                return UTXOVerificationResult(
                    valid=False,
                    error=f"UTXO has been spent in tx {spending_txid} at height {spending_height}",
                )

            value = result.get("value")
            if not _is_valid_money(value):
                return UTXOVerificationResult(
                    valid=False,
                    error="UTXO response has an invalid value",
                    conclusive=False,
                )

            # When the watched-mempool tracker reports a pending spend on a
            # confirmed UTXO, treat verification as failed: the UTXO will
            # almost certainly be unavailable by the time we'd act on it.
            mempool_spending_txid = result.get("mempool_spending_txid")
            if mempool_spending_txid:
                return UTXOVerificationResult(
                    valid=False,
                    value=value,
                    error=(f"UTXO has a pending mempool spend in tx {mempool_spending_txid}"),
                )

            # Step 3: Verify scriptPubKey matches
            actual_scriptpubkey = result.get("scriptpubkey", "")
            scriptpubkey_matches = actual_scriptpubkey.lower() == scriptpubkey.lower()

            if not scriptpubkey_matches:
                return UTXOVerificationResult(
                    valid=False,
                    value=value,
                    error=f"ScriptPubKey mismatch: expected {scriptpubkey[:20]}..., "
                    f"got {actual_scriptpubkey[:20]}...",
                    scriptpubkey_matches=False,
                )

            # Step 4: Calculate confirmations from the API-verified creation
            # height, never from peer-supplied metadata. The peer height is only
            # a bounded scan-start hint and may be stale or malicious.
            actual_blockheight = result.get("block_height")
            if type(actual_blockheight) is not int or actual_blockheight <= 0:
                return UTXOVerificationResult(
                    valid=False,
                    value=value,
                    error="UTXO response is missing a confirmed block height",
                    conclusive=False,
                )
            tip_height = await self.get_block_height()
            if actual_blockheight > tip_height:
                return UTXOVerificationResult(
                    valid=False,
                    value=value,
                    error=(
                        f"UTXO block height {actual_blockheight} is above chain tip {tip_height}"
                    ),
                    conclusive=False,
                )
            confirmations = tip_height - actual_blockheight + 1

            logger.debug(
                f"UTXO {txid}:{vout} verified: value={value}, confirmations={confirmations}"
            )

            return UTXOVerificationResult(
                valid=True,
                value=value,
                confirmations=confirmations,
                scriptpubkey_matches=True,
                block_height=actual_blockheight,
            )

        except _UTXOVerificationUnavailableError as exc:
            return UTXOVerificationResult(valid=False, error=str(exc), conclusive=False)
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return UTXOVerificationResult(
                    valid=False,
                    error="UTXO not found - may not exist or address derivation failed",
                )
            return UTXOVerificationResult(
                valid=False,
                error=f"UTXO query failed: {e}",
                conclusive=False,
            )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            return UTXOVerificationResult(
                valid=False,
                error=f"Verification failed: {e}",
                conclusive=False,
            )

    async def _get_utxo_verification_response(
        self,
        *,
        txid: str,
        vout: int,
        address: str,
        start_height: int,
    ) -> dict[str, Any]:
        """Fetch one UTXO with bounded retries for transient backend failures."""
        endpoint = f"v1/utxo/{txid}/{vout}"
        params = {
            "address": address,
            "start_height": start_height,
            # Mempool overlay matters here: a confirmed UTXO with a pending spend
            # is not safe to treat as available, even though the chain reports it unspent.
            **({"include_mempool": "false"} if not self.include_mempool else {}),
        }
        last_error: BaseException | None = None
        gateway_timeout_seen = False

        for attempt in range(1, self._UTXO_VERIFICATION_ATTEMPTS + 1):
            try:
                response = await asyncio.wait_for(
                    self._api_call("GET", endpoint, params=params),
                    timeout=self._UTXO_VERIFICATION_ATTEMPT_TIMEOUT_SECONDS,
                )
                if not isinstance(response, dict):
                    raise _UTXOVerificationUnavailableError(
                        "UTXO query returned an invalid response"
                    )
                return response
            except asyncio.CancelledError:
                raise
            except httpx.HTTPStatusError as exc:
                status_code = exc.response.status_code
                if (
                    status_code not in self._UTXO_VERIFICATION_RETRYABLE_STATUS_CODES
                    and not 500 <= status_code < 600
                ):
                    raise
                last_error = exc
                gateway_timeout_seen = gateway_timeout_seen or status_code == 504
            except (TimeoutError, httpx.TransportError) as exc:
                last_error = exc

            attempt_limit = (
                self._UTXO_VERIFICATION_ATTEMPTS_AFTER_GATEWAY_TIMEOUT
                if gateway_timeout_seen
                else self._UTXO_VERIFICATION_ATTEMPTS
            )
            if attempt < attempt_limit:
                logger.warning(
                    "UTXO query {}/{} failed transiently on attempt {}/{}: {}: {}",
                    txid,
                    vout,
                    attempt,
                    attempt_limit,
                    type(last_error).__name__,
                    last_error,
                )
                await asyncio.sleep(float(attempt))
            else:
                break

        prefetch_hint = (
            "; neutrino-api exhausted its historical lookup deadline. "
            "Enable PREFETCH_FILTERS and wait for compact-filter prefetch to finish"
            if gateway_timeout_seen
            else ""
        )
        raise _UTXOVerificationUnavailableError(
            f"UTXO verification backend unavailable after "
            f"{attempt} attempts: {type(last_error).__name__}: {last_error}{prefetch_hint}"
        )

    def _scriptpubkey_to_address(self, scriptpubkey: str) -> str | None:
        """Convert a scriptPubKey hex string to a Bitcoin address."""
        from bitcointx import ChainParams
        from bitcointx.core.script import CScript
        from bitcointx.wallet import CCoinAddress as _CCoinAddress
        from bitcointx.wallet import CCoinAddressError

        network_to_chain = {
            "mainnet": "bitcoin",
            "testnet": "bitcoin/testnet",
            "signet": "bitcoin/signet",
            "regtest": "bitcoin/regtest",
        }
        chain = network_to_chain.get(self.network, "bitcoin")
        try:
            with ChainParams(chain):
                return str(_CCoinAddress.from_scriptPubKey(CScript(bytes.fromhex(scriptpubkey))))
        except (CCoinAddressError, ValueError) as e:
            logger.warning("Failed to convert scriptPubKey to address")
            logger.bind(sensitive=True).warning("scriptPubKey conversion failure detail: {}", e)
            return None

    async def get_filter_header(self, block_height: int) -> str:
        """
        Get compact block filter header for given height.

        BIP157 filter headers form a chain for validation.
        """
        try:
            result = await self._api_call(
                "GET",
                f"v1/block/{block_height}/filter_header",
            )
            return result.get("filter_header", "")

        except Exception as e:
            logger.error(f"Failed to fetch filter header for height {block_height}: {e}")
            raise

    async def get_connected_peers(self) -> list[dict[str, Any]]:
        """Get list of connected P2P peers."""
        try:
            result = await self._api_call("GET", "v1/peers")
            return result.get("peers", [])

        except Exception as e:
            logger.warning(f"Failed to fetch peers: {e}")
            return []

    async def ensure_addresses_scanned(self, addresses: list[str], *, force: bool = False) -> bool:
        """Rescan *addresses* over the wallet's full history.

        Neutrino only rescans new blocks for already-watched addresses, so an
        address added after the initial sync (e.g. a freshly registered
        fidelity bond) would miss outputs funded in already-scanned blocks.
        This forces a rescan that re-covers the historical range for the given
        addresses, then arms the async-indexing retry so the next
        :meth:`get_utxos` waits for results.

        neutrino-api skips a requested range when ``start_height`` is within the
        already-scanned span (``start_height >= last_start_height``), keying off
        a *global* scanned-tip rather than per-address coverage. To genuinely
        backfill a newly watched address we must request a start height strictly
        below the persisted ``last_start_height`` so the skip is bypassed and the
        old blocks are re-evaluated against the new address' filter.
        """
        if not addresses:
            return False

        # Serialize backfills within this process: a second caller must not
        # observe the addresses as "watched" and query UTXOs while the first
        # caller's historical rescan is still pending or being rolled back.
        async with self._ensure_scan_lock:
            return await self._ensure_addresses_scanned_locked(addresses, force=force)

    async def ensure_bond_addresses_scanned(self, addresses: list[str]) -> bool:
        if not addresses:
            return False
        async with self._ensure_scan_lock:
            return await self._ensure_addresses_scanned_locked(
                addresses, force=True, bond_recovery=True
            )

    async def _ensure_addresses_scanned_locked(
        self, addresses: list[str], *, force: bool = False, bond_recovery: bool = False
    ) -> bool:
        # Only rescan addresses we are not already covering. ``add_watch_address``
        # is idempotent; we use the watched set to detect genuinely new ones.
        newly_registered = [a for a in addresses if a not in self._watched_addresses]
        addresses_to_scan = list(dict.fromkeys(addresses if force else newly_registered))
        for address in addresses:
            await self.add_watch_address(address)
        if not addresses_to_scan:
            return False

        # Capability detection normally runs during ``wait_for_sync``, but this
        # method can be the first backend call (e.g. direct bond discovery on a
        # fresh instance). Detect eagerly (idempotent, cached) so a new server
        # gets the force flag instead of the legacy coverage-floor fallback.
        await self._detect_server_capabilities()

        try:
            tip_height = await self.get_block_height()
            start_height = await self._resolve_scan_start_height(
                tip_height, bond_recovery=bond_recovery
            )

            # New servers support an explicit force flag. Older servers ignore
            # unknown request fields, so retain the one-block-below-floor
            # fallback when the capability was not advertised.
            persisted_start, persisted_tip = await self._get_rescan_coverage()
            force_rescan = self._server_capabilities.has_force_rescan
            if not force_rescan and persisted_tip > 0 and start_height >= persisted_start:
                # At genesis this is -1; neutrino-api ignores that nonexistent
                # block and continues scanning from height 0.
                start_height = persisted_start - 1

            logger.info(
                f"Rescanning {len(addresses_to_scan)} historically uncovered address(es) "
                f"(e.g. fidelity bonds) from height {start_height} to backfill history"
            )
            # Issue the rescan directly rather than via ``rescan_from_height`` so
            # this deliberate one-time backfill is not rejected by the interactive
            # depth guard (the already-scanned span can exceed it). neutrino-api
            # uses compact filters, so even a deep re-scan is bounded and fast.
            rescan_request: dict[str, Any] = {
                "start_height": start_height,
                "addresses": addresses_to_scan,
            }
            if force_rescan:
                rescan_request["force"] = True
            # Force-capable servers serialize scans and reject overlap with
            # 409 (typically the background auto-sync). Wait for the active
            # scan and retry instead of failing the whole backfill.
            max_busy_retries = 5
            for attempt in range(max_busy_retries + 1):
                try:
                    await self._api_call(
                        "POST",
                        "v1/rescan",
                        data=rescan_request,
                        expected_status_codes=frozenset({409}),
                    )
                    break
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code != 409 or attempt == max_busy_retries:
                        raise
                    logger.info(
                        "Neutrino rescan slot is busy (likely auto-sync); waiting "
                        "for the active scan before retrying the backfill"
                    )
                    await self._wait_for_rescan(
                        require_started=False,
                        timeout=self._INITIAL_RESCAN_TIMEOUT_SECONDS,
                    )
            if force_rescan:
                # Force-capable servers admit the scan synchronously: the
                # in-progress flag is already set when the POST returns and
                # overlapping scans are rejected with 409. Completion is
                # therefore ``in_progress == false`` with an empty
                # ``last_error``; forced subset scans deliberately do not
                # update the global coverage metadata, so coverage cannot be
                # used as a completion signal here.
                status = await self._wait_for_rescan_status(
                    require_started=False, timeout=self._INITIAL_RESCAN_TIMEOUT_SECONDS
                )
                if status is None:
                    raise RuntimeError("Neutrino historical address rescan was not confirmed")
                last_error = str(status.get("last_error") or "")
                if last_error:
                    raise RuntimeError(f"Neutrino historical address rescan failed: {last_error}")
                self._last_rescan_height = max(self._last_rescan_height, tip_height)
            else:
                completed = await self._wait_for_rescan(
                    require_started=True, timeout=self._INITIAL_RESCAN_TIMEOUT_SECONDS
                )
                post_start, post_tip = await self._get_rescan_coverage()
                coverage_confirms_completion = post_start <= start_height and post_tip >= tip_height
                status_unavailable = (
                    self._server_capabilities.detected
                    and not self._server_capabilities.has_rescan_status
                )
                if not completed and not coverage_confirms_completion and not status_unavailable:
                    raise RuntimeError("Neutrino historical address rescan was not confirmed")
                self._last_rescan_height = max(self._last_rescan_height, post_tip, tip_height)
            # Force the next get_utxos to retry while async indexing settles.
            self._just_rescanned = True
            self._address_usage_cache = None
            return True
        except Exception as e:
            # Let callers retry on the same backend instance. The server-side
            # watch operation is idempotent, so re-registering is harmless.
            self._watched_addresses.difference_update(newly_registered)
            logger.error("Failed to rescan newly watched addresses")
            logger.bind(sensitive=True).error("Address rescan failure detail: {}", e)
            raise

    async def _post_rescan_retrying_busy(self, request: dict[str, Any]) -> None:
        """POST ``v1/rescan``, waiting out 409 (rescan slot busy) up to 5 times."""
        max_busy_retries = 5
        for attempt in range(max_busy_retries + 1):
            try:
                await self._api_call(
                    "POST",
                    "v1/rescan",
                    data=request,
                    expected_status_codes=frozenset({409}),
                )
                return
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 409 or attempt == max_busy_retries:
                    raise
                logger.info("Neutrino rescan slot is busy; waiting for the active scan to retry")
                await self._wait_for_rescan(require_started=False, timeout=math.inf)

    async def _poll_rescan_until_idle(self) -> tuple[dict[str, Any], bool]:
        """Poll ``v1/rescan/status`` with no time cap until the server is idle.

        Returns the idle status and whether any poll failed on the way. A
        failed poll may hide a server restart, which drops the running scan.
        """
        had_error = False
        while True:
            try:
                status = await self._api_call("GET", "v1/rescan/status")
                if not bool(status.get("in_progress", False)):
                    return status, had_error
            except Exception as exc:
                had_error = True
                logger.warning(f"Rescan status poll failed ({exc}); still waiting")
            await asyncio.sleep(self._EXPLICIT_RESCAN_POLL_SECONDS)

    async def _confirm_rescan_by_coverage(self, request_start: int, tip_height: int) -> None:
        """Require persisted global coverage for a non-forced rescan.

        The server persists coverage only after a scan completes, so coverage
        reaching ``request_start`` and ``tip_height`` proves completion even if
        some status polls failed. Servers without a status endpoint cannot be
        confirmed and keep the existing best-effort behavior.
        """
        if self._server_capabilities.detected and not self._server_capabilities.has_rescan_status:
            await self._wait_for_rescan(require_started=True, timeout=math.inf)
            return
        await self._poll_rescan_until_idle()
        post_start, post_tip = await self._get_rescan_coverage()
        if post_start > request_start or post_tip < tip_height:
            raise RuntimeError(
                "Neutrino watched-history rescan was not confirmed (the server may have "
                "restarted). Retry the rescan."
            )

    async def _confirm_forced_rescan(self) -> None:
        """Fail closed until a forced rescan is provably finished without error.

        Forced scans do not update global coverage, so completion is proven by
        the server's ``last_finished`` reaching the ``last_started`` observed
        right after admission. Any status read failure leaves the run
        unconfirmed, even if a later poll looks idle.
        """
        status = await self._api_call("GET", "v1/rescan/status")
        started = int(status.get("last_started") or 0)
        if started <= 0:
            raise RuntimeError(
                "Neutrino did not report the start of the forced rescan; cannot confirm completion"
            )

        status, unconfirmed = await self._poll_rescan_until_idle()
        if unconfirmed:
            raise RuntimeError(
                "Neutrino rescan status became unreachable while rescanning, so completion "
                "could not be confirmed. Retry the rescan."
            )
        last_error = str(status.get("last_error") or "")
        if last_error:
            raise RuntimeError(f"Neutrino watched-history rescan failed: {last_error}")
        if int(status.get("last_finished") or 0) < started:
            raise RuntimeError("Neutrino watched-history rescan did not finish; retry the rescan")

    async def rescan_watched_history(self, start_height: int) -> tuple[int, bool]:
        """Rescan all watched addresses in one pass from ``start_height``.

        The start is clamped up to SegWit activation and to the wallet creation
        height when known. There is deliberately no depth guard and no time
        cap: the user asked for this range explicitly.

        Returns ``(effective_start, widened_default)``. ``widened_default`` is
        true when the pass starts below the default scan start (and no creation
        height bounds it), so the caller may persist it as a scan floor. The
        floor is applied in memory before the pass; persisting it is up to the
        caller once this method returns.
        """
        if not self._watched_addresses:
            raise RuntimeError("No watched addresses to rescan")
        await self._detect_server_capabilities()

        tip_height = await self.get_block_height()
        effective = max(start_height, self._min_valid_blockheight)
        creation = self._wallet_creation_height
        if creation is not None and effective < creation:
            logger.info(
                f"Rescan height {start_height} predates wallet creation; starting at {creation}"
            )
            effective = creation
        if effective > tip_height:
            raise ValueError(f"start_height {effective} is in the future (tip: {tip_height})")

        default_start = await self._resolve_scan_start_height(tip_height)
        widened = creation is None and effective < default_start
        if widened:
            self._wallet_scan_floor = effective

        addresses = list(self._watched_addresses)
        async with self._ensure_scan_lock:
            persisted_start, persisted_tip = await self._get_rescan_coverage()
            request: dict[str, Any] = {"start_height": effective, "addresses": addresses}
            covered = persisted_tip > 0 and effective >= persisted_start
            use_force = covered and self._server_capabilities.has_force_rescan
            if use_force:
                request["force"] = True
            elif covered:
                # No force flag: start one block below the persisted floor so the
                # server does not skip the span as already scanned.
                request["start_height"] = persisted_start - 1

            logger.info(
                f"Rescanning {len(addresses)} watched address(es) from height "
                f"{request['start_height']}"
            )
            await self._post_rescan_retrying_busy(request)
            if use_force:
                await self._confirm_forced_rescan()
            else:
                await self._confirm_rescan_by_coverage(request["start_height"], tip_height)

            self._just_rescanned = True
            self._address_usage_cache = None
            self._last_rescan_height = max(self._last_rescan_height, tip_height)
        return effective, widened

    async def rescan_from_height(
        self,
        start_height: int,
        addresses: list[str] | None = None,
        outpoints: list[tuple[str, int]] | None = None,
    ) -> None:
        """
        Rescan blockchain from a specific height for addresses.

        This triggers neutrino to re-check compact block filters from
        the specified height for relevant transactions.

        Uses the neutrino-api v0.4 rescan endpoint:
        POST /v1/rescan with {"start_height": N, "addresses": [...]}

        Note: The v0.4 API only supports address-based rescans.
        Outpoints are tracked via address watches instead.

        Args:
            start_height: Block height to start rescan from
            addresses: List of addresses to scan for (required for v0.4)
            outpoints: List of (txid, vout) outpoints - not directly supported,
                      will be ignored (use add_watch_outpoint instead)

        Raises:
            ValueError: If start_height is invalid or rescan depth exceeds limits
        """
        if not addresses:
            logger.warning("Rescan called without addresses - nothing to scan")
            return

        # Security: Validate start_height to prevent rescan abuse
        if start_height < self._min_valid_blockheight:
            raise ValueError(
                f"start_height {start_height} is below minimum valid height "
                f"{self._min_valid_blockheight} for {self.network}"
            )

        tip_height = await self.get_block_height()
        if start_height > tip_height:
            raise ValueError(f"start_height {start_height} is in the future (tip: {tip_height})")

        rescan_depth = tip_height - start_height
        if rescan_depth > self._max_rescan_depth:
            raise ValueError(
                f"Rescan depth {rescan_depth} exceeds maximum {self._max_rescan_depth} blocks"
            )

        # Track addresses locally (with limit check)
        for addr in addresses:
            await self.add_watch_address(addr)

        # Note: v0.4 API doesn't support outpoints in rescan
        if outpoints:
            logger.debug(
                "Outpoints parameter ignored in v0.4 rescan API. "
                "Use address-based watching instead."
            )
            for txid, vout in outpoints:
                self._watched_outpoints.add((txid, vout))

        try:
            await self._api_call(
                "POST",
                "v1/rescan",
                data={
                    "start_height": start_height,
                    "addresses": addresses,
                },
            )
            self._address_usage_cache = None
            logger.info(f"Started rescan from height {start_height} for {len(addresses)} addresses")

        except Exception as e:
            logger.error("Failed to start rescan")
            logger.bind(sensitive=True).error("Rescan failure detail: {}", e)
            raise

    async def close(self) -> None:
        """Close the HTTP client connection and reset so the backend can be reused."""
        await self.client.aclose()
        # Re-create a fresh client so this instance is usable again if the
        # wallet service is restarted (e.g. maker stop -> start in jmwalletd).
        self.client = self._build_http_client()
        self._watched_addresses = set()
        self._watched_outpoints = set()
        self._address_usage_cache = None
        self._filter_header_tip = 0
        self._synced = False
        self._initial_rescan_done = False
        self._initial_rescan_started = False
        self._last_rescan_height = 0
        self._rescan_in_progress = False
        self._just_rescanned = False
        self._server_capabilities = ServerCapabilities()


class NeutrinoConfig:
    """
    Configuration for running a neutrino daemon.

    This configuration can be used to start a neutrino process
    programmatically or generate a config file.
    """

    def __init__(
        self,
        network: str = "mainnet",
        data_dir: str = "/data/neutrino",
        listen_port: int = 8334,
        peers: list[str] | None = None,
        tor_socks: str | None = None,
        clearnet_initial_sync: bool = True,
        prefetch_filters: bool = True,
        prefetch_lookback_blocks: int = 105120,
    ):
        """
        Initialize neutrino configuration.

        Args:
            network: Bitcoin network (mainnet, testnet, regtest, signet)
            data_dir: Directory for neutrino data
            listen_port: Port for REST API
            peers: List of peer addresses to connect to
            tor_socks: Tor SOCKS5 proxy address (e.g., "127.0.0.1:9050")
            clearnet_initial_sync: Sync headers over clearnet before switching
                to Tor. Safe because headers are public deterministic data.
                Typically ~2x faster than Tor for initial header sync.
                Default: True.
            prefetch_filters: Enable background prefetch of compact block
                filters. Enabled by default because jm-wallet info scans
                these filters anyway, so prefetching saves time. With the
                default lookback of ~2 years, takes ~3 hours on clearnet
                and ~3GB disk on mainnet. Default: True.
            prefetch_lookback_blocks: When prefetch is enabled, only prefetch
                filters for this many recent blocks. 0 = prefetch all from
                genesis. Default: 105120 (~2 years).
        """
        self.network = network
        self.data_dir = data_dir
        self.listen_port = listen_port
        self.peers = peers or []
        self.tor_socks = tor_socks
        self.clearnet_initial_sync = clearnet_initial_sync
        self.prefetch_filters = prefetch_filters
        self.prefetch_lookback_blocks = prefetch_lookback_blocks

    def get_chain_params(self) -> dict[str, Any]:
        """Get chain-specific parameters."""
        params = {
            "mainnet": {
                "default_port": 8333,
                "dns_seeds": [
                    "seed.bitcoin.sipa.be",
                    "dnsseed.bluematt.me",
                    "dnsseed.bitcoin.dashjr.org",
                    "seed.bitcoinstats.com",
                    "seed.bitcoin.jonasschnelli.ch",
                    "seed.btc.petertodd.net",
                ],
            },
            "testnet": {
                "default_port": 18333,
                "dns_seeds": [
                    "testnet-seed.bitcoin.jonasschnelli.ch",
                    "seed.tbtc.petertodd.net",
                    "testnet-seed.bluematt.me",
                ],
            },
            "signet": {
                "default_port": 38333,
                "dns_seeds": [
                    "seed.signet.bitcoin.sprovoost.nl",
                ],
            },
            "regtest": {
                "default_port": 18444,
                "dns_seeds": [],
            },
        }
        return params.get(self.network, params["mainnet"])

    def to_args(self) -> list[str]:
        """Generate command-line arguments for neutrino daemon."""
        args = [
            f"--datadir={self.data_dir}",
            f"--{self.network}",
            f"--restlisten=0.0.0.0:{self.listen_port}",
        ]

        if self.tor_socks:
            args.append(f"--proxy={self.tor_socks}")

        for peer in self.peers:
            args.append(f"--addpeer={peer}")

        # Clearnet initial sync: safe because headers are public data
        if self.clearnet_initial_sync:
            args.append("--clearnet-initial-sync=true")
        else:
            args.append("--clearnet-initial-sync=false")

        # Filter prefetch (disabled by default to save ~15GB on mainnet)
        if self.prefetch_filters:
            args.append("--prefetchfilters=true")
            if self.prefetch_lookback_blocks > 0:
                args.append(f"--prefetchlookback={self.prefetch_lookback_blocks}")
        else:
            args.append("--prefetchfilters=false")

        return args

    def to_env(self) -> dict[str, str]:
        """Generate environment variables for neutrino daemon (Docker)."""
        env: dict[str, str] = {
            "NETWORK": self.network,
            "DATA_DIR": self.data_dir,
            "LISTEN_ADDR": f"0.0.0.0:{self.listen_port}",
            "CLEARNET_INITIAL_SYNC": str(self.clearnet_initial_sync).lower(),
            "PREFETCH_FILTERS": str(self.prefetch_filters).lower(),
        }

        if self.tor_socks:
            env["TOR_PROXY"] = self.tor_socks

        if self.peers:
            env["ADD_PEERS"] = ",".join(self.peers)

        if self.prefetch_filters and self.prefetch_lookback_blocks > 0:
            env["PREFETCH_LOOKBACK"] = str(self.prefetch_lookback_blocks)

        return env
