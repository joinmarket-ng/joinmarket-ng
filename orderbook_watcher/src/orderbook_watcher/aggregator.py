"""
Orderbook aggregation logic across multiple directory nodes.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections import OrderedDict
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from jmcore.bond_calc import calculate_timelocked_fidelity_bond_value
from jmcore.btc_script import derive_bond_address
from jmcore.crypto import NickIdentity
from jmcore.directory_client import DirectoryClientFeatureError
from jmcore.mempool_api import MempoolAPI, TxOut
from jmcore.models import FidelityBond, Offer, OrderBook
from jmcore.nick_auth import NickAuthMode
from jmcore.protocol import JM_VERSION, merge_positive_features, validate_feature_names
from loguru import logger

if TYPE_CHECKING:
    from jmwallet.backends.base import BlockchainBackend

from jmwallet.backends.base import BondVerificationRequest, BondVerificationResult

from orderbook_watcher.directory_client import DirectoryClient
from orderbook_watcher.health_checker import MakerHealthChecker

BOND_CACHE_TTL_SECONDS = 60.0
BOND_CACHE_MAX_SIZE = 4096
BOND_RETRY_CACHE_TTL_SECONDS = 60.0
BOND_RETRY_CACHE_MAX_SIZE = 4096
# Bond proofs do not sign the outpoint, so fresh bogus claims cost a maker
# nothing; each one still costs a backend lookup (a filter scan on neutrino).
MAX_BOND_VERIFICATION_CLAIMS_PER_UPDATE = 256
MAX_MEMPOOL_VERIFICATION_CLAIMS_PER_UPDATE = MAX_BOND_VERIFICATION_CLAIMS_PER_UPDATE
MEMPOOL_VERIFICATION_CONCURRENCY = 5
FEATURE_SCAN_BUDGET_SECONDS = 300.0


class _LatestOrderbookQueue(asyncio.Queue[OrderBook]):
    """A one-slot queue that retains the newest orderbook snapshot."""

    def __init__(self) -> None:
        super().__init__(maxsize=1)

    async def put(self, item: OrderBook) -> None:
        self.put_nowait(item)

    def put_nowait(self, item: OrderBook) -> None:
        if self.full():
            self.get_nowait()
            self.task_done()
        super().put_nowait(item)


class DirectoryNodeStatus:
    def __init__(
        self,
        node_id: str,
        tracking_started: datetime | None = None,
        grace_period_seconds: int = 0,
    ) -> None:
        self.node_id = node_id
        self.connected = False
        self.last_connected: datetime | None = None
        self.last_disconnected: datetime | None = None
        self.connection_attempts = 0
        self.successful_connections = 0
        self.total_uptime_seconds = 0.0
        self.current_session_start: datetime | None = None
        self.tracking_started = tracking_started or datetime.now(UTC)
        self.grace_period_seconds = grace_period_seconds
        # Exponential backoff state
        self.retry_delay: float = 4.0  # Initial retry delay in seconds
        self.retry_delay_max: float = 3600.0  # Max retry delay (1 hour)
        self.retry_delay_multiplier: float = 1.5

    def mark_connected(self, current_time: datetime | None = None) -> None:
        now = current_time or datetime.now(UTC)
        self.connected = True
        self.last_connected = now
        self.current_session_start = now
        self.successful_connections += 1
        # Reset retry delay on successful connection
        self.retry_delay = 4.0

    def mark_disconnected(self, current_time: datetime | None = None) -> None:
        now = current_time or datetime.now(UTC)
        if self.connected and self.current_session_start:
            # Only count uptime after grace period
            grace_end_ts = self.tracking_started.timestamp() + self.grace_period_seconds
            session_start_ts = self.current_session_start.timestamp()
            now_ts = now.timestamp()

            # Calculate the actual uptime to record (only after grace period)
            if now_ts > grace_end_ts:
                # Some or all of the session is after grace period
                counted_start = max(session_start_ts, grace_end_ts)
                session_duration = now_ts - counted_start
                self.total_uptime_seconds += max(0, session_duration)

        self.connected = False
        self.last_disconnected = now
        self.current_session_start = None

    def get_uptime_percentage(self, current_time: datetime | None = None) -> float:
        if not self.tracking_started:
            return 0.0
        now = current_time or datetime.now(UTC)
        elapsed = (now - self.tracking_started).total_seconds()

        # If we're still in grace period, return 100% uptime
        if elapsed < self.grace_period_seconds:
            return 100.0

        # Calculate total time excluding grace period
        total_time = elapsed - self.grace_period_seconds
        if total_time == 0:
            return 0.0

        # Calculate uptime, but only count time after grace period ends
        grace_end = self.tracking_started.timestamp() + self.grace_period_seconds
        current_uptime = self.total_uptime_seconds

        if self.connected and self.current_session_start:
            # Only count uptime after grace period ended
            session_start_ts = self.current_session_start.timestamp()
            if session_start_ts < grace_end:
                # Session started during grace period, only count time after grace ended
                uptime_duration = now.timestamp() - grace_end
            else:
                # Session started after grace period
                uptime_duration = (now - self.current_session_start).total_seconds()
            current_uptime += max(0, uptime_duration)

        return (current_uptime / total_time) * 100.0

    def to_dict(self, current_time: datetime | None = None) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "connected": self.connected,
            "last_connected": self.last_connected.isoformat() if self.last_connected else None,
            "last_disconnected": self.last_disconnected.isoformat()
            if self.last_disconnected
            else None,
            "connection_attempts": self.connection_attempts,
            "successful_connections": self.successful_connections,
            "uptime_percentage": round(self.get_uptime_percentage(current_time), 2),
            "tracking_started": self.tracking_started.isoformat()
            if self.tracking_started
            else None,
            "retry_delay": self.retry_delay,
        }

    def get_next_retry_delay(self) -> float:
        """Get the next retry delay using exponential backoff."""
        current_delay = self.retry_delay
        # Increase delay for next retry
        self.retry_delay = min(self.retry_delay * self.retry_delay_multiplier, self.retry_delay_max)
        return current_delay


class OrderbookAggregator:
    def __init__(
        self,
        directory_nodes: list[tuple[str, int]],
        network: str,
        mempool_api_url: str,
        mempool_api_use_tor: bool = True,
        socks_host: str = "127.0.0.1",
        socks_port: int = 9050,
        timeout: float = 30.0,
        max_retry_attempts: int = 3,
        retry_delay: float = 5.0,
        max_message_size: int = 2097152,
        uptime_grace_period: int = 60,
        stream_isolation: bool = False,
        blockchain_backend: BlockchainBackend | None = None,
        nick_identity: NickIdentity | None = None,
        nick_auth_mode: NickAuthMode = NickAuthMode.PREFER_VERIFIED,
        nick_auth_directory_ids: dict[str, str] | None = None,
        allow_clearnet_connections: bool = False,
        bitcoin_network: str | None = None,
    ) -> None:
        self.directory_nodes = directory_nodes
        self.network = network
        # Bond addresses are derived on the Bitcoin network; it defaults to the protocol network.
        self.bitcoin_network = bitcoin_network or network
        self.socks_host = socks_host
        self.socks_port = socks_port
        self.stream_isolation = stream_isolation
        self.timeout = timeout
        self.mempool_api_url = mempool_api_url
        self.mempool_api_use_tor = mempool_api_use_tor
        self.max_retry_attempts = max_retry_attempts
        self.retry_delay = retry_delay
        self.max_message_size = max_message_size
        self.uptime_grace_period = uptime_grace_period
        self.blockchain_backend = blockchain_backend
        self.nick_identity = nick_identity or NickIdentity(JM_VERSION)
        self.nick_auth_mode = nick_auth_mode
        self.nick_auth_directory_ids = nick_auth_directory_ids or {}
        self.allow_clearnet_connections = allow_clearnet_connections

        # Build the optional mempool proxy URL and pre-compute isolation credentials.
        self._dir_username: str | None = None
        self._dir_password: str | None = None
        self._hc_username: str | None = None
        self._hc_password: str | None = None
        socks_proxy: str | None = None
        if stream_isolation:
            from jmcore.tor_isolation import (  # noqa: PLC0415
                IsolationCategory,
                build_isolated_proxy_url,
                get_isolation_credentials,
            )

            if mempool_api_use_tor:
                socks_proxy = build_isolated_proxy_url(
                    socks_host, socks_port, IsolationCategory.MEMPOOL
                )
            dir_c = get_isolation_credentials(IsolationCategory.DIRECTORY)
            self._dir_username = dir_c.username
            self._dir_password = dir_c.password
            hc_c = get_isolation_credentials(IsolationCategory.HEALTH_CHECK)
            self._hc_username = hc_c.username
            self._hc_password = hc_c.password
        elif mempool_api_use_tor:
            socks_proxy = f"socks5h://{socks_host}:{socks_port}"
        self.mempool_api: MempoolAPI | None = None
        self._mempool_test_task: asyncio.Task[Any] | None = None
        if mempool_api_url:
            mempool_timeout = 60.0
            if mempool_api_use_tor:
                logger.info("Mempool API configured with Tor routing")
            else:
                logger.info("Mempool API configured for direct access")
            self.mempool_api = MempoolAPI(
                base_url=mempool_api_url,
                socks_proxy=socks_proxy,
                timeout=mempool_timeout,
                trust_env=False,
            )
            self._mempool_test_task = asyncio.create_task(self._test_mempool_connection())
        else:
            logger.info("Mempool API disabled by configuration; external mempool lookups are off")
        self.current_orderbook: OrderBook = OrderBook()
        self._lock = asyncio.Lock()
        self.clients: dict[str, DirectoryClient] = {}
        self.listener_tasks: list[asyncio.Task[Any]] = []
        self._bond_calculation_task: asyncio.Task[Any] | None = None
        self._bond_queue = _LatestOrderbookQueue()
        self._bond_cache: OrderedDict[str, tuple[FidelityBond, float]] = OrderedDict()
        self._bond_retry_cache: OrderedDict[str, tuple[bool | None, float]] = OrderedDict()
        self._bond_claims_reverified: set[str] = set()
        self._last_offers_hash: int = 0
        self._mempool_semaphore = asyncio.Semaphore(MEMPOOL_VERIFICATION_CONCURRENCY)
        self.node_statuses: dict[str, DirectoryNodeStatus] = {}
        self._retry_tasks: list[asyncio.Task[Any]] = []

        # Maker health checker for direct reachability verification
        self.health_checker = MakerHealthChecker(
            network=network,
            socks_host=socks_host,
            socks_port=socks_port,
            timeout=timeout,
            check_interval=600.0,  # Check each maker at most once per 10 minutes
            max_concurrent_checks=5,
            max_checks_per_batch=4096,
            max_batch_duration=FEATURE_SCAN_BUDGET_SECONDS,
            allow_clearnet_connections=allow_clearnet_connections,
            socks_username=self._hc_username,
            socks_password=self._hc_password,
        )
        self._feature_scan_lock = asyncio.Lock()

        for onion_address, port in directory_nodes:
            node_id = f"{onion_address}:{port}"
            self.node_statuses[node_id] = DirectoryNodeStatus(
                node_id, grace_period_seconds=uptime_grace_period
            )

    def _handle_client_disconnect(self, onion_address: str, port: int) -> None:
        node_id = f"{onion_address}:{port}"
        client = self.clients.pop(node_id, None)
        if client:
            client.stop()
        self._schedule_reconnect(onion_address, port)

    def _schedule_reconnect(self, onion_address: str, port: int) -> None:
        node_id = f"{onion_address}:{port}"
        self._retry_tasks = [task for task in self._retry_tasks if not task.done()]
        if any(task.get_name() == f"retry:{node_id}" for task in self._retry_tasks):
            logger.bind(sensitive=True).debug(f"Retry already scheduled for {node_id}")
            return
        retry_task = asyncio.create_task(self._retry_failed_connection(onion_address, port))
        retry_task.set_name(f"retry:{node_id}")
        self._retry_tasks.append(retry_task)
        logger.bind(sensitive=True).info(f"Scheduled retry task for {node_id}")

    async def fetch_from_directory(
        self, onion_address: str, port: int
    ) -> tuple[list[Offer], list[FidelityBond], str]:
        node_id = f"{onion_address}:{port}"
        logger.bind(sensitive=True).info(f"Fetching orderbook from directory: {node_id}")
        client = DirectoryClient(
            onion_address,
            port,
            self.network,
            nick_identity=self.nick_identity,
            socks_host=self.socks_host,
            socks_port=self.socks_port,
            timeout=self.timeout,
            max_message_size=self.max_message_size,
            nick_auth_mode=self.nick_auth_mode,
            nick_auth_directory_id=self.nick_auth_directory_ids.get(node_id),
            allow_clearnet_connections=self.allow_clearnet_connections,
            socks_username=self._dir_username,
            socks_password=self._dir_password,
        )
        try:
            await client.connect()
            offers, bonds = await client.fetch_orderbooks()

            for offer in offers:
                offer.directory_node = node_id
            for bond in bonds:
                bond.directory_node = node_id

            return offers, bonds, node_id
        except Exception as e:
            logger.error("Failed to fetch orderbook from directory")
            logger.bind(sensitive=True).error(f"Failed to fetch from directory {node_id}: {e}")
            return [], [], node_id
        finally:
            await client.close()

    async def update_orderbook(self) -> OrderBook:
        tasks = [
            self.fetch_from_directory(onion_address, port)
            for onion_address, port in self.directory_nodes
        ]

        results = await asyncio.gather(*tasks, return_exceptions=True)

        new_orderbook = OrderBook(timestamp=datetime.now(UTC))

        for result in results:
            if isinstance(result, BaseException):
                logger.error("Directory fetch failed")
                logger.bind(sensitive=True).error(f"Directory fetch failed: {result}")
                continue

            offers, bonds, node_id = result
            if offers or bonds:
                new_orderbook.add_offers(offers, node_id)
                new_orderbook.add_fidelity_bonds(bonds, node_id)

        await self._calculate_bond_values(new_orderbook)
        self._link_bonds_to_offers(new_orderbook)

        async with self._lock:
            self.current_orderbook = new_orderbook

        logger.info(
            f"Updated orderbook: {len(new_orderbook.offers)} offers, "
            f"{len(new_orderbook.fidelity_bonds)} bonds from "
            f"{len(new_orderbook.directory_nodes)} directory nodes"
        )

        return new_orderbook

    async def get_orderbook(self) -> OrderBook:
        async with self._lock:
            return self.current_orderbook

    async def _background_bond_calculator(self) -> None:
        while True:
            orderbook = await self._bond_queue.get()
            try:
                await self._calculate_bond_values(orderbook)
                self._link_bonds_to_offers(orderbook)
                logger.debug("Background bond calculation completed")
            except Exception as e:
                logger.error("Error in background bond calculator")
                logger.bind(sensitive=True).error(f"Error in background bond calculator: {e}")
            finally:
                self._bond_queue.task_done()

    async def _periodic_directory_connection_status(self) -> None:
        """Background task to periodically log directory connection status.

        This runs every 10 minutes to provide visibility into orderbook
        connectivity. Shows:
        - Total directory servers configured
        - Currently connected servers with uptime percentage
        - Disconnected servers (if any)
        """
        # First log after 5 minutes (give time for initial connection)
        await asyncio.sleep(300)

        while True:
            try:
                total_servers = len(self.directory_nodes)
                connected_nodes = []
                disconnected_nodes = []

                for node_id, status in self.node_statuses.items():
                    if status.connected:
                        uptime_pct = status.get_uptime_percentage()
                        connected_nodes.append(f"{node_id} ({uptime_pct:.1f}% uptime)")
                    else:
                        disconnected_nodes.append(node_id)

                connected_count = len(connected_nodes)

                logger.info(
                    f"Directory connection status: {connected_count}/{total_servers} connected"
                )
                if disconnected_nodes:
                    disconnected_str = ", ".join(disconnected_nodes[:5])
                    if len(disconnected_nodes) > 5:
                        disconnected_str += f", ... and {len(disconnected_nodes) - 5} more"
                    logger.bind(sensitive=True).warning(
                        f"Directory connection status: {connected_count}/{total_servers} connected. "
                        f"Disconnected: [{disconnected_str}]"
                    )
                else:
                    connected_str = ", ".join(connected_nodes[:5])
                    if len(connected_nodes) > 5:
                        connected_str += f", ... and {len(connected_nodes) - 5} more"
                    logger.bind(sensitive=True).info(
                        f"Directory connection status: {connected_count}/{total_servers} connected "
                        f"[{connected_str}]"
                    )

                # Log again in 10 minutes
                await asyncio.sleep(600)

            except asyncio.CancelledError:
                logger.info("Directory connection status task cancelled")
                break
            except Exception as e:
                logger.error("Directory connection status task failed")
                logger.bind(sensitive=True).error(f"Error in directory connection status task: {e}")
                await asyncio.sleep(600)

        logger.info("Directory connection status task stopped")

    async def _periodic_peerlist_refresh(self) -> None:
        """Background task to periodically refresh peerlists and clean up stale offers.

        Runs every 5 minutes and applies a per-directory trust model:

        1. Refresh each connected directory's peerlist.
        2. For directories that support GETPEERLIST and responded successfully,
           remove offers from that client whose nicks are NOT in that
           directory's current peerlist. This honours explicit disconnect
           announcements (";D") as well as silent drops the directory has
           since pruned from its registry.
        3. For directories without GETPEERLIST support (e.g. legacy reference
           implementation), fall back to age-based cleanup via
           ``cleanup_stale_offers``.
        Feature discovery runs independently so slow direct probes cannot
        postpone the next authoritative refresh.

        This replaces the previous cross-directory union model, where an
        offer was kept as long as ANY directory still reported the maker.
        That model retained orphan offers for makers that had disconnected
        from a directory but were still listed by another, which inflated
        per-directory offer counts.
        """
        # Initial wait to let connections stabilize
        await asyncio.sleep(120)

        refresh_interval = 300.0
        stale_offer_max_age = 1800.0

        while True:
            try:
                total_removed = 0
                refreshed = 0
                refresh_failures = 0
                fallback_cleanups = 0

                for node_id, client in list(self.clients.items()):
                    snapshot = None
                    try:
                        snapshot = await client.get_authoritative_peerlist_snapshot()
                        if snapshot is not None:
                            refreshed += 1
                    except Exception as e:
                        logger.bind(sensitive=True).debug(
                            f"Failed to refresh peerlist from {node_id}: {e}"
                        )
                        refresh_failures += 1

                    if snapshot is not None:
                        # Per-directory trust: drop offers from nicks the
                        # directory no longer reports as connected.
                        client_nicks = {key[0] for key in client.offers}
                        stale_nicks = client_nicks - snapshot.nicks
                        for nick in stale_nicks:
                            total_removed += client.remove_offers_for_nick(nick)
                        logger.bind(sensitive=True).debug(
                            f"Directory {node_id}: {len(snapshot.nicks)} active nicks, "
                            f"removed offers for {len(stale_nicks)} disconnected nicks"
                        )
                    elif client._peerlist_supported is False:
                        # Reference implementation fallback: prune by age.
                        removed = client.cleanup_stale_offers(max_age_seconds=stale_offer_max_age)
                        if removed:
                            fallback_cleanups += removed
                            logger.bind(sensitive=True).debug(
                                f"Directory {node_id}: fallback removed {removed} stale offers "
                                f"(no GETPEERLIST support)"
                            )

                if refreshed or refresh_failures:
                    logger.info(
                        f"Peerlist refresh: {refreshed} directories refreshed, "
                        f"{refresh_failures} failed, "
                        f"{total_removed} offers pruned from disconnected nicks, "
                        f"{fallback_cleanups} stale offers pruned by age"
                    )

                await asyncio.sleep(refresh_interval)

            except asyncio.CancelledError:
                logger.info("Peerlist refresh task cancelled")
                break
            except Exception as e:
                logger.error("Peerlist refresh task failed")
                logger.bind(sensitive=True).error(f"Error in peerlist refresh task: {e}")
                await asyncio.sleep(refresh_interval)

        logger.info("Peerlist refresh task stopped")

    def _prioritize_makers_for_scan(
        self,
        makers: list[tuple[str, str]],
    ) -> list[tuple[str, str]]:
        """Sort by bond value, zero fees, advertised features, then ascending fees.

        During sybil attacks the orderbook may contain thousands of fake offers.
        Scanning them in arbitrary order wastes the limited concurrent-check
        slots on attackers while legitimate makers never get their features
        discovered.  By processing bonded makers first (highest bond value first)
        and then prioritizing zero-fee and feature-advertising makers, we give
        useful bondless liquidity a chance before incremental-fee spam.

        Args:
            makers: List of (nick, location) tuples to prioritize.

        Returns:
            Sorted list of (nick, location) tuples.
        """
        # Build lookup: nick -> (best_bond_value, lowest_fee_rate)
        # We scan all clients for the best bond value and lowest fee for each nick.
        nick_bond_value: dict[str, int] = {}
        nick_fee_rate: dict[str, float] = {}
        nicks_with_features: set[str] = set()

        for client in self.clients.values():
            for key, offer_ts in client.offers.items():
                nick = key[0]
                offer = offer_ts.offer
                if any(offer.features.values()):
                    nicks_with_features.add(nick)

                # Track best (highest) bond value
                bond_val = offer.fidelity_bond_value
                if bond_val > nick_bond_value.get(nick, 0):
                    nick_bond_value[nick] = bond_val

                # Track lowest fee rate for ordering bondless makers.
                # Normalise both offer types to a comparable float:
                #   - Relative offers: the cjfee string is already a rate
                #     (e.g. "0.003" = 0.3%)
                #   - Absolute offers: express as rate relative to maxsize
                #     so that we have a rough comparison metric.
                try:
                    if offer.is_absolute_fee():
                        fee_rate = float(int(offer.cjfee)) / max(offer.maxsize, 1)
                    else:
                        fee_rate = float(offer.cjfee)
                except (ValueError, TypeError, ZeroDivisionError):
                    fee_rate = float("inf")

                if fee_rate < nick_fee_rate.get(nick, float("inf")):
                    nick_fee_rate[nick] = fee_rate

        def sort_key(item: tuple[str, str]) -> tuple[int, bool, bool, float]:
            nick = item[0]
            bond = nick_bond_value.get(nick, 0)
            fee = nick_fee_rate.get(nick, float("inf"))
            return (-bond, fee != 0, nick not in nicks_with_features, fee)

        sorted_makers = sorted(makers, key=sort_key)

        # Log a brief summary
        bonded_count = sum(1 for n, _ in sorted_makers if nick_bond_value.get(n, 0) > 0)
        logger.info(
            f"Scan priority: {bonded_count} bonded makers first, "
            f"{len(sorted_makers) - bonded_count} bondless "
            "(zero fees, advertised features, then fee-ascending)"
        )
        return sorted_makers

    async def _check_makers_without_features(self) -> None:
        """Check makers that have offers but no features discovered yet.

        This runs separately from peerlist refresh to discover features for
        makers whose directories do not support peerlist_features.

        Makers are scanned in priority order: bonded makers first (descending
        bond value), then zero fees, advertised features, and ascending fees. This ensures
        legitimate makers get their features discovered before sybil spam.
        """
        # Startup and periodic discovery may coincide. Never queue a duplicate
        # scan behind one already in progress.
        if self._feature_scan_lock.locked():
            return

        async with self._feature_scan_lock:
            await self._scan_makers_without_features()

    async def _scan_makers_without_features(self) -> None:
        makers_to_check: list[tuple[str, str]] = []

        for _node_id, client in self.clients.items():
            for key, _offer_ts in client.offers.items():
                nick = key[0]
                # Check if this peer has no features
                peer_features = client.peer_features.get(nick, {})
                if not peer_features:
                    # Try to find location
                    location = client._active_peers.get(nick)
                    if location and location != "NOT-SERVING-ONION":
                        makers_to_check.append((nick, location))

        # Deduplicate by location before sorting the remaining makers.
        unique_makers = {loc: (nick, loc) for nick, loc in makers_to_check}
        makers_list = self._prioritize_makers_for_scan(list(unique_makers.values()))

        if not makers_list:
            return

        logger.info(f"Feature discovery: Checking {len(makers_list)} makers without features")

        # Check makers and extract features from handshake
        health_statuses = await self.health_checker.check_makers_batch(makers_list)

        # Update features in directory clients' peer_features cache
        features_discovered = 0
        for _location, status in health_statuses.items():
            if status.reachable and status.features.features:
                try:
                    features_dict = status.features.to_dict()
                except ValueError as exc:
                    logger.bind(sensitive=True).debug(f"Skipping invalid probe features: {exc}")
                    continue
                features_discovered += 1
                # Update all clients with this peer's features using merge
                # (never overwrite/downgrade existing features)
                for client in self.clients.values():
                    if status.nick in client._active_peers:
                        try:
                            client._merge_peer_features(status.nick, features_dict)
                        except DirectoryClientFeatureError as exc:
                            logger.bind(sensitive=True).debug(
                                f"Skipping invalid probe feature merge: {exc}"
                            )

        if features_discovered > 0:
            logger.info(f"Feature discovery: Discovered features for {features_discovered} makers")

    async def _periodic_maker_health_check(self) -> None:
        """Background task to periodically probe makers for feature discovery.

        This task is purely informational and NEVER removes offers. Offer
        presence is governed exclusively by the directories' peerlists (see
        ``_periodic_peerlist_refresh``).

        It exists so we can still learn maker capabilities (e.g.
        ``neutrino_compat``) when a directory does not advertise
        ``peerlist_features`` (notably the legacy reference implementation).
        On healthy jm-ng directories the peerlist already carries features
        and this probe will mostly be a no-op since makers without missing
        features are skipped by ``_check_makers_without_features``.
        """
        # Initial wait lets the orderbook populate. The early one-shot scan
        # runs first; this periodic task is the only recurring scan trigger.
        await asyncio.sleep(120)

        check_interval = 300.0

        while True:
            try:
                await self._check_makers_without_features()
                await asyncio.sleep(check_interval)
            except asyncio.CancelledError:
                logger.info("Maker feature-discovery task cancelled")
                break
            except Exception as e:
                logger.error("Maker feature-discovery task failed")
                logger.bind(sensitive=True).error(f"Error in maker feature-discovery task: {e}")
                await asyncio.sleep(check_interval)

        logger.info("Maker feature-discovery task stopped")

    async def _connect_to_node(self, onion_address: str, port: int) -> DirectoryClient | None:
        node_id = f"{onion_address}:{port}"
        status = self.node_statuses[node_id]
        status.connection_attempts += 1

        logger.bind(sensitive=True).info(f"Connecting to directory: {node_id}")

        def on_disconnect() -> None:
            logger.bind(sensitive=True).info(f"Directory node {node_id} disconnected")
            status.mark_disconnected()
            self._handle_client_disconnect(onion_address, port)

        client = DirectoryClient(
            onion_address,
            port,
            self.network,
            nick_identity=self.nick_identity,
            socks_host=self.socks_host,
            socks_port=self.socks_port,
            timeout=self.timeout,
            max_message_size=self.max_message_size,
            on_disconnect=on_disconnect,
            nick_auth_mode=self.nick_auth_mode,
            nick_auth_directory_id=self.nick_auth_directory_ids.get(node_id),
            allow_clearnet_connections=self.allow_clearnet_connections,
            socks_username=self._dir_username,
            socks_password=self._dir_password,
        )

        try:
            await client.connect()
            status.mark_connected()
            logger.bind(sensitive=True).info(
                f"Successfully connected to directory: {node_id} (our nick: {client.nick})"
            )
            return client

        except Exception as e:
            logger.warning("Connection to directory failed")
            logger.bind(sensitive=True).warning(f"Connection to directory {node_id} failed: {e}")
            await client.close()
            status.mark_disconnected()
            self._schedule_reconnect(onion_address, port)
            return None

    async def _retry_failed_connection(self, onion_address: str, port: int) -> None:
        """Retry connecting to a directory with exponential backoff."""
        node_id = f"{onion_address}:{port}"
        status = self.node_statuses[node_id]

        while True:
            # Get next retry delay with exponential backoff
            retry_delay = status.get_next_retry_delay()
            logger.bind(sensitive=True).info(
                f"Waiting {retry_delay:.1f}s before retrying connection to {node_id}"
            )
            await asyncio.sleep(retry_delay)

            if node_id in self.clients:
                logger.bind(sensitive=True).debug(
                    f"Node {node_id} already connected, stopping retry"
                )
                return

            logger.bind(sensitive=True).info(f"Retrying connection to directory {node_id}...")
            client = await self._connect_to_node(onion_address, port)

            if client:
                self.clients[node_id] = client
                task = asyncio.create_task(client.listen_continuously())
                self.listener_tasks.append(task)
                logger.bind(sensitive=True).info(
                    f"Successfully reconnected to directory: {node_id}"
                )
                return

    async def start_continuous_listening(self) -> None:
        logger.info("Starting continuous listening on all directory nodes")

        self._bond_calculation_task = asyncio.create_task(self._background_bond_calculator())

        # Start periodic directory connection status logging task
        status_task = asyncio.create_task(self._periodic_directory_connection_status())
        self.listener_tasks.append(status_task)

        # Start periodic peerlist refresh task for cleanup
        peerlist_task = asyncio.create_task(self._periodic_peerlist_refresh())
        self.listener_tasks.append(peerlist_task)

        # Start periodic feature-discovery task (direct onion handshake to learn
        # maker capabilities when directories don't advertise peerlist_features).
        # This task NEVER removes offers; offer presence is governed by peerlist.
        health_check_task = asyncio.create_task(self._periodic_maker_health_check())
        self.listener_tasks.append(health_check_task)

        connection_tasks = [
            self._connect_to_node(onion_address, port)
            for onion_address, port in self.directory_nodes
        ]

        clients = await asyncio.gather(*connection_tasks, return_exceptions=True)

        for (onion_address, port), result in zip(self.directory_nodes, clients, strict=True):
            node_id = f"{onion_address}:{port}"

            if isinstance(result, BaseException):
                logger.error("Directory connection raised an exception")
                logger.bind(sensitive=True).error(
                    f"Connection to {node_id} raised exception: {result}"
                )
                retry_task = asyncio.create_task(self._retry_failed_connection(onion_address, port))
                self._retry_tasks.append(retry_task)
                logger.bind(sensitive=True).info(f"Scheduled retry task for {node_id}")
            elif result is not None:
                self.clients[node_id] = result
                task = asyncio.create_task(result.listen_continuously())
                self.listener_tasks.append(task)
                logger.bind(sensitive=True).info(f"Started listener task for {node_id}")
            else:
                retry_task = asyncio.create_task(self._retry_failed_connection(onion_address, port))
                self._retry_tasks.append(retry_task)
                logger.bind(sensitive=True).info(f"Scheduled retry task for {node_id}")

        # Start early feature discovery task - runs once after initial connections settle
        early_feature_task = asyncio.create_task(self._early_feature_discovery())
        self.listener_tasks.append(early_feature_task)

    async def _early_feature_discovery(self) -> None:
        """Run feature discovery shortly after startup to populate features quickly.

        This is a one-shot task that runs after a brief delay to allow initial
        offers to be received, then checks makers without features.
        """
        try:
            # Wait for initial offers to arrive (30 seconds should be enough for !orderbook responses)
            await asyncio.sleep(30)
            logger.info("Running early feature discovery for makers without features")
            await self._check_makers_without_features()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.bind(sensitive=True).debug(f"Early feature discovery error: {e}")

    async def stop_listening(self) -> None:
        logger.info("Stopping all directory listeners")

        if self._bond_calculation_task:
            self._bond_calculation_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._bond_calculation_task

        for task in self._retry_tasks:
            task.cancel()

        if self._retry_tasks:
            await asyncio.gather(*self._retry_tasks, return_exceptions=True)

        for client in self.clients.values():
            client.stop()

        for task in self.listener_tasks:
            task.cancel()

        if self.listener_tasks:
            await asyncio.gather(*self.listener_tasks, return_exceptions=True)

        for node_id, client in self.clients.items():
            self.node_statuses[node_id].mark_disconnected()
            await client.close()

        self.clients.clear()
        self.listener_tasks.clear()
        self._retry_tasks.clear()

    async def get_live_orderbook(self, calculate_bonds: bool = True) -> OrderBook:
        """Get the live orderbook with deduplication and bond value calculation.

        This method implements several key cleanup mechanisms:
        1. Deduplicates offers by bond UTXO - if multiple nicks use the same bond,
           only the most recently received offer is kept
        2. Deduplicates bonds by UTXO key
        3. Links bonds to offers and calculates bond values

        Returns:
            OrderBook with deduplicated offers and calculated bond values
        """
        orderbook = OrderBook(timestamp=datetime.now(UTC))
        all_offers_with_timestamps = self._collect_live_offers_and_bonds(orderbook)
        deduplicated_offers = self._deduplicate_bond_backed_offers(all_offers_with_timestamps)
        self._merge_offers_into_orderbook(orderbook, deduplicated_offers)
        self._deduplicate_bonds(orderbook)

        if calculate_bonds:
            self._apply_bond_cache(orderbook)
            await self._calculate_bond_values(orderbook)
            self._update_bond_cache(orderbook)
            self._link_bonds_to_offers(orderbook)

        self._populate_bond_directory_nodes(orderbook)
        self._enrich_offers_with_health_status(orderbook)
        return orderbook

    def _collect_live_offers_and_bonds(
        self, orderbook: OrderBook
    ) -> list[tuple[Offer, float, str | None, str]]:
        all_offers_with_timestamps: list[tuple[Offer, float, str | None, str]] = []
        total_offers_from_directories = 0
        total_bonds_from_directories = 0

        for node_id, client in self.clients.items():
            offers_with_ts = client.get_offers_with_timestamps()
            bonds = client.get_current_bonds()
            total_offers_from_directories += len(offers_with_ts)
            total_bonds_from_directories += len(bonds)

            offers_with_bonds_count = sum(
                1 for offer_ts in offers_with_ts if offer_ts.bond_utxo_key
            )
            logger.bind(sensitive=True).debug(
                f"Directory {node_id}: {len(offers_with_ts)} offers "
                f"({offers_with_bonds_count} with bonds), {len(bonds)} bonds"
            )

            for offer_ts in offers_with_ts:
                offer = offer_ts.offer
                offer.directory_node = node_id
                all_offers_with_timestamps.append(
                    (offer, offer_ts.received_at, offer_ts.bond_utxo_key, node_id)
                )

            for bond in bonds:
                bond.directory_node = node_id
            orderbook.add_fidelity_bonds(bonds, node_id)

        logger.info(
            f"Collected {total_offers_from_directories} offers and "
            f"{total_bonds_from_directories} bonds from {len(self.clients)} directories"
        )
        return all_offers_with_timestamps

    def _deduplicate_bond_backed_offers(
        self, all_offers_with_timestamps: list[tuple[Offer, float, str | None, str]]
    ) -> list[Offer]:
        bond_oid_to_best_offer: dict[
            tuple[str, int, int | None, str | None],
            tuple[Offer, float, list[str], str],
        ] = {}
        offers_without_bond: list[Offer] = []

        total_offers_processed = len(all_offers_with_timestamps)
        offers_with_bonds = 0
        offers_without_bonds = 0
        bond_replacements = 0

        for offer, timestamp, bond_utxo_key, _node_id in all_offers_with_timestamps:
            if not bond_utxo_key:
                offers_without_bonds += 1
                logger.bind(sensitive=True).debug(
                    f"Offer without bond from {offer.counterparty} (oid={offer.oid}, "
                    f"ordertype={offer.ordertype.value})"
                )
                offers_without_bond.append(offer)
                continue

            offers_with_bonds += 1
            bond_data = offer.fidelity_bond_data or {}
            dedup_key = (
                bond_utxo_key,
                offer.oid,
                bond_data.get("locktime"),
                bond_data.get("utxo_pub"),
            )
            existing = bond_oid_to_best_offer.get(dedup_key)
            if existing is None:
                directory_nodes = [offer.directory_node] if offer.directory_node else []
                logger.bind(sensitive=True).debug(
                    f"Bond deduplication: First offer for bond {bond_utxo_key[:20]}... "
                    f"from {offer.counterparty} (oid={offer.oid})"
                )
                bond_oid_to_best_offer[dedup_key] = (
                    offer,
                    timestamp,
                    directory_nodes,
                    offer.counterparty,
                )
                continue

            old_offer, old_timestamp, directory_nodes, old_counterparty = existing
            if (
                old_counterparty == offer.counterparty
                and offer.directory_node
                and offer.directory_node not in directory_nodes
            ):
                directory_nodes.append(offer.directory_node)
            old_expiry = (old_offer.fidelity_bond_data or {}).get("cert_expiry", -1)
            new_expiry = (offer.fidelity_bond_data or {}).get("cert_expiry", -1)
            if new_expiry != old_expiry:
                if new_expiry < old_expiry:
                    continue
                if old_counterparty == offer.counterparty:
                    new_directory_nodes = directory_nodes
                else:
                    new_directory_nodes = [offer.directory_node] if offer.directory_node else []
                bond_oid_to_best_offer[dedup_key] = (
                    offer,
                    timestamp,
                    new_directory_nodes,
                    offer.counterparty,
                )
                logger.bind(sensitive=True).debug(
                    f"Bond deduplication: Replaced certificate expiring at {old_expiry} "
                    f"with renewed certificate expiring at {new_expiry} for "
                    f"bond {bond_utxo_key[:20]}..."
                )
                continue

            if old_counterparty == offer.counterparty:
                if timestamp > old_timestamp:
                    bond_oid_to_best_offer[dedup_key] = (
                        offer,
                        timestamp,
                        directory_nodes,
                        offer.counterparty,
                    )
                logger.bind(sensitive=True).debug(
                    f"Bond deduplication: Same maker {offer.counterparty} (oid={offer.oid}) "
                    f"seen on {len(directory_nodes)} directories for bond {bond_utxo_key[:20]}..."
                )
                continue

            time_diff = timestamp - old_timestamp
            if abs(time_diff) < 60:
                # Routine and self-healing: the same bond seen under two nicks
                # within the skew window keeps the existing offer. This recurs
                # on every aggregation cycle for as long as both nicks are
                # announced, so it is diagnostic detail, not a warning.
                logger.bind(sensitive=True).debug(
                    f"Bond deduplication: Ignoring potential duplicate from {offer.counterparty} "
                    f"(oid={offer.oid}) - same bond as {old_offer.counterparty} "
                    f"(oid={old_offer.oid}) with only {abs(time_diff):.1f}s difference "
                    f"[bond UTXO: {bond_utxo_key[:20]}...]. Likely clock skew."
                )
                continue
            if time_diff <= 0:
                continue

            bond_replacements += 1
            logger.bind(sensitive=True).debug(
                f"Bond deduplication: Replacing offer from {old_offer.counterparty} "
                f"(oid={old_offer.oid}) with {offer.counterparty} (oid={offer.oid}) "
                f"[same bond UTXO: {bond_utxo_key[:20]}..., age_diff={time_diff:.1f}s]"
            )
            new_directory_nodes = [offer.directory_node] if offer.directory_node else []
            bond_oid_to_best_offer[dedup_key] = (
                offer,
                timestamp,
                new_directory_nodes,
                offer.counterparty,
            )

        if bond_replacements > 0:
            logger.info(
                f"Bond deduplication: Replaced {bond_replacements} offers from makers who "
                f"restarted with same bond. Result: {len(bond_oid_to_best_offer)} unique bond offers + "
                f"{len(offers_without_bond)} non-bond offers"
            )
        else:
            logger.debug(
                f"Bond deduplication: Processed {total_offers_processed} offers "
                f"({offers_with_bonds} with bonds, {offers_without_bonds} without bonds). "
                f"Result: {len(bond_oid_to_best_offer)} unique bond offers + "
                f"{len(offers_without_bond)} non-bond offers"
            )

        deduplicated_offers: list[Offer] = []
        for offer, _ts, directory_nodes, _counterparty in bond_oid_to_best_offer.values():
            offer.directory_nodes = directory_nodes
            deduplicated_offers.append(offer)
        deduplicated_offers.extend(offers_without_bond)
        return deduplicated_offers

    def _merge_offers_into_orderbook(
        self, orderbook: OrderBook, deduplicated_offers: list[Offer]
    ) -> None:
        offer_key_to_offer: dict[tuple[str, int], Offer] = {}
        for offer in deduplicated_offers:
            try:
                validate_feature_names(offer.features)
            except ValueError as exc:
                logger.bind(sensitive=True).debug(f"Ignoring invalid cached offer features: {exc}")
                # Retain the offer, but do not serve untrusted cached metadata or
                # mutate the source cache while constructing a response.
                offer = offer.model_copy(update={"features": {}})
            key = (offer.counterparty, offer.oid)
            if key not in offer_key_to_offer:
                if not offer.directory_nodes and offer.directory_node:
                    offer.directory_nodes = [offer.directory_node]
                offer_key_to_offer[key] = offer
                continue

            existing_offer = offer_key_to_offer[key]
            if offer.directory_node and offer.directory_node not in existing_offer.directory_nodes:
                existing_offer.directory_nodes.append(offer.directory_node)
            try:
                merged_features = merge_positive_features(existing_offer.features, offer.features)
            except ValueError as exc:
                logger.bind(sensitive=True).debug(
                    f"Skipping invalid cross-directory feature merge: {exc}"
                )
            else:
                existing_offer.features.update(merged_features)

        for offer in offer_key_to_offer.values():
            orderbook.offers.append(offer)
            for node in offer.directory_nodes:
                if node not in orderbook.directory_nodes:
                    orderbook.directory_nodes.append(node)

    def _deduplicate_bonds(self, orderbook: OrderBook) -> None:
        # Offers only link to a bond announced by the same nick. While directories
        # disagree about a restarted maker's nick, keep the bond of the nick whose
        # offer was kept, or that offer loses its bond value.
        offer_claims = {
            (offer.counterparty, self._claim_key(offer.fidelity_bond_data))
            for offer in orderbook.offers
            if offer.fidelity_bond_data
        }

        def rank(bond: FidelityBond, claim_key: str) -> tuple[bool, int]:
            return (bond.counterparty, claim_key) in offer_claims, bond.cert_expiry

        unique_bonds: dict[str, FidelityBond] = {}
        for bond in orderbook.fidelity_bonds:
            cache_key = self._bond_claim_key(bond)
            if cache_key not in unique_bonds:
                if bond.directory_node:
                    bond.directory_nodes = [bond.directory_node]
                unique_bonds[cache_key] = bond
                continue
            existing_bond = unique_bonds[cache_key]
            directory_nodes = set(existing_bond.directory_nodes)
            if bond.directory_node:
                directory_nodes.add(bond.directory_node)
            directory_nodes.update(bond.directory_nodes)
            if rank(bond, cache_key) > rank(existing_bond, cache_key):
                bond.directory_nodes = sorted(directory_nodes)
                unique_bonds[cache_key] = bond
            else:
                existing_bond.directory_nodes = sorted(directory_nodes)
        orderbook.fidelity_bonds = list(unique_bonds.values())

    @staticmethod
    def _claim_key(claim: dict[str, Any]) -> str:
        return ":".join(
            str(claim.get(field)) for field in ("utxo_txid", "utxo_vout", "locktime", "utxo_pub")
        )

    @staticmethod
    def _bond_claim_key(bond: FidelityBond) -> str:
        bond_data = bond.fidelity_bond_data or {}
        utxo_pub = bond_data.get("utxo_pub") or bond.script
        return f"{bond.utxo_txid}:{bond.utxo_vout}:{bond.locktime}:{utxo_pub}"

    def _get_active_bond_retry(self, cache_key: str) -> tuple[bool | None, float] | None:
        retry_entry = self._bond_retry_cache.get(cache_key)
        if retry_entry is None:
            return None

        retry_result, recorded_at = retry_entry
        if time.monotonic() - recorded_at >= BOND_RETRY_CACHE_TTL_SECONDS:
            self._bond_retry_cache.pop(cache_key, None)
            return None

        self._bond_retry_cache.move_to_end(cache_key)
        return retry_result, recorded_at

    def _record_bond_retry(self, bond: FidelityBond, result: bool | None) -> None:
        cache_key = self._bond_claim_key(bond)
        if result is False:
            self._bond_cache.pop(cache_key, None)
        self._bond_retry_cache[cache_key] = (result, time.monotonic())
        self._bond_retry_cache.move_to_end(cache_key)
        if len(self._bond_retry_cache) > BOND_RETRY_CACHE_MAX_SIZE:
            self._bond_retry_cache.popitem(last=False)

    @staticmethod
    def _apply_invalid_bond_state(bond: FidelityBond) -> None:
        bond.bond_value = None
        bond.verification_valid = False
        bond.verification_stale = False

    def _mark_bond_invalid(self, bond: FidelityBond) -> None:
        self._apply_invalid_bond_state(bond)
        self._record_bond_retry(bond, False)

    def _apply_bond_retry(self, bond: FidelityBond, result: bool | None) -> None:
        if result is False:
            self._apply_invalid_bond_state(bond)

    def _apply_bond_cache(self, orderbook: OrderBook) -> None:
        cached_count = 0
        current_time = int(datetime.now(UTC).timestamp())
        for bond in orderbook.fidelity_bonds:
            cache_key = self._bond_claim_key(bond)
            cached_entry = self._bond_cache.get(cache_key)
            if cached_entry is None:
                bond.bond_value = None
                bond.amount = 0
                bond.utxo_confirmation_timestamp = 0
                bond.utxo_confirmations = 0
                retry_entry = self._get_active_bond_retry(cache_key)
                if retry_entry is not None:
                    self._apply_bond_retry(bond, retry_entry[0])
                continue
            cached_bond, verified_at = cached_entry
            self._bond_cache.move_to_end(cache_key)
            bond.verification_stale = time.monotonic() - verified_at >= BOND_CACHE_TTL_SECONDS
            bond.amount = cached_bond.amount
            bond.utxo_confirmation_timestamp = cached_bond.utxo_confirmation_timestamp
            bond.utxo_confirmations = cached_bond.utxo_confirmations
            bond.verification_valid = cached_bond.verification_valid
            if cached_bond.utxo_confirmation_timestamp is not None:
                bond.bond_value = calculate_timelocked_fidelity_bond_value(
                    cached_bond.amount,
                    cached_bond.utxo_confirmation_timestamp,
                    bond.locktime,
                    current_time,
                )
            else:
                bond.bond_value = cached_bond.bond_value
            cached_count += 1
        if cached_count > 0:
            logger.debug(f"Loaded {cached_count}/{len(orderbook.fidelity_bonds)} bonds from cache")

    def _update_bond_cache(self, orderbook: OrderBook) -> None:
        for bond in orderbook.fidelity_bonds:
            cache_key = self._bond_claim_key(bond)
            if bond.verification_valid is False:
                self._bond_cache.pop(cache_key, None)
            elif (
                bond.verification_valid is True
                and bond.bond_value is not None
                and not bond.verification_stale
                and cache_key in self._bond_claims_reverified
            ):
                self._bond_cache[cache_key] = (bond, time.monotonic())
                self._bond_cache.move_to_end(cache_key)
                if len(self._bond_cache) > BOND_CACHE_MAX_SIZE:
                    self._bond_cache.popitem(last=False)

    def _link_bonds_to_offers(self, orderbook: OrderBook) -> None:
        for offer in orderbook.offers:
            offer.fidelity_bond_value = 0
            offer.fidelity_bond_verified = None
            offer.fidelity_bond_verification_stale = False

        bonds_by_claim: dict[tuple[Any, ...], FidelityBond] = {}
        bonds_by_counterparty: dict[str, list[FidelityBond]] = {}
        for bond in orderbook.fidelity_bonds:
            bonds_by_counterparty.setdefault(bond.counterparty, []).append(bond)
            claim = (
                bond.counterparty,
                bond.utxo_txid,
                bond.utxo_vout,
                bond.locktime,
                (bond.fidelity_bond_data or {}).get("utxo_pub") or bond.script,
            )
            try:
                bonds_by_claim.setdefault(claim, bond)
            except TypeError:
                continue

        for offer in orderbook.offers:
            if offer.fidelity_bond_data:
                data = offer.fidelity_bond_data
                try:
                    linked = bonds_by_claim.get(
                        (
                            offer.counterparty,
                            data.get("utxo_txid"),
                            data.get("utxo_vout"),
                            data.get("locktime"),
                            data.get("utxo_pub"),
                        )
                    )
                except TypeError:
                    linked = None
                if linked is not None:
                    if linked.bond_value is not None:
                        offer.fidelity_bond_value = linked.bond_value
                    offer.fidelity_bond_verified = linked.verification_valid
                    offer.fidelity_bond_verification_stale = linked.verification_stale
                continue

            matching_bonds = bonds_by_counterparty.get(offer.counterparty)
            if not matching_bonds:
                continue

            bond = max(
                matching_bonds,
                key=lambda candidate: (
                    candidate.bond_value if candidate.bond_value is not None else 0
                ),
            )
            if bond.fidelity_bond_data and bond.bond_value is not None:
                offer.fidelity_bond_data = bond.fidelity_bond_data
                offer.fidelity_bond_value = bond.bond_value
            logger.bind(sensitive=True).debug(
                f"Linked standalone bond from {bond.counterparty} "
                f"(txid={bond.utxo_txid[:16]}...) to offer oid={offer.oid}"
            )

    def _populate_bond_directory_nodes(self, orderbook: OrderBook) -> None:
        offers_by_counterparty: dict[str, list[Offer]] = {}
        for offer in orderbook.offers:
            offers_by_counterparty.setdefault(offer.counterparty, []).append(offer)

        for bond in orderbook.fidelity_bonds:
            maker_offers = offers_by_counterparty.get(bond.counterparty)
            if not maker_offers:
                continue
            all_directories: set[str] = set(bond.directory_nodes)
            for offer in maker_offers:
                all_directories.update(offer.directory_nodes)
            bond.directory_nodes = sorted(all_directories)

    def _enrich_offers_with_health_status(self, orderbook: OrderBook) -> None:
        location_by_counterparty: dict[str, str] = {}
        for offer in orderbook.offers:
            for client in self.clients.values():
                location = client._active_peers.get(offer.counterparty)
                if location and location != "NOT-SERVING-ONION":
                    location_by_counterparty[offer.counterparty] = location
                    break

        for offer in orderbook.offers:
            location = location_by_counterparty.get(offer.counterparty)
            if not location:
                continue
            health_status = self.health_checker.health_status.get(location)
            if health_status is None:
                continue

            try:
                health_features = health_status.features.to_dict()
                merged_features = merge_positive_features(offer.features, health_features)
            except ValueError as exc:
                logger.bind(sensitive=True).debug(f"Skipping invalid cached probe features: {exc}")
                continue
            offer.directly_reachable = health_status.reachable
            offer.features.update(merged_features)

    async def _is_valid_mempool_bond_output(self, bond: FidelityBond, utxo: TxOut) -> bool:
        assert self.mempool_api is not None
        bond_data = bond.fidelity_bond_data or {}
        utxo_pub_hex = bond_data.get("utxo_pub") or bond.script
        if not utxo_pub_hex:
            logger.bind(sensitive=True).debug(
                f"Bond {bond.utxo_txid}:{bond.utxo_vout} missing utxo_pub, skipping"
            )
            return False
        try:
            bond_address = derive_bond_address(
                bytes.fromhex(utxo_pub_hex), bond.locktime, self.bitcoin_network
            )
        except (ValueError, TypeError) as e:
            logger.bind(sensitive=True).debug(
                f"Failed to derive bond script for {bond.utxo_txid}:{bond.utxo_vout}: {e}"
            )
            return False
        if utxo.scriptpubkey != bond_address.scriptpubkey.hex():
            logger.bind(sensitive=True).debug(
                f"Bond {bond.utxo_txid}:{bond.utxo_vout} scriptPubKey mismatch"
            )
            return False

        outspend = await self.mempool_api.get_outspend(bond.utxo_txid, bond.utxo_vout)
        if outspend.spent:
            logger.bind(sensitive=True).debug(f"Bond {bond.utxo_txid}:{bond.utxo_vout} is spent")
            return False
        return True

    async def _calculate_bond_value_single(
        self, bond: FidelityBond, current_time: int
    ) -> FidelityBond:
        if bond.bond_value is not None and not bond.verification_stale:
            return bond

        if self.mempool_api is None:
            return bond

        async with self._mempool_semaphore:
            try:
                tx_data = await self.mempool_api.get_transaction(bond.utxo_txid)
                if not tx_data or not tx_data.status.confirmed:
                    logger.bind(sensitive=True).debug(
                        f"Bond {bond.utxo_txid}:{bond.utxo_vout} not confirmed"
                    )
                    self._mark_bond_invalid(bond)
                    return bond

                if bond.utxo_vout >= len(tx_data.vout):
                    logger.bind(sensitive=True).warning(
                        f"Invalid vout {bond.utxo_vout} for tx {bond.utxo_txid} "
                        f"(only {len(tx_data.vout)} outputs)"
                    )
                    self._mark_bond_invalid(bond)
                    return bond

                utxo = tx_data.vout[bond.utxo_vout]
                if not await self._is_valid_mempool_bond_output(bond, utxo):
                    self._mark_bond_invalid(bond)
                    return bond

                amount = utxo.value
                confirmation_time = tx_data.status.block_time or current_time

                bond_value = calculate_timelocked_fidelity_bond_value(
                    amount, confirmation_time, bond.locktime, current_time
                )

                bond.bond_value = bond_value
                bond.amount = amount
                bond.utxo_confirmation_timestamp = confirmation_time
                bond.verification_valid = True
                bond.verification_stale = False
                cache_key = self._bond_claim_key(bond)
                self._bond_claims_reverified.add(cache_key)
                self._bond_retry_cache.pop(cache_key, None)

                logger.bind(sensitive=True).debug(
                    f"Bond {bond.counterparty}: value={bond_value}, "
                    f"amount={amount}, locktime={datetime.fromtimestamp(bond.locktime, UTC)}, "
                    f"confirmed={datetime.fromtimestamp(confirmation_time, UTC)}"
                )

            except Exception as e:
                logger.error("Failed to calculate bond value")
                logger.bind(sensitive=True).error(
                    f"Failed to calculate bond value for {bond.utxo_txid}: {e}"
                )
                logger.bind(sensitive=True).debug(
                    f"Bond data: txid={bond.utxo_txid}, vout={bond.utxo_vout}, amount={bond.amount}"
                )
                self._record_bond_retry(bond, None)

        return bond

    async def _calculate_bond_values(self, orderbook: OrderBook) -> None:
        """Calculate bond values, using blockchain backend if available, else mempool API."""
        self._bond_claims_reverified.clear()
        current_block_height = await self._get_current_block_height()
        orderbook.current_block_height = current_block_height

        if self.blockchain_backend is not None:
            await self._calculate_bond_values_via_backend(orderbook)
        else:
            await self._calculate_bond_values_via_mempool(orderbook)

    async def _get_current_block_height(self) -> int | None:
        try:
            if self.blockchain_backend is not None:
                current_block_height = await self.blockchain_backend.get_block_height()
            elif self.mempool_api is not None:
                current_block_height = await self.mempool_api.get_block_height()
            else:
                logger.debug("Cannot verify bond certificate expiry: no height source configured")
                return None
        except Exception as e:
            logger.bind(sensitive=True).warning(f"Cannot verify bond certificate expiry: {e}")
            return None

        if type(current_block_height) is not int or current_block_height < 0:
            logger.warning(
                f"Cannot verify bond certificate expiry: invalid block height "
                f"{current_block_height!r}"
            )
            return None
        return current_block_height

    def _select_bond_claims_for_verification(
        self, orderbook: OrderBook
    ) -> list[tuple[str, list[FidelityBond]]]:
        """Pick at most a bounded number of distinct claims needing verification.

        Claims whose earlier verification succeeded but has gone stale come
        first, so a flood of fresh bogus claims cannot displace known bonds.
        Each selected claim lists every bond object carrying it, representative
        (a stale verified one when present) first.
        """
        claims: dict[str, list[FidelityBond]] = {}
        stale_verified: set[str] = set()

        for bond in orderbook.fidelity_bonds:
            if bond.bond_value is not None and not bond.verification_stale:
                continue

            cache_key = self._bond_claim_key(bond)
            retry_entry = self._get_active_bond_retry(cache_key)
            if retry_entry is not None:
                self._apply_bond_retry(bond, retry_entry[0])
                continue

            group = claims.setdefault(cache_key, [])
            is_stale_verified = bond.verification_valid is True and bond.verification_stale
            if is_stale_verified and cache_key not in stale_verified:
                stale_verified.add(cache_key)
                group.insert(0, bond)
            else:
                group.append(bond)

        ordered = [item for item in claims.items() if item[0] in stale_verified]
        ordered.extend(item for item in claims.items() if item[0] not in stale_verified)
        if len(ordered) > MAX_BOND_VERIFICATION_CLAIMS_PER_UPDATE:
            logger.warning(
                f"Deferring verification for {len(ordered) - MAX_BOND_VERIFICATION_CLAIMS_PER_UPDATE}"
                f" bond claims after {MAX_BOND_VERIFICATION_CLAIMS_PER_UPDATE} this update"
            )
        return ordered[:MAX_BOND_VERIFICATION_CLAIMS_PER_UPDATE]

    async def _calculate_bond_values_via_backend(self, orderbook: OrderBook) -> None:
        """Calculate bond values using the blockchain backend's verify_bonds().

        This path is used when a full node or neutrino backend is configured,
        providing trustless and private bond verification without external API calls.
        """
        current_time = int(datetime.now(UTC).timestamp())

        # Build verification requests from bonds that need values
        bonds_to_verify: list[tuple[list[FidelityBond], BondVerificationRequest]] = []

        for _cache_key, claim_bonds in self._select_bond_claims_for_verification(orderbook):
            bond = claim_bonds[0]
            # Get utxo_pub and locktime from bond data
            bond_data = bond.fidelity_bond_data
            utxo_pub_hex: str | None = None
            locktime: int = bond.locktime

            if bond_data:
                utxo_pub_hex = bond_data.get("utxo_pub")

            if not utxo_pub_hex and bond.script:
                # Fallback: the `script` field stores utxo_pub hex
                utxo_pub_hex = bond.script

            if not utxo_pub_hex:
                logger.bind(sensitive=True).debug(
                    f"Bond {bond.utxo_txid}:{bond.utxo_vout} missing utxo_pub, skipping"
                )
                for claim_bond in claim_bonds:
                    self._record_bond_retry(claim_bond, False)
                continue

            try:
                utxo_pub_bytes = bytes.fromhex(utxo_pub_hex)
                bond_addr = derive_bond_address(utxo_pub_bytes, locktime, self.bitcoin_network)
            except Exception as e:
                logger.bind(sensitive=True).debug(
                    f"Failed to derive bond address for {bond.utxo_txid}:{bond.utxo_vout}: {e}"
                )
                for claim_bond in claim_bonds:
                    self._record_bond_retry(claim_bond, False)
                continue

            request = BondVerificationRequest(
                txid=bond.utxo_txid,
                vout=bond.utxo_vout,
                utxo_pub=utxo_pub_bytes,
                locktime=locktime,
                address=bond_addr.address,
                scriptpubkey=bond_addr.scriptpubkey.hex(),
            )
            bonds_to_verify.append((claim_bonds, request))

        if not bonds_to_verify:
            return

        logger.info(f"Verifying {len(bonds_to_verify)} bonds via blockchain backend...")

        try:
            assert self.blockchain_backend is not None
            results = await self.blockchain_backend.verify_bonds(
                [req for _, req in bonds_to_verify]
            )
        except Exception as e:
            logger.error("Backend bond verification failed")
            logger.bind(sensitive=True).error(f"Backend bond verification failed: {e}")
            for claim_bonds, _request in bonds_to_verify:
                for bond in claim_bonds:
                    self._record_bond_retry(bond, None)
            return
        if len(results) != len(bonds_to_verify):
            logger.bind(sensitive=True).error(
                f"Backend returned {len(results)} bond results for {len(bonds_to_verify)} requests"
            )
            for claim_bonds, _request in bonds_to_verify:
                for bond in claim_bonds:
                    self._record_bond_retry(bond, None)
            return

        # Update bond objects with results
        for (claim_bonds, request), result in zip(bonds_to_verify, results, strict=True):
            for bond in claim_bonds:
                self._apply_backend_bond_result(bond, request, result, current_time)

        valid_count = sum(1 for r in results if r.valid)
        logger.info(f"Bond verification complete: {valid_count}/{len(bonds_to_verify)} verified")

    def _apply_backend_bond_result(
        self,
        bond: FidelityBond,
        request: BondVerificationRequest,
        result: BondVerificationResult,
        current_time: int,
    ) -> None:
        if (result.txid, result.vout) != (request.txid, request.vout):
            logger.bind(sensitive=True).error(
                f"Bond verification result mismatch: requested "
                f"{request.txid}:{request.vout}, received {result.txid}:{result.vout}"
            )
            self._record_bond_retry(bond, None)
            return
        if not result.valid and not result.conclusive:
            logger.bind(sensitive=True).debug(
                f"Bond {bond.utxo_txid}:{bond.utxo_vout} unresolved: {result.error}"
            )
            self._record_bond_retry(bond, None)
            return
        if not result.valid:
            logger.bind(sensitive=True).debug(
                f"Bond {bond.utxo_txid}:{bond.utxo_vout} invalid: {result.error}"
            )
            bond.bond_value = None
            bond.amount = 0
            bond.utxo_confirmation_timestamp = 0
            bond.utxo_confirmations = 0
            bond.verification_valid = False
            bond.verification_stale = False
            self._record_bond_retry(bond, False)
            return

        bond_value = calculate_timelocked_fidelity_bond_value(
            result.value, result.block_time, bond.locktime, current_time
        )

        bond.bond_value = bond_value
        bond.amount = result.value
        bond.utxo_confirmation_timestamp = result.block_time
        bond.utxo_confirmations = result.confirmations
        bond.verification_valid = True
        bond.verification_stale = False
        cache_key = self._bond_claim_key(bond)
        self._bond_claims_reverified.add(cache_key)
        self._bond_retry_cache.pop(cache_key, None)

        logger.bind(sensitive=True).debug(
            f"Bond {bond.counterparty}: value={bond_value}, "
            f"amount={result.value}, locktime={datetime.fromtimestamp(bond.locktime, UTC)}, "
            f"confirmed={datetime.fromtimestamp(result.block_time, UTC)}"
        )

    async def _calculate_bond_values_via_mempool(self, orderbook: OrderBook) -> None:
        """Calculate bond values via mempool API (legacy path)."""
        if self.mempool_api is None:
            logger.debug("Skipping mempool bond calculation (mempool API disabled)")
            return

        current_time = int(datetime.now(UTC).timestamp())
        # Only the representative of each claim is looked up, as before.
        jobs = [
            (cache_key, claim_bonds[0])
            for cache_key, claim_bonds in self._select_bond_claims_for_verification(orderbook)
        ]

        for start in range(0, len(jobs), MEMPOOL_VERIFICATION_CONCURRENCY):
            batch = jobs[start : start + MEMPOOL_VERIFICATION_CONCURRENCY]
            await asyncio.gather(
                *(self._calculate_bond_value_single(bond, current_time) for _key, bond in batch),
                return_exceptions=True,
            )

    async def _test_mempool_connection(self) -> None:
        """Test the configured mempool connection on startup."""
        if self.mempool_api is None:
            return

        try:
            success = await self.mempool_api.test_connection()
            if success:
                logger.info("Mempool API connection test successful")
            else:
                logger.warning(
                    "Mempool API connection test failed - bond value calculation may not work"
                )
        except Exception as e:
            logger.error("Mempool API connection test error")
            logger.bind(sensitive=True).error(f"Mempool API connection test error: {e}")
            logger.warning("Bond value calculation may not work without mempool API access")
