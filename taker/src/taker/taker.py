"""
Main Taker class for CoinJoin execution.

Orchestrates the complete CoinJoin protocol:
1. Fetch orderbook from directory nodes
2. Select makers and generate PoDLE commitment
3. Send !fill requests and receive !pubkey responses
4. Send !auth with PoDLE proof and receive !ioauth (maker UTXOs)
5. Build unsigned transaction and send !tx
6. Collect !sig responses and broadcast

Reference: Original joinmarket-clientserver/src/jmclient/taker.py
"""

from __future__ import annotations

import asyncio
import inspect
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, cast

from jmcore.bitcoin import (
    address_to_scriptpubkey_for_network,
    calculate_tx_vsize,
    get_address_type,
)
from jmcore.bond_calc import calculate_timelocked_fidelity_bond_value
from jmcore.btc_script import derive_bond_address
from jmcore.commitment_blacklist import set_blacklist_path
from jmcore.constants import BITCOIN_DUST_THRESHOLD
from jmcore.crypto import NickIdentity
from jmcore.fee_policy import fee_rate_meets_minimum, output_script_extra_vsize
from jmcore.logging_context import coinjoin_id_from_commitment, coinjoin_log_context
from jmcore.models import Offer
from jmcore.notifications import get_notifier
from jmcore.paths import read_nick_state
from jmcore.protocol import FEATURE_NEUTRINO_COMPAT, JM_VERSION
from jmcore.tasks import spawn_task
from jmwallet.backends.base import BlockchainBackend, BondVerificationRequest
from jmwallet.history import (
    update_taker_awaiting_transaction_broadcast,
)
from jmwallet.wallet.models import UTXOInfo
from jmwallet.wallet.service import WalletService
from jmwallet.wallet.signing import (
    deserialize_transaction,
)
from jmwallet.wallet.spend import resolve_input_utxos
from loguru import logger

from taker.coinjoin_session import CoinJoinSession
from taker.config import BarePubkeyPolicy, Schedule, TakerConfig, resolve_counterparty_count
from taker.eligibility import (
    classify_utxos,
    fidelity_bond_inputs,
    podle_threshold_met,
    selectable_for_interactive,
)
from taker.models import MakerSession, PhaseResult, TakerState
from taker.monitoring import TakerMonitoringMixin
from taker.multi_directory import MultiDirectoryClient
from taker.orderbook import (
    MakerChoice,
    OrderbookManager,
    calculate_cj_fee,
    calculate_cj_fee_plan,
    maker_selection_keys,
)
from taker.podle_manager import CommitmentHistoryError, PoDLEManager

# Backward-compatible re-exports: many tests and modules import these from taker.taker
__all__ = [
    "MultiDirectoryClient",
    "TakerState",
    "MakerSession",
    "PhaseResult",
    "Taker",
    "warn_if_destination_script_mismatch",
]


# JM-NG wallets are uniformly wpkh descriptors, so any non-p2wpkh destination
# mixes script types in the CoinJoin output and acts as a fingerprint linking
# the taker output back to its inputs.
_WALLET_OUTPUT_SCRIPT_TYPE = "p2wpkh"
ConfirmationCallback = Callable[..., bool | Awaitable[bool]]


def _append_confirmation_hint(message: str, taker_utxo_age: int) -> str:
    """Append the standard ``taker_utxo_age`` guidance to a selection error.

    Used so insufficient-funds errors from coin selection consistently tell the
    user that CoinJoin inputs need confirmations and how to relax the setting.
    """
    return (
        f"{message}. CoinJoin requires UTXOs with at least "
        f"{taker_utxo_age} confirmation(s) (taker_utxo_age setting). "
        f"Wait for more confirmations or lower taker_utxo_age in your config."
    )


@dataclass(frozen=True)
class _FeeHeadroomFailure:
    """Why a maker set fails the fee preflight.

    ``sweep_underfunded`` means the set's maker fees exceed the approved sweep
    funding; a different (cheaper) maker set can still fit.
    """

    reason: str
    sweep_underfunded: bool = False


def _estimate_initial_tx_shape(
    num_taker_inputs: int,
    num_makers: int,
    *,
    is_sweep: bool,
    max_maker_utxos: int,
) -> tuple[int, int]:
    """Estimate the pre-negotiation transaction shape shown to the user."""
    if is_sweep:
        # Match the reference's ordinary-case estimate. The admission cap limits
        # consolidation abuse, but budgeting for that extreme burns excess fees
        # whenever makers contribute their usual smaller input sets.
        inputs_per_maker = min(3, max_maker_utxos) if max_maker_utxos > 0 else 3
        maker_inputs = num_makers * inputs_per_maker
        num_outputs = 1 + num_makers * 2
    else:
        maker_inputs = math.ceil(num_makers * 1.2)
        num_outputs = 2 + num_makers * 2
    return num_taker_inputs + maker_inputs, num_outputs


def _initial_fee_confirmation_values(
    session: CoinJoinSession,
    num_taker_inputs: int,
    num_makers: int,
    max_maker_utxos: int,
) -> tuple[int, int, int, float]:
    """Return the transaction shape, fee, and rate used in initial confirmation."""
    estimated_inputs, estimated_outputs = _estimate_initial_tx_shape(
        num_taker_inputs,
        num_makers,
        is_sweep=session.is_sweep,
        max_maker_utxos=max_maker_utxos,
    )
    if session.is_sweep:
        estimated_tx_fee = session._sweep_tx_fee_budget
        estimated_fee_rate = session._fee_rate
    else:
        estimated_tx_fee = session._estimate_tx_fee(estimated_inputs, estimated_outputs)
        estimated_fee_rate = session._randomized_fee_rate
    return (
        estimated_inputs,
        estimated_outputs,
        estimated_tx_fee,
        estimated_fee_rate if estimated_fee_rate is not None else 1.0,
    )


def warn_if_destination_script_mismatch(destination: str) -> str | None:
    """
    Emit a warning when the destination address does not match the wallet's
    native script type. Returns the detected destination type on mismatch,
    None otherwise (matched type, or unparseable address - the canonical
    validation error is produced later in the pipeline).

    See issue #113.
    """
    try:
        dest_type = get_address_type(destination)
    except ValueError:
        return None
    if dest_type == _WALLET_OUTPUT_SCRIPT_TYPE:
        return None
    logger.warning(
        f"Destination address is {dest_type} but wallet is "
        f"{_WALLET_OUTPUT_SCRIPT_TYPE} (native segwit). Mixing script types "
        "in CoinJoin outputs fingerprints your output and reduces the "
        "effective anonymity set. Consider sending to a bech32 "
        "(bc1q.../tb1q...) address instead."
    )
    return dest_type


class Taker(TakerMonitoringMixin):
    """
    Main Taker class for executing CoinJoin transactions.
    """

    def __init__(
        self,
        wallet: WalletService,
        backend: BlockchainBackend,
        config: TakerConfig,
        confirmation_callback: ConfirmationCallback | None = None,
    ):
        """
        Initialize the Taker.

        Args:
            wallet: Wallet service for UTXO management and signing
            backend: Blockchain backend for broadcasting
            config: Taker configuration
            confirmation_callback: Optional callback for user confirmation before proceeding
        """
        self.wallet = wallet
        self.backend = backend
        self.config = config
        self.confirmation_callback = confirmation_callback

        self.nick_identity = NickIdentity(JM_VERSION)
        self.nick = self.nick_identity.nick
        self.state = TakerState.IDLE
        # Source mixdepth of the most recent ``do_coinjoin`` call. With
        # interactive selection this is derived from the selected UTXOs, so
        # callers (e.g. the CLI confirmation prompt) can display it.
        self.last_source_mixdepth: int | None = None

        # Advertise neutrino_compat if our backend can provide extended UTXO metadata.
        # This tells other peers that we can provide scriptpubkey and blockheight.
        # Full nodes (Bitcoin Core) can provide this; light clients (Neutrino) cannot.
        neutrino_compat = backend.can_provide_neutrino_metadata()

        # Directory client
        self.directory_client = MultiDirectoryClient(
            directory_servers=config.directory_servers,
            network=config.network.value,
            nick_identity=self.nick_identity,
            socks_host=config.socks_host,
            socks_port=config.socks_port,
            connection_timeout=config.connection_timeout,
            nick_auth_mode=config.nick_auth_mode,
            nick_auth_directory_ids=config.nick_auth_directory_ids,
            allow_clearnet_connections=config.allow_clearnet_connections,
            neutrino_compat=neutrino_compat,
            stream_isolation=config.stream_isolation,
        )

        # Orderbook manager
        # Read maker nick from state file to exclude from peer selection (self-CoinJoin protection)
        own_wallet_nicks: set[str] = set()
        maker_nick = read_nick_state(config.data_dir, "maker")
        if maker_nick:
            own_wallet_nicks.add(maker_nick)
            logger.info(f"Self-CoinJoin protection: excluding maker nick {maker_nick}")

        self.orderbook_manager = OrderbookManager(
            config.max_cj_fee,
            bondless_makers_allowance=config.bondless_makers_allowance,
            bondless_require_zero_fee=config.bondless_makers_allowance_require_zero_fee,
            data_dir=config.data_dir,
            own_wallet_nicks=own_wallet_nicks,
            require_quantized_cj_fees=config.require_quantized_cj_fees,
            round_up_cj_fees=config.round_up_cj_fees,
            equalize_cj_fees=config.equalize_cj_fees,
        )

        # PoDLE manager for commitment tracking
        self.podle_manager = PoDLEManager(
            config.data_dir,
            mnemonic=config.mnemonic.get_secret_value(),
            passphrase=config.passphrase.get_secret_value(),
        )

        # Per-CoinJoin state and protocol phases live in a dedicated
        # ``CoinJoinSession``. ``Taker`` owns persistent infrastructure
        # (wallet, backend, config, directory client, orderbook manager,
        # PoDLE manager, schedule) and delegates the protocol phases to the
        # session, which is reset at the start of each ``do_coinjoin`` call.
        self._session = CoinJoinSession()
        self._session.attach(self)
        self._round_lock = asyncio.Lock()
        self._coinjoin_log_context: Any | None = None

        # Schedule for tumbler-style operations
        self.schedule: Schedule | None = None

        # Background task tracking
        self.running = False
        self._stopped = False
        self._background_tasks: list[asyncio.Task[None]] = []

    async def _request_confirmation(
        self,
        *,
        timeout: float | None = None,
        **kwargs: Any,
    ) -> bool:
        """Run a synchronous or awaitable confirmation callback with freshness enforcement."""
        callback = self.confirmation_callback
        if callback is None:
            return True

        loop = asyncio.get_running_loop()
        started_at = loop.time()
        result = callback(**kwargs)
        if inspect.isawaitable(result):
            awaitable = cast(Awaitable[bool], result)
            confirmed = (
                await asyncio.wait_for(awaitable, timeout=timeout)
                if timeout is not None and timeout > 0
                else await awaitable
            )
        else:
            confirmed = result

        # Synchronous callbacks cannot be interrupted portably. Reject their
        # answer after return if the prepared preview has already expired.
        if timeout is not None and timeout > 0 and loop.time() - started_at >= timeout:
            raise TimeoutError
        return bool(confirmed)

    def _activate_coinjoin_log_context(self) -> str | None:
        """Replace this task's CoinJoin log context after a commitment rotation."""
        current_context = getattr(self, "_coinjoin_log_context", None)
        if current_context is not None:
            current_context.__exit__(None, None, None)
        self._coinjoin_log_context = None
        commitment = self._session.podle_commitment
        if commitment is None:
            raise RuntimeError("Cannot activate CoinJoin logging without a PoDLE commitment")
        commitment_hex = commitment.commitment.commitment.hex()
        if not isinstance(commitment_hex, str):
            return None
        try:
            coinjoin_id = coinjoin_id_from_commitment(commitment_hex)
        except ValueError:
            return None
        self._coinjoin_log_context = coinjoin_log_context(commitment_hex)
        self._coinjoin_log_context.__enter__()
        return coinjoin_id

    def _clear_coinjoin_log_context(self) -> None:
        """Clear the task-local CoinJoin context at the end of a round."""
        current_context = getattr(self, "_coinjoin_log_context", None)
        if current_context is not None:
            current_context.__exit__(None, None, None)
        self._coinjoin_log_context = None

    def _current_coinjoin_id(self) -> str | None:
        commitment = self._session.podle_commitment
        if commitment is None:
            return None
        commitment_hex = commitment.commitment.commitment.hex()
        if not isinstance(commitment_hex, str):
            return None
        try:
            return coinjoin_id_from_commitment(commitment_hex)
        except ValueError:
            return None

    async def sync_wallet(self) -> int:
        """
        Sync the wallet and return total balance.

        This method is separated from start() to allow callers to check
        funds before connecting to directory servers (avoiding unnecessary
        network connections when funds are insufficient).

        Returns:
            Total wallet balance in satoshis.
        """
        logger.info("Starting taker")
        logger.bind(sensitive=True).info(f"Starting taker (nick: {self.nick})")

        # Log wallet name if using descriptor wallet backend
        from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend

        if isinstance(self.backend, DescriptorWalletBackend):
            logger.info("Using descriptor wallet backend")
            logger.bind(sensitive=True).info(f"Using wallet: {self.backend.wallet_name}")

        # Initialize commitment blacklist with configured data directory
        set_blacklist_path(data_dir=self.config.data_dir)

        # Sync wallet
        logger.info("Syncing wallet...")

        # Setup descriptor wallet if needed (one-time operation)
        if isinstance(self.backend, DescriptorWalletBackend):
            if not await self.wallet.is_descriptor_wallet_ready():
                logger.info("Descriptor wallet not set up. Importing descriptors...")
                await self.wallet.setup_descriptor_wallet(rescan=True)
                logger.info("Descriptor wallet setup complete")

            # Use fast descriptor wallet sync
            await self.wallet.sync_with_descriptor_wallet()
        else:
            # Use standard sync (BIP157/158 for neutrino, mempool API, etc.)
            await self.wallet.sync_all()
        await self.wallet.reconstruct_imported_state_safe()

        total_balance = await self.wallet.get_total_balance()
        logger.bind(sensitive=True).info("Wallet synced. Total balance: {:,} sats", total_balance)

        return total_balance

    async def connect(self) -> None:
        """
        Connect to directory servers and start background tasks.

        This should be called after sync_wallet() and any fund validation.
        """
        # Connect to directory servers
        if self._stopped:
            raise RuntimeError("Taker was stopped")
        logger.info("Connecting to directory servers...")
        try:
            connected = await self.directory_client.connect_all()
        finally:
            # stop() may have closed the client before these connections existed.
            if self._stopped:
                await self.directory_client.close_all()
        if self._stopped:
            raise RuntimeError("Taker was stopped")
        connection_result = self.directory_client.last_connection_result

        if connected == 0:
            raise RuntimeError("Failed to connect to any directory server")

        if connection_result.failed:
            logger.warning(
                f"Connected to {connection_result.connected}/{connection_result.total} "
                f"directory servers ({connection_result.failed} unavailable)"
            )
        else:
            logger.info(
                "Connected to {}/{} directory servers",
                connection_result.connected,
                connection_result.total,
            )

        # Mark as running and start background tasks
        self.running = True

        # Start pending transaction monitor
        monitor_task = asyncio.create_task(self._monitor_pending_transactions())
        self._background_tasks.append(monitor_task)

        # Start periodic rescan task (useful for schedule mode)
        rescan_task = asyncio.create_task(self._periodic_rescan())
        self._background_tasks.append(rescan_task)

        # Start periodic directory connection status logging task
        conn_status_task = asyncio.create_task(self._periodic_directory_connection_status())
        self._background_tasks.append(conn_status_task)

    async def start(self) -> None:
        """
        Start the taker: sync wallet and connect to directory servers.

        This is a convenience method that calls sync_wallet() followed by connect().
        For early fund validation, call sync_wallet() first, validate, then call connect().
        """
        await self.sync_wallet()
        await self.connect()

    def release_input_locks(self) -> None:
        """Clean up persisted CoinJoin locks held on this round's taker inputs.

        Failures before local taker signing release immediately. Once local
        signatures may exist, owner-qualified leases are renewed through the
        pending window instead.
        """
        if self._session and self._session.signing_boundary_crossed:
            self._session.retain_input_locks()
            return
        if self._session and self._session.reserved_inputs:
            try:
                self.wallet.release_coinjoin_inputs(
                    self._session.reserved_inputs,
                    owner=self._session.input_lock_owner,
                )
            except Exception as e:
                logger.bind(sensitive=True).debug("Failed to release taker input locks: {}", e)
            else:
                self._session.reserved_inputs = set()

    @property
    def last_failure_reason(self) -> str | None:
        """Reason the most recent ``do_coinjoin`` call failed (or ``None``).

        Forwarded from the per-round :class:`CoinJoinSession` so external
        consumers (e.g. the tumbler runner) can surface why a round did not
        broadcast without reaching into private session state.
        """
        return self._session.last_failure_reason

    @property
    def txid(self) -> str:
        """Txid of the most recently broadcast CoinJoin, or ``""`` if none.

        Forwarded from the per-round :class:`CoinJoinSession` for the same
        reason as ``last_failure_reason``: external consumers (e.g. the
        jmwalletd taker status endpoint) need this after ``do_coinjoin``
        returns without reaching into private session state.
        """
        return self._session.txid

    @property
    def last_used_nicks(self) -> set[str]:
        """Maker nicks in the most recently broadcast CoinJoin."""
        return self._session.last_used_nicks

    @property
    def last_used_maker_keys(self) -> set[str]:
        """Maker nick and bond keys in the most recently broadcast CoinJoin."""
        return self._session.last_used_maker_keys

    @property
    def last_broadcast_policy(self) -> str:
        """Configured policy for the most recent broadcast attempt."""
        return self._session.broadcast_policy

    @property
    def last_broadcast_method(self) -> str:
        """Actual method used for the most recent successful broadcast."""
        return self._session.broadcast_method

    @property
    def last_broadcast_fallback_reason(self) -> str:
        """Stable reason a peer policy fell back to local broadcasting."""
        return self._session.broadcast_fallback_reason

    @property
    def failed_signer_nicks(self) -> set[str]:
        """Maker nicks that failed to provide valid signatures in the current round."""
        return self._session.failed_signer_nicks

    @property
    def minimum_fee_rate_sat_vb(self) -> float | None:
        """Resolved minimum miner fee rate for the current round."""
        return self._session._minimum_fee_rate_sat_vb

    async def _resolve_explicit_input_utxos(
        self,
        input_utxos: list[str],
        mixdepth: int,
        amount: int,
    ) -> list[UTXOInfo]:
        """Resolve and validate a strict set of taker CoinJoin inputs."""
        selected, _locktime_cutoff = await resolve_input_utxos(
            wallet=self.wallet,
            backend=self.backend,
            mixdepth=mixdepth,
            input_utxos=input_utxos,
            allow_fidelity_bonds=False,
        )

        reserved = self.wallet.get_locked_input_outpoints()
        for utxo in selected:
            outpoint = (utxo.txid, utxo.vout)
            if outpoint in reserved:
                msg = f"Input UTXO {utxo.txid}:{utxo.vout} is locked by another in-flight CoinJoin"
                raise ValueError(msg)
            if utxo.confirmations < self.config.taker_utxo_age:
                msg = (
                    f"Input UTXO {utxo.txid}:{utxo.vout} has {utxo.confirmations} "
                    f"confirmation(s); CoinJoin requires at least "
                    f"{self.config.taker_utxo_age} (taker_utxo_age)"
                )
                raise ValueError(msg)

        if amount > 0:
            total = sum(utxo.value for utxo in selected)
            if total < amount:
                msg = (
                    f"Insufficient funds in explicit input UTXOs: have {total:,} sats, "
                    f"need at least {amount:,} sats before fees"
                )
                raise ValueError(msg)
            if not podle_threshold_met(
                selected,
                amount,
                self.config.taker_utxo_age,
                self.config.taker_utxo_amtpercent,
            ):
                min_value = int(amount * self.config.taker_utxo_amtpercent / 100)
                msg = (
                    "No explicit input UTXO is large enough for the PoDLE commitment: "
                    f"need at least {min_value:,} sats "
                    f"({self.config.taker_utxo_amtpercent}% of {amount:,} sats)"
                )
                raise ValueError(msg)

        return selected

    async def check_utxo_eligibility(
        self,
        amount: int,
        mixdepth: int | None,
        input_utxos: list[str] | None = None,
    ) -> str | None:
        """Validate that ``mixdepth`` can fund a CoinJoin of ``amount``.

        Runs the same eligibility filters used later in :meth:`do_coinjoin`
        (confirmations, frozen, fidelity bonds, in-flight locks, the mixdepth-0
        merge restriction and the PoDLE size requirement) *before* any network
        operation, so an ineligible wallet fails fast instead of after a long
        directory/orderbook/bond cycle (issue #528).

        Args:
            amount: Target amount in satoshis (``0`` for sweep).
            mixdepth: Source mixdepth. ``None`` is only meaningful with
                interactive selection (``select_utxos``), where it means "any
                mixdepth" (the source is derived from the selection later);
                otherwise it falls back to mixdepth 0.
            input_utxos: Optional exact ``txid:vout`` set to validate instead
                of automatic or interactive selection.

        Returns:
            ``None`` when a CoinJoin can proceed, otherwise a human-readable
            reason describing why it cannot.
        """
        min_conf = self.config.taker_utxo_age

        if input_utxos is not None:
            if self.config.select_utxos:
                return "Cannot specify both --select-utxos and --input-utxo"
            resolved_mixdepth = mixdepth if mixdepth is not None else 0
            try:
                await self._resolve_explicit_input_utxos(
                    input_utxos,
                    resolved_mixdepth,
                    amount,
                )
            except ValueError as exc:
                return str(exc)
            return None

        # Interactive selection is not bound to auto-selection (the user may
        # pick any confirmed, non-frozen, non-bond UTXO), so only require that
        # *something* is selectable here.
        if self.config.select_utxos:
            mixdepths = (
                [mixdepth] if mixdepth is not None else list(range(self.wallet.mixdepth_count))
            )
            utxos = []
            for md in mixdepths:
                utxos.extend(await self.wallet.get_utxos(md))
            reserved = self.wallet.get_locked_input_outpoints()
            if not selectable_for_interactive(utxos, min_conf, excluded_outpoints=reserved):
                if mixdepth is not None:
                    return classify_utxos(
                        utxos, mixdepth, min_conf, reserved_outpoints=reserved
                    ).no_eligible_reason()
                return (
                    "No selectable UTXOs in any mixdepth (all UTXOs are "
                    "frozen, immature, fidelity bonds, or in use)"
                )
            return None

        if mixdepth is None:
            mixdepth = 0
        utxos = await self.wallet.get_utxos(mixdepth)

        reserved = self.wallet.get_locked_input_outpoints()
        breakdown = classify_utxos(utxos, mixdepth, min_conf, reserved_outpoints=reserved)

        if not breakdown.eligible:
            return breakdown.no_eligible_reason()

        # Sweep spends every eligible UTXO; a non-empty pool is sufficient.
        is_sweep = amount == 0
        if is_sweep:
            return None

        # PoDLE necessary condition: a commitment needs a UTXO worth at least
        # ``taker_utxo_amtpercent`` of the amount. Without one the round always
        # fails at commitment generation, so reject early with a clear message.
        if not podle_threshold_met(
            breakdown.eligible, amount, min_conf, self.config.taker_utxo_amtpercent
        ):
            min_value = int(amount * self.config.taker_utxo_amtpercent / 100)
            return (
                f"No eligible UTXO in mixdepth {mixdepth} is large enough for the "
                f"PoDLE commitment: need at least {min_value:,} sats "
                f"({self.config.taker_utxo_amtpercent}% of {amount:,} sats, "
                f"taker_utxo_amtpercent). Use a larger UTXO or lower the amount."
            )

        # Amount coverage: dry-run the exact selection used later so the verdict
        # matches reality (including the mixdepth-0 merge restriction).
        try:
            self.wallet.select_utxos(
                mixdepth,
                amount,
                min_conf,
                exclude=reserved,
            )
        except ValueError as exc:
            return _append_confirmation_hint(str(exc), min_conf)

        return None

    async def _prepare_requested_input_selection(
        self,
        amount: int,
        mixdepth: int | None,
        input_utxos: list[str] | None,
    ) -> tuple[list[UTXOInfo] | None, list[UTXOInfo] | None, int] | None:
        """Resolve explicit or interactive input requests and run preflight."""
        explicitly_selected: list[UTXOInfo] | None = None
        manually_selected: list[UTXOInfo] | None = None

        if input_utxos is not None:
            if self.config.select_utxos:
                reason = "Cannot specify both --select-utxos and --input-utxo"
                logger.error(reason)
                self._session.last_failure_reason = reason
                self.state = TakerState.FAILED
                return None
            resolved_mixdepth = mixdepth if mixdepth is not None else 0
            try:
                explicitly_selected = await self._resolve_explicit_input_utxos(
                    input_utxos,
                    resolved_mixdepth,
                    amount,
                )
            except ValueError as exc:
                reason = str(exc)
                logger.error(reason)
                self._session.last_failure_reason = reason
                self.state = TakerState.FAILED
                return None
            self._session.strict_input_selection = True
            logger.info(
                f"Using {len(explicitly_selected)} explicit input UTXO(s) "
                f"from mixdepth {resolved_mixdepth}"
            )
        elif self.config.select_utxos:
            logger.info("Launching interactive UTXO selection...")
            manually_selected = await self._maybe_select_utxos_interactively(
                amount=amount,
                mixdepth=mixdepth,
            )
            if not manually_selected:
                return None
            resolved_mixdepth = manually_selected[0].mixdepth
            logger.info(f"Source mixdepth: {resolved_mixdepth} (from selection)")
        else:
            resolved_mixdepth = mixdepth if mixdepth is not None else 0

        if explicitly_selected is None:
            eligibility_reason = await self.check_utxo_eligibility(amount, resolved_mixdepth)
            if eligibility_reason is not None:
                logger.error(eligibility_reason)
                self._session.last_failure_reason = eligibility_reason
                self.state = TakerState.FAILED
                return None

        self.last_source_mixdepth = resolved_mixdepth
        return explicitly_selected, manually_selected, resolved_mixdepth

    def _select_coinjoin_utxos_with_podle(
        self,
        mixdepth: int,
        target_amount: int,
        private_key_getter: Callable[[str], bytes | None],
        excluded_outpoints: set[tuple[str, int]],
    ) -> list[UTXOInfo]:
        """Select funding inputs containing at least one fresh PoDLE UTXO."""
        available = self.wallet.get_all_utxos(
            mixdepth,
            self.config.taker_utxo_age,
            exclude=excluded_outpoints,
        )
        fresh_utxos = self.podle_manager.get_fresh_commitment_utxos(
            wallet_utxos=available,
            cj_amount=self._session.cj_amount,
            private_key_getter=private_key_getter,
            min_confirmations=self.config.taker_utxo_age,
            min_percent=self.config.taker_utxo_amtpercent,
            max_retries=self.config.taker_utxo_retries,
        )
        if not fresh_utxos:
            raise ValueError(
                f"No fresh PoDLE commitments remain on eligible UTXOs in mixdepth {mixdepth}"
            )

        selected = self.wallet.select_utxos(
            mixdepth,
            target_amount,
            self.config.taker_utxo_age,
            exclude=excluded_outpoints,
        )
        fresh_outpoints = {(utxo.txid, utxo.vout) for utxo in fresh_utxos}
        if any((utxo.txid, utxo.vout) in fresh_outpoints for utxo in selected):
            return selected

        # Prefer the largest fresh UTXO so the replacement is least likely to
        # increase the input count. The wallet selector still enforces its own
        # mixdepth and merge policy around the mandatory input.
        selection_error: ValueError | None = None
        for podle_utxo in sorted(
            fresh_utxos,
            key=lambda utxo: (utxo.value, utxo.confirmations),
            reverse=True,
        ):
            try:
                return self.wallet.select_utxos(
                    mixdepth,
                    target_amount,
                    self.config.taker_utxo_age,
                    include_utxos=[podle_utxo],
                    exclude=excluded_outpoints,
                )
            except ValueError as exc:
                selection_error = exc

        if selection_error is not None:
            raise selection_error
        raise ValueError(f"Unable to select a PoDLE-capable UTXO in mixdepth {mixdepth}")

    async def _select_verified_coinjoin_utxos_with_podle(
        self,
        mixdepth: int,
        target_amount: int,
        private_key_getter: Callable[[str], bytes | None],
        excluded_outpoints: set[tuple[str, int]],
    ) -> list[UTXOInfo]:
        """Reselect automatic inputs after range-limited negative chain checks."""
        excluded = set(excluded_outpoints)
        while True:
            selected = self._select_coinjoin_utxos_with_podle(
                mixdepth, target_amount, private_key_getter, excluded
            )
            if await self._session.verify_own_inputs(selected):
                self._session.last_failure_reason = None
                return selected
            newly_rejected = self._session.rejected_input_outpoints - excluded
            if not newly_rejected:
                raise ValueError(self._session.last_failure_reason)
            excluded |= newly_rejected

    async def stop(self, *, close_wallet: bool = True) -> None:
        """Stop the taker and close connections. A stopped taker cannot connect again.

        Args:
            close_wallet: If ``True`` (the default), also close the wallet's
                backend connection. Pass ``False`` when the wallet is shared
                with another component (e.g. a jmwalletd tumbler runner that
                will reuse the same :class:`~jmwallet.wallet.service.WalletService`
                instance across multiple taker phases) to avoid tearing down a
                still-in-use wallet.
        """
        logger.info("Stopping taker...")
        self._stopped = True
        self.running = False

        # Cancel all background tasks
        for task in self._background_tasks:
            task.cancel()

        if self._background_tasks:
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
        self._background_tasks.clear()

        await self.directory_client.close_all()
        if close_wallet:
            await self.wallet.close()
        logger.info("Taker stopped")

    async def _update_offers_with_bond_values(self, offers: list[Offer]) -> None:
        """
        Verify fidelity bonds and calculate their values.

        Uses the backend's ``verify_bonds()`` method for efficient bulk verification
        that works correctly on all backends (Bitcoin Core, neutrino, mempool).

        For each offer with a fidelity bond proof, derives the P2WSH bond address
        from the UTXO public key and locktime, then delegates verification to the
        backend which can batch the lookups optimally.
        """
        for offer in offers:
            offer.fidelity_bond_value = 0

        bonded_offers = [offer for offer in offers if offer.fidelity_bond_data]
        if not bonded_offers:
            return

        try:
            current_block_height = await self.backend.get_block_height()
        except Exception as e:
            logger.warning("Cannot verify fidelity bond certificate expiry")
            logger.bind(sensitive=True).warning("Fidelity bond expiry detail: {}", e)
            return
        if type(current_block_height) is not int or current_block_height < 0:
            logger.warning(
                f"Cannot verify fidelity bond certificate expiry: backend returned "
                f"invalid block height {current_block_height!r}"
            )
            return

        # Deduplicate identical claims while verifying conflicting script claims
        # independently. A claim is the outpoint plus its proof-derived script.
        claim_to_request: dict[tuple[str, int, str], BondVerificationRequest] = {}
        claim_to_offers: dict[tuple[str, int, str], list[Offer]] = {}

        for offer in bonded_offers:
            bond_data = offer.fidelity_bond_data
            assert bond_data is not None

            txid = bond_data["utxo_txid"]
            vout = bond_data["utxo_vout"]
            cert_expiry_height = bond_data.get("cert_expiry")

            if not isinstance(cert_expiry_height, int):
                logger.bind(sensitive=True).debug(
                    "Bond {}:{} missing certificate expiry, skipping", txid, vout
                )
                continue
            if current_block_height > cert_expiry_height:
                logger.debug(
                    f"Bond {txid}:{vout} certificate expired at block "
                    f"{cert_expiry_height} (current block {current_block_height})"
                )
                continue

            locktime = bond_data["locktime"]
            utxo_pub = bond_data.get("utxo_pub")

            if not utxo_pub:
                logger.bind(sensitive=True).debug(
                    "Bond {}:{} missing utxo_pub, skipping", txid, vout
                )
                continue

            try:
                utxo_pub_bytes = bytes.fromhex(utxo_pub) if isinstance(utxo_pub, str) else utxo_pub
                bond_addr = derive_bond_address(utxo_pub_bytes, locktime, self.config.network)
            except Exception as e:
                logger.debug("Failed to derive bond address")
                logger.bind(sensitive=True).debug(
                    "Bond address derivation detail for {}:{}: {}", txid, vout, e
                )
                continue

            request = BondVerificationRequest(
                txid=txid,
                vout=vout,
                utxo_pub=utxo_pub_bytes,
                locktime=locktime,
                address=bond_addr.address,
                scriptpubkey=bond_addr.scriptpubkey.hex(),
            )
            claim_key = (txid, vout, request.scriptpubkey)
            if claim_key in claim_to_request:
                claim_to_offers[claim_key].append(offer)
                continue

            claim_to_request[claim_key] = request
            claim_to_offers[claim_key] = [offer]

        if not claim_to_request:
            return

        logger.info(f"Verifying {len(claim_to_request)} fidelity bonds...")

        # Bulk verify via the backend (batched for efficiency)
        try:
            requests = list(claim_to_request.values())
            results = await self.backend.verify_bonds(requests)
        except Exception as e:
            logger.warning("Bond verification failed")
            logger.bind(sensitive=True).warning("Bond verification detail: {}", e)
            return
        if len(results) != len(requests):
            logger.warning(
                f"Bond verification returned {len(results)} results for {len(requests)} requests"
            )
            return

        current_time = int(time.time())
        claim_values: dict[tuple[str, int, str], int] = {}

        unresolved = sum(1 for result in results if not result.valid and not result.conclusive)
        if unresolved:
            logger.warning(
                f"Could not verify {unresolved} of {len(requests)} fidelity bonds with this "
                f"backend; their makers are treated as bondless for this CoinJoin"
            )

        for request, result in zip(requests, results, strict=True):
            if (result.txid, result.vout) != (request.txid, request.vout):
                logger.warning(
                    f"Bond verification result mismatch: requested "
                    f"{request.txid}:{request.vout}, received {result.txid}:{result.vout}"
                )
                continue
            if not result.valid:
                logger.bind(sensitive=True).debug(
                    "Bond {}:{} invalid: {}", result.txid, result.vout, result.error
                )
                continue

            bond_value = calculate_timelocked_fidelity_bond_value(
                utxo_value=result.value,
                confirmation_time=result.block_time,
                locktime=request.locktime,
                current_time=current_time,
            )

            if bond_value > 0:
                claim_key = (request.txid, request.vout, request.scriptpubkey)
                claim_values[claim_key] = bond_value

        # Update only offers whose certificate and proof data were eligible.
        updated_count = 0
        for claim_key, bond_value in claim_values.items():
            for offer in claim_to_offers[claim_key]:
                offer.fidelity_bond_value = bond_value
                updated_count += 1

        logger.info(f"Updated {updated_count} offers with verified fidelity bond values")

    def _preflight_fee_headroom(self, offers: dict[str, Offer]) -> bool:
        """Fail the round unless ``offers`` fit the fee limits (see ``_fee_headroom_failure``)."""
        failure = self._fee_headroom_failure(offers)
        if failure is None:
            return True
        self._fail_fee_headroom(failure)
        return False

    def _fail_fee_headroom(self, failure: _FeeHeadroomFailure) -> None:
        self._session.last_failure_reason = failure.reason
        if failure.sweep_underfunded:
            logger.error(failure.reason)
        else:
            logger.error("CoinJoin fee headroom is insufficient")
            logger.bind(sensitive=True).error("Fee headroom detail: {}", failure.reason)
        self.state = TakerState.FAILED

    def _affordable_replacements(
        self, candidates: dict[str, Offer], skipped_nicks: set[str]
    ) -> dict[str, Offer] | None:
        """Keep the replacement candidates the approved sweep funding can pay.

        A sweep fixes its CoinJoin amount when the user confirms, so a candidate
        whose fee would make the maker set underfunded is skipped (and added to
        ``skipped_nicks``) instead of failing the round; other candidates can
        still fit. Any other fee headroom failure fails the round and returns None.
        """
        current = {nick: session.offer for nick, session in self._session.maker_sessions.items()}
        accepted: dict[str, Offer] = {}
        for nick, offer in candidates.items():
            failure = self._fee_headroom_failure(current | accepted | {nick: offer})
            if failure is None:
                accepted[nick] = offer
            elif failure.sweep_underfunded:
                skipped_nicks.add(nick)
                logger.info(
                    f"Skipping replacement maker {nick}: its fee does not fit the "
                    "approved sweep funding"
                )
            else:
                self._fail_fee_headroom(failure)
                return None
        return accepted

    def _fee_headroom_failure(self, offers: dict[str, Offer]) -> _FeeHeadroomFailure | None:
        """Bound complete mining fees before exposing a commitment to a maker set.

        Unknown makers can each use just one input. More actual inputs can make
        a rejected set affordable, but cannot invalidate an accepted upper bound.
        Reuse this conservative shape even when an earlier ioauth is available:
        a fresh fill can replace those inputs.
        """
        session = self._session
        if not session.preselected_utxos or not offers:
            reason = "Cannot check CoinJoin fee headroom without taker inputs and makers"
        else:
            minimum_inputs = len(session.preselected_utxos) + len(offers)
            minimum_outputs = 1 + 2 * len(offers)
            minimum_vsize = session.estimate_vsize(minimum_inputs, minimum_outputs)
            maker_contributions = sum(offer.txfee for offer in offers.values())
            if session.is_sweep:
                fee_plan = calculate_cj_fee_plan(
                    offers.values(),
                    session.cj_amount,
                    round_up_cj_fees=self.config.round_up_cj_fees,
                    equalize_cj_fees=self.config.equalize_cj_fees,
                )
                residual = (
                    sum(utxo.value for utxo in session.preselected_utxos)
                    - session.cj_amount
                    - sum(fee_plan.values())
                    - session._sweep_tx_fee_budget
                )
                if residual < 0:
                    return _FeeHeadroomFailure(
                        "Sweep maker fees exceed selected funding before commitment exposure",
                        sweep_underfunded=True,
                    )
                complete_fee = session._sweep_tx_fee_budget + maker_contributions
                if residual > BITCOIN_DUST_THRESHOLD:
                    minimum_vsize = session.estimate_vsize(minimum_inputs, minimum_outputs + 1)
                else:
                    complete_fee += residual
            else:
                # Allocation assumes change even when dust removes that output.
                # Reserve all possible unreturned change and one satoshi of ceil
                # slack. This remains an upper rate bound if more inputs are added.
                complete_fee = (
                    session._estimate_tx_fee(minimum_inputs, minimum_outputs + 1)
                    + maker_contributions
                    + BITCOIN_DUST_THRESHOLD
                    + 1
                )
            cap = self.config.max_fee_rate_sat_vb
            if complete_fee <= cap * minimum_vsize:
                return None
            reason = (
                f"Conservative CoinJoin miner fee rate {complete_fee / minimum_vsize:.2f} sat/vB "
                f"exceeds safety cap {cap:.2f} sat/vB before commitment exposure. "
                "Lower the requested fee rate or maker contributions, or explicitly raise "
                "wallet.max_fee_rate_sat_vb only if you intend to pay this much."
            )
        return _FeeHeadroomFailure(reason)

    def _log_initial_maker_fee_plan(self, fee_plan: dict[str, int]) -> None:
        """Explain the opt-in fee equalization policy before makers are contacted."""
        if not self.config.equalize_cj_fees or not fee_plan:
            return

        target_fee = max(fee_plan.values())
        bumped_count = sum(
            fee_plan[nick]
            > calculate_cj_fee(
                session.offer,
                self._session.cj_amount,
                self.config.round_up_cj_fees,
            )
            for nick, session in self._session.maker_sessions.items()
        )
        logger.warning(
            "Maker fee equalization is enabled; legacy makers that require exact fee "
            "payments may refuse to sign, causing this CoinJoin attempt to fail"
        )
        logger.info(
            f"Initial equalized maker fee: {target_fee:,} sats each; "
            f"{bumped_count}/{len(fee_plan)} maker payments increased"
        )

    def _chosen_makers_selected(
        self, chosen_makers: set[str] | None, selected_offers: dict[str, Offer]
    ) -> bool:
        """Fail the round when not every manually chosen maker could be selected."""
        if chosen_makers is None:
            return True
        missing = chosen_makers - selected_offers.keys()
        if not missing:
            return True
        return self._fail_chosen_makers(self.orderbook_manager.describe_unavailable_makers(missing))

    def _chosen_makers_listed(
        self,
        chosen_makers: set[str] | None,
        offers: list[Offer],
        required_features: set[str] | None,
    ) -> bool:
        """Fail early, naming the nicks, when a chosen maker cannot be in this round.

        Runs before the orderbook-wide early exits, which only report counts.
        """
        if chosen_makers is None:
            return True
        offers_by_nick: dict[str, list[Offer]] = {}
        for offer in offers:
            offers_by_nick.setdefault(offer.counterparty, []).append(offer)
        details: dict[str, str] = {}
        for nick in sorted(chosen_makers):
            nick_offers = offers_by_nick.get(nick, [])
            if nick in self.orderbook_manager.own_wallet_nicks:
                details[nick] = "is one of this wallet's own nicks"
            elif not nick_offers:
                details[nick] = "has no offer in the current orderbook"
            elif (
                required_features
                and FEATURE_NEUTRINO_COMPAT in required_features
                and all(
                    o.features
                    and not o.features.get(FEATURE_NEUTRINO_COMPAT)
                    and not o.neutrino_compat
                    for o in nick_offers
                )
            ):
                details[nick] = "does not support neutrino_compat, which this backend requires"
        if not details:
            return True
        return self._fail_chosen_makers(details)

    def _fail_chosen_makers(self, details: dict[str, str]) -> bool:
        """Log why each chosen maker cannot be used and fail the round."""
        reason = f"{len(details)} chosen maker(s) cannot be used"
        logger.error(reason)
        for nick, why in details.items():
            if nick in self.orderbook_manager.own_wallet_nicks:
                logger.error(f"A chosen maker {why}")
                logger.bind(sensitive=True).error(f"Chosen maker {nick} {why}")
            else:
                logger.error(f"Chosen maker {nick} {why}")
        self._session.last_failure_reason = reason
        self.state = TakerState.FAILED
        return False

    async def do_coinjoin(
        self,
        amount: int,
        destination: str,
        mixdepth: int | None = None,
        counterparty_count: int | None = None,
        exclude_nicks: set[str] | None = None,
        input_utxos: list[str] | None = None,
        penalized_maker_keys: set[str] | None = None,
        chosen_makers: set[str] | None = None,
    ) -> str | None:
        """Run one CoinJoin with fresh, non-reusable per-round state."""
        if self._round_lock.locked():
            logger.error("A CoinJoin round is already active on this Taker instance")
            return None

        async with self._round_lock:
            session = CoinJoinSession()
            session.attach(self)
            self._session = session
            self.state = TakerState.IDLE
            return await self._do_coinjoin(
                amount=amount,
                destination=destination,
                mixdepth=mixdepth,
                counterparty_count=counterparty_count,
                exclude_nicks=exclude_nicks,
                penalized_maker_keys=penalized_maker_keys,
                input_utxos=input_utxos,
                chosen_makers=chosen_makers,
            )

    async def _do_coinjoin(
        self,
        amount: int,
        destination: str,
        mixdepth: int | None = None,
        counterparty_count: int | None = None,
        exclude_nicks: set[str] | None = None,
        input_utxos: list[str] | None = None,
        penalized_maker_keys: set[str] | None = None,
        chosen_makers: set[str] | None = None,
    ) -> str | None:
        """
        Execute a single CoinJoin transaction.

        Args:
            amount: Amount in satoshis (0 for sweep)
            destination: Destination address ("INTERNAL" for next mixdepth)
            mixdepth: Source mixdepth. ``None`` means: derive it from the
                interactive UTXO selection when ``select_utxos`` is enabled
                (the first selected UTXO pins the mixdepth), otherwise fall
                back to mixdepth 0.
            counterparty_count: Number of makers (default from config)
            exclude_nicks: Additional maker nicks to exclude from selection
                (on top of ``orderbook_manager.ignored_makers`` and
                ``own_wallet_nicks``).
            input_utxos: Optional exact ``txid:vout`` input set. Explicit
                inputs are never expanded with other wallet UTXOs.
            penalized_maker_keys: Recent maker nick and bond identity keys to
                probabilistically penalize without excluding them. The tumbler
                uses this for one-phase counterparty diversity.
            chosen_makers: Maker nicks picked by the user. Exactly these makers
                are asked to join, the counterparty count becomes their number,
                and failed makers are never replaced with other makers.

        Returns:
            Transaction ID if successful, None otherwise
        """
        try:
            # Reset per-call state so callers reading ``last_used_nicks`` after
            # a failure don't pick up nicks from a previous successful round.
            self._session.last_used_nicks = set()
            self._session.last_used_maker_keys = set()
            # When the caller does not pin a counterparty count, fall back to
            # the configured value (which may itself be ``None`` to request a
            # random draw from the upstream-aligned [8, 10] range).
            self._session.last_failure_reason = None

            # Re-read maker nick state on every coinjoin attempt.  The maker
            # may have been started *after* this Taker was constructed (common
            # in tumbler runs), so the nick read at __init__ time would be
            # stale.  Refreshing here ensures the hard exclusion is always
            # current regardless of startup order.
            current_maker_nick = read_nick_state(self.config.data_dir, "maker")
            if current_maker_nick:
                if current_maker_nick not in self.orderbook_manager.own_wallet_nicks:
                    logger.bind(sensitive=True).info(
                        f"Self-CoinJoin protection: adding maker nick {current_maker_nick} "
                        "to exclusion set (detected after taker init)"
                    )
                self.orderbook_manager.own_wallet_nicks.add(current_maker_nick)

            requested = (
                counterparty_count
                if counterparty_count is not None
                else self.config.counterparty_count
            )
            n_makers = resolve_counterparty_count(requested)
            if chosen_makers is not None:
                n_makers = len(chosen_makers)
                if n_makers < self.config.minimum_makers:
                    reason = (
                        f"Chose {n_makers} maker(s), but at least "
                        f"{self.config.minimum_makers} are required (minimum_makers)"
                    )
                    logger.error(reason)
                    self._session.last_failure_reason = reason
                    self.state = TakerState.FAILED
                    return None
            self._session.maker_target_count = n_makers

            # Resolve explicit or interactive input requests before orderbook
            # and bond work, then fail fast if the requested source cannot fund
            # a CoinJoin.
            requested_inputs = await self._prepare_requested_input_selection(
                amount,
                mixdepth,
                input_utxos,
            )
            if requested_inputs is None:
                return None
            explicitly_selected_utxos, manually_selected_utxos, mixdepth = requested_inputs

            # Determine destination address
            destination_is_internal = destination == "INTERNAL"
            if destination_is_internal:
                dest_mixdepth = (mixdepth + 1) % self.wallet.mixdepth_count
                # Use internal chain (/1) for CoinJoin outputs, not external (/0)
                # This matches the reference implementation behavior where all JM-generated
                # addresses (CJ outputs and change) use the internal branch
                destination = self.wallet.get_new_internal_address(dest_mixdepth)
                logger.bind(sensitive=True).info("Using internal address: {}", destination)
            else:
                # Warn when the user-supplied destination does not match the
                # wallet's native script type (#113).
                warn_if_destination_script_mismatch(destination)
                try:
                    destination_script = address_to_scriptpubkey_for_network(
                        destination,
                        (self.config.bitcoin_network or self.config.network).value,
                    )
                except ValueError as e:
                    logger.error("CoinJoin destination address is not valid for the network")
                    logger.bind(sensitive=True).error("Destination address error: {}", e)
                    self._session.last_failure_reason = (
                        "Destination address is not valid for the configured Bitcoin network"
                    )
                    self.state = TakerState.FAILED
                    return None
                self._session.destination_extra_vsize = output_script_extra_vsize(
                    destination_script
                )

            # Resolve fee rate early (before any fee estimation calls)
            try:
                await self._session._resolve_fee_rate()
            except ValueError as e:
                logger.error("Unable to resolve CoinJoin fee rate")
                logger.bind(sensitive=True).error("CoinJoin fee rate error: {}", e)
                self._session.last_failure_reason = str(e)
                self.state = TakerState.FAILED
                return None

            # Track if this is a sweep (no change) transaction
            self._session.is_sweep = amount == 0

            # UTXO selection (interactive or automatic) is done before fetching
            # the orderbook to avoid wasting the user's time on a doomed round.
            # Now fetch orderbook after UTXO selection is done
            self.state = TakerState.FETCHING_ORDERBOOK
            logger.debug("Fetching orderbook...")
            offers = await self.directory_client.fetch_orderbook(
                max_wait=self.config.order_wait_time,
                min_wait=self.config.orderbook_min_wait,
                quiet_period=self.config.orderbook_quiet_period,
            )

            # Determine required features for maker selection.
            # Neutrino takers require makers that support extended UTXO metadata
            # (scriptPubKey + blockheight) via the neutrino_compat feature.
            required_features: set[str] | None = None
            if self.backend.requires_neutrino_metadata():
                required_features = {FEATURE_NEUTRINO_COMPAT}

            if not self._chosen_makers_listed(chosen_makers, offers, required_features):
                return None

            # Early compatibility pre-check for neutrino takers: count how many offers
            # are from makers known to support neutrino_compat (via peerlist_features or
            # the deprecated !neutrino flag). This lets us fail fast before the expensive
            # fidelity bond verification, which can take 20+ minutes on neutrino backends.
            #
            # Feature detection comes from two sources:
            # 1. peerlist_features: directories that support it report per-peer features
            # 2. !neutrino flag in offers (deprecated but still parsed)
            #
            # Offers with empty features dicts (unknown status) are NOT rejected here --
            # they pass through and will be verified during _phase_auth(). Only offers
            # where we KNOW the maker lacks the feature are filtered out.
            if required_features:
                known_compatible = sum(
                    1
                    for o in offers
                    if o.features.get(FEATURE_NEUTRINO_COMPAT) or o.neutrino_compat
                )
                known_incompatible = sum(
                    1
                    for o in offers
                    if o.features
                    and not o.features.get(FEATURE_NEUTRINO_COMPAT)
                    and not o.neutrino_compat
                )
                unknown = len(offers) - known_compatible - known_incompatible
                logger.bind(sensitive=True).info(
                    f"Neutrino compatibility pre-check: {known_compatible} compatible, "
                    f"{known_incompatible} incompatible, {unknown} unknown "
                    f"(from {len(offers)} total offers)"
                )

                # If even the most optimistic count (compatible + unknown) can't meet
                # the requirement, fail immediately before bond verification.
                if known_compatible + unknown < n_makers:
                    reason = (
                        f"Not enough potentially compatible makers for neutrino taker: "
                        f"need {n_makers}, but only {known_compatible} known compatible + "
                        f"{unknown} unknown = {known_compatible + unknown} possible. "
                        f"{known_incompatible} offers filtered as incompatible (no "
                        f"neutrino_compat). Bond verification skipped."
                    )
                    logger.error(reason)
                    self._session.last_failure_reason = reason
                    self.state = TakerState.FAILED
                    return None

                if known_compatible < n_makers and unknown > 0:
                    logger.warning(
                        f"Only {known_compatible} offers confirmed neutrino_compat, "
                        f"need {n_makers}. {unknown} offers have unknown feature status "
                        f"and will be checked during handshake. Not all directory servers "
                        f"support peerlist_features."
                    )

            # Verify and calculate fidelity bond values. Offers known to lack a
            # required feature are never selected, so skip their bond lookups.
            bond_offers = offers
            if required_features:
                bond_offers = [
                    o
                    for o in offers
                    if not o.features
                    or o.features.get(FEATURE_NEUTRINO_COMPAT)
                    or o.neutrino_compat
                ]
            await self._update_offers_with_bond_values(bond_offers)

            self.orderbook_manager.update_offers(offers)

            if len(offers) < n_makers:
                reason = f"Not enough offers: need {n_makers}, found {len(offers)}"
                logger.error(reason)
                self._session.last_failure_reason = reason
                self.state = TakerState.FAILED
                return None

            if required_features:
                logger.info(
                    "Neutrino backend: requiring neutrino_compat in offer filtering, "
                    "will also negotiate during handshake"
                )

            self.state = TakerState.SELECTING_MAKERS

            def get_private_key(addr: str) -> bytes | None:
                key = self.wallet.get_key_for_address(addr)
                if key is None:
                    return None
                return key.get_private_key_bytes()

            if self._session.is_sweep:
                # SWEEP MODE: Select ALL UTXOs and calculate exact cj_amount for zero change
                logger.info("Sweep mode: selecting UTXOs from mixdepth")

                # Use explicitly or manually selected UTXOs when available;
                # otherwise get all eligible UTXOs from the mixdepth.
                if explicitly_selected_utxos is not None:
                    self._session.preselected_utxos = explicitly_selected_utxos
                    logger.bind(sensitive=True).info(
                        f"Sweep using exactly {len(explicitly_selected_utxos)} explicit "
                        "input UTXO(s)"
                    )
                elif manually_selected_utxos:
                    self._session.preselected_utxos = manually_selected_utxos
                    logger.bind(sensitive=True).info(
                        f"Sweep using {len(manually_selected_utxos)} manually selected UTXOs "
                        f"(--select-utxos was used)"
                    )
                else:
                    # Get ALL UTXOs from the mixdepth (default sweep behavior)
                    locked_inputs = self.wallet.get_locked_input_outpoints()
                    self._session.preselected_utxos = self.wallet.get_all_utxos(
                        mixdepth,
                        self.config.taker_utxo_age,
                        exclude=locked_inputs,
                    )
                    logger.info(
                        f"Sweep using all {len(self._session.preselected_utxos)} UTXOs "
                        f"from mixdepth (no --select-utxos)"
                    )

                if explicitly_selected_utxos is None and not manually_selected_utxos:
                    if not await self._session.verify_own_inputs(self._session.preselected_utxos):
                        if not self._session.rejected_input_outpoints:
                            self.state = TakerState.FAILED
                            return None
                        self._session.preselected_utxos = [
                            u
                            for u in self._session.preselected_utxos
                            if (u.txid, u.vout) not in self._session.rejected_input_outpoints
                        ]
                        self._session.last_failure_reason = None

                if not self._session.preselected_utxos:
                    reason = f"No eligible UTXOs in mixdepth {mixdepth}"
                    logger.error(reason)
                    self._session.last_failure_reason = reason
                    self.state = TakerState.FAILED
                    return None

                total_input_value = sum(u.value for u in self._session.preselected_utxos)
                logger.bind(sensitive=True).info(
                    f"Sweep: {len(self._session.preselected_utxos)} UTXOs, "
                    f"total value: {total_input_value:,} sats"
                )

                # Budget for the normal case before maker inputs are known.
                # Larger transactions may achieve a lower target rate; the
                # finalized shape must still pass fee tolerance and floor checks.
                estimated_inputs, estimated_outputs = _estimate_initial_tx_shape(
                    len(self._session.preselected_utxos),
                    n_makers,
                    is_sweep=True,
                    max_maker_utxos=self.config.max_maker_utxos,
                )
                # For sweeps, use base rate for deterministic budget calculation.
                # The cj_amount is calculated based on this budget, so it must match
                # exactly at build time. Using randomized rate would cause residual fees.
                estimated_tx_fee = self._session._estimate_tx_fee(
                    estimated_inputs, estimated_outputs, use_base_rate=True
                )

                # Store the tx fee budget for use at build time.
                # This is critical: the cj_amount is calculated based on this budget,
                # so we MUST use this same value at build time to avoid residual fees.
                self._session._sweep_tx_fee_budget = estimated_tx_fee

                if self.config.select_makers:
                    chosen_makers = self._select_makers_interactively(
                        cj_amount=total_input_value - estimated_tx_fee,
                        n=n_makers,
                        required_features=required_features,
                        is_sweep=True,
                    )
                    if chosen_makers is None:
                        return None

                # Use sweep order selection - this calculates exact cj_amount for zero change
                selected_offers, self._session.cj_amount, total_fee = (
                    self.orderbook_manager.select_makers_for_sweep(
                        total_input_value=total_input_value,
                        my_txfee=estimated_tx_fee,
                        n=n_makers,
                        required_features=required_features,
                        exclude_nicks=exclude_nicks,
                        penalized_maker_keys=penalized_maker_keys,
                        only_nicks=chosen_makers,
                    )
                )

                if not self._chosen_makers_selected(chosen_makers, selected_offers):
                    return None
                if len(selected_offers) < self.config.minimum_makers:
                    reason = f"Not enough makers for sweep: {len(selected_offers)}"
                    logger.error(reason)
                    self._session.last_failure_reason = reason
                    self.state = TakerState.FAILED
                    return None

                logger.bind(sensitive=True).info(
                    f"Sweep: cj_amount={self._session.cj_amount:,} sats calculated for zero change"
                )
            else:
                # NORMAL MODE: Select minimum UTXOs needed
                self._session.cj_amount = amount
                logger.bind(sensitive=True).info(
                    "Selecting {} makers for {:,} sats...", n_makers, self._session.cj_amount
                )

                if self.config.select_makers:
                    chosen_makers = self._select_makers_interactively(
                        cj_amount=self._session.cj_amount,
                        n=n_makers,
                        required_features=required_features,
                    )
                    if chosen_makers is None:
                        return None

                selected_offers, total_fee = self.orderbook_manager.select_makers(
                    cj_amount=self._session.cj_amount,
                    n=n_makers,
                    required_features=required_features,
                    exclude_nicks=exclude_nicks,
                    penalized_maker_keys=penalized_maker_keys,
                    only_nicks=chosen_makers,
                )

                if not self._chosen_makers_selected(chosen_makers, selected_offers):
                    return None
                if len(selected_offers) < self.config.minimum_makers:
                    reason = f"Not enough makers selected: {len(selected_offers)}"
                    logger.error(reason)
                    self._session.last_failure_reason = reason
                    self.state = TakerState.FAILED
                    return None

                # Pre-select UTXOs for CoinJoin, then generate PoDLE from one of them
                # This ensures the PoDLE UTXO is one we'll actually use in the transaction
                logger.info("Selecting UTXOs and generating PoDLE commitment...")

                # Use explicitly or manually selected UTXOs if available.
                if explicitly_selected_utxos is not None:
                    self._session.preselected_utxos = explicitly_selected_utxos
                    logger.bind(sensitive=True).info(
                        f"Using exactly {len(explicitly_selected_utxos)} explicit input UTXO(s) "
                        f"(total: {sum(u.value for u in explicitly_selected_utxos):,} sats)"
                    )
                elif manually_selected_utxos:
                    self._session.preselected_utxos = manually_selected_utxos
                    logger.bind(sensitive=True).info(
                        f"Using {len(manually_selected_utxos)} manually selected UTXOs "
                        f"(total: {sum(u.value for u in manually_selected_utxos):,} sats)"
                    )
                else:
                    # Estimate required amount (conservative estimate for UTXO pre-selection)
                    # We'll refine this in _phase_build_tx once we have exact maker UTXOs
                    estimated_inputs = 2 + len(selected_offers) * 2  # Rough estimate
                    estimated_outputs = 2 + len(selected_offers) * 2
                    estimated_tx_fee = self._session._estimate_tx_fee(
                        estimated_inputs, estimated_outputs
                    )
                    estimated_required = self._session.cj_amount + total_fee + estimated_tx_fee

                    # Pre-select UTXOs for the CoinJoin, skipping any inputs
                    # locked by another in-flight round (this or another process
                    # on the same wallet) so we don't build a conflicting tx.
                    locked_inputs = self.wallet.get_locked_input_outpoints()
                    try:
                        self._session.preselected_utxos = (
                            await self._select_verified_coinjoin_utxos_with_podle(
                                mixdepth,
                                estimated_required,
                                get_private_key,
                                locked_inputs,
                            )
                        )
                        preselected = self._session.preselected_utxos
                        logger.bind(sensitive=True).info(
                            f"Pre-selected {len(preselected)} UTXOs for CoinJoin "
                            f"(total: {sum(u.value for u in preselected):,} sats)"
                        )
                    except ValueError as e:
                        reason = _append_confirmation_hint(str(e), self.config.taker_utxo_age)
                        logger.error("Unable to pre-select CoinJoin inputs")
                        logger.bind(sensitive=True).error(
                            "CoinJoin input selection detail: {}", reason
                        )
                        self._session.last_failure_reason = reason
                        self.state = TakerState.FAILED
                        return None

            # Last local checkpoint before any input data reaches makers:
            # whatever path chose the inputs (explicit, interactive, automatic,
            # sweep, HTTP), a fidelity bond must never be among them. The
            # signer guard in ``_sign_our_inputs`` would also catch it, but
            # only after makers have seen the inputs, outputs and PoDLE.
            bond_inputs = fidelity_bond_inputs(self._session.preselected_utxos)
            if bond_inputs:
                reason = (
                    f"{len(bond_inputs)} selected input(s) are fidelity bonds, which "
                    f"cannot be used in CoinJoins (redeem with jm-wallet send --select-utxos)"
                )
                logger.error(reason)
                logger.bind(sensitive=True).error(
                    "Fidelity bond inputs rejected: {}",
                    ", ".join(u.outpoint for u in bond_inputs),
                )
                self._session.last_failure_reason = reason
                self.state = TakerState.FAILED
                return None

            # "Block first, then continue": persist a lock on our chosen inputs
            # before negotiating with makers, so a concurrent round on the same
            # wallet cannot pick the same UTXO and produce a conflicting
            # transaction. The lock auto-expires (and is released on failure),
            # so a crash never blocks these funds permanently.
            to_reserve = {(u.txid, u.vout) for u in self._session.preselected_utxos}
            if not self.wallet.reserve_coinjoin_inputs(
                to_reserve,
                ttl=self._session.input_lock_ttl_sec(),
                owner=self._session.input_lock_owner,
            ):
                reason = (
                    "Selected UTXOs are locked by another in-flight CoinJoin on "
                    "this wallet (avoid running concurrent rounds on one wallet)."
                )
                logger.error(reason)
                self._session.last_failure_reason = reason
                self.state = TakerState.FAILED
                return None
            self._session.reserved_inputs |= to_reserve

            # Initialize maker sessions - neutrino_compat will be detected during handshake
            # when we receive the !pubkey response with features field
            self._session.maker_sessions = {
                nick: MakerSession(nick=nick, offer=offer, supports_neutrino_compat=False)
                for nick, offer in selected_offers.items()
            }
            initial_fee_plan = self._session.maker_fee_plan()
            total_fee = sum(initial_fee_plan.values())

            logger.bind(sensitive=True).info(
                f"Selected {len(self._session.maker_sessions)} makers, "
                f"total fee: {total_fee:,} sats"
            )
            self._log_initial_maker_fee_plan(initial_fee_plan)

            if not self._preflight_fee_headroom(selected_offers):
                return None

            # Log the same estimate used by the transaction calculations. Sweep
            # amounts commit to the deterministic budget before !fill, while
            # normal CoinJoins use the session's randomized fee rate.
            (
                estimated_inputs,
                estimated_outputs,
                estimated_tx_fee,
                estimated_fee_rate,
            ) = _initial_fee_confirmation_values(
                self._session,
                len(self._session.preselected_utxos),
                n_makers,
                self.config.max_maker_utxos,
            )
            logger.bind(sensitive=True).info(
                f"Estimated transaction (mining) fee: {estimated_tx_fee:,} sats "
                f"(~{estimated_fee_rate:.2f} sat/vB for ~{estimated_inputs} inputs, "
                f"{estimated_outputs} outputs)"
            )

            # Prompt for confirmation after maker selection
            if hasattr(self, "confirmation_callback") and self.confirmation_callback:
                try:
                    # Build maker details for confirmation
                    maker_details = []
                    for nick, session in self._session.maker_sessions.items():
                        fee = initial_fee_plan[nick]
                        advertised_fee = calculate_cj_fee(
                            session.offer,
                            self._session.cj_amount,
                            False,
                        )
                        bond_value = session.offer.fidelity_bond_value
                        # Get maker's location from any connected directory
                        location = None
                        for client in self.directory_client.clients.values():
                            location = client._active_peers.get(nick)
                            if location and location != "NOT-SERVING-ONION":
                                break
                        maker_details.append(
                            {
                                "nick": nick,
                                "fee": fee,
                                "advertised_fee": advertised_fee,
                                "bond_value": bond_value,
                                "location": location,
                            }
                        )

                    confirmation_timeout = float(self.config.initial_confirmation_timeout_sec)
                    confirmed = await self._request_confirmation(
                        timeout=confirmation_timeout if confirmation_timeout > 0 else None,
                        maker_details=maker_details,
                        cj_amount=self._session.cj_amount,
                        total_fee=total_fee + estimated_tx_fee,
                        destination=destination,
                        mining_fee=estimated_tx_fee,
                        fee_rate=estimated_fee_rate,
                        stage="initial",
                    )
                    if not confirmed:
                        logger.info("CoinJoin cancelled by user")
                        self.state = TakerState.CANCELLED
                        return None
                except TimeoutError:
                    reason = (
                        "Initial CoinJoin confirmation expired after "
                        f"{self.config.initial_confirmation_timeout_sec} seconds; "
                        "start a fresh CoinJoin to fetch current offers."
                    )
                    logger.warning(reason)
                    self._session.last_failure_reason = reason
                    self.state = TakerState.CANCELLED
                    return None
                except Exception as e:
                    logger.error("CoinJoin confirmation failed")
                    logger.bind(sensitive=True).error("CoinJoin confirmation error detail: {}", e)
                    self.state = TakerState.FAILED
                    return None

            # Generate PoDLE from pre-selected UTXOs only
            # This ensures the commitment is from a UTXO that will be in the transaction
            if not await self._session.verify_own_inputs(self._session.preselected_utxos):
                self.state = TakerState.FAILED
                return None
            self._session.podle_commitment = self.podle_manager.generate_fresh_commitment(
                wallet_utxos=self._session.preselected_utxos,  # Only from pre-selected UTXOs!
                cj_amount=self._session.cj_amount,
                private_key_getter=get_private_key,
                min_confirmations=self.config.taker_utxo_age,
                min_percent=self.config.taker_utxo_amtpercent,
                max_retries=self.config.taker_utxo_retries,
            )

            if not self._session.podle_commitment:
                reason = "Failed to generate PoDLE commitment"
                logger.error(reason)
                self._session.last_failure_reason = reason
                self.state = TakerState.FAILED
                return None
            self._activate_coinjoin_log_context()

            # Replacements would bring in makers the user did not choose.
            max_replacement_attempts = (
                0 if chosen_makers is not None else self.config.max_maker_replacement_attempts
            )
            if not await self._run_fill_with_replacements(
                destination=destination,
                selected_offers=selected_offers,
                required_features=required_features,
                mixdepth=mixdepth,
                get_private_key=get_private_key,
                max_replacement_attempts=max_replacement_attempts,
                penalized_maker_keys=penalized_maker_keys,
            ):
                return None

            if not await self._run_auth_with_replacements(
                required_features=required_features,
                get_private_key=get_private_key,
                max_replacement_attempts=max_replacement_attempts,
                penalized_maker_keys=penalized_maker_keys,
            ):
                return None

            # Phase 3: Build transaction
            self.state = TakerState.BUILDING_TX
            logger.debug("Phase 3: Building transaction...")

            tx_success = await self._session._phase_build_tx(
                destination=destination,
                mixdepth=mixdepth,
                destination_is_internal=destination_is_internal,
            )
            if not tx_success:
                for nick in self._session.conflicting_input_nicks:
                    self.orderbook_manager.add_ignored_maker(nick)
                logger.error("Transaction build failed")
                self.state = TakerState.FAILED
                return None

            # Phase 4: Collect signatures
            self.state = TakerState.COLLECTING_SIGNATURES
            logger.debug("Phase 4: Collecting signatures...")

            sig_success = await self._session._phase_collect_signatures()
            if not sig_success:
                if self.config.equalize_cj_fees and (
                    self._session.failed_signer_nicks or self._session.declined_signer_nicks
                ):
                    logger.warning(
                        "An equalized-fee CoinJoin was rejected or left unsigned; a legacy "
                        "maker that requires its exact advertised fee may be incompatible. "
                        "Start a new CoinJoin round to select replacements."
                    )
                    incompatible_nicks = (
                        self._session.failed_signer_nicks | self._session.declined_signer_nicks
                    )
                    logger.bind(sensitive=True).warning(
                        "Possible equalized-fee incompatible makers: {}",
                        ", ".join(sorted(incompatible_nicks)),
                    )
                for nick in self._session.failed_signer_nicks:
                    self.orderbook_manager.add_ignored_maker(
                        nick, persist=nick not in self._session.silent_signer_nicks
                    )
                logger.error("Signature collection failed")
                self.state = TakerState.FAILED
                return None

            return await self._finalize_and_broadcast(destination)

        except Exception as e:
            logger.error("CoinJoin failed")
            logger.bind(sensitive=True).error("CoinJoin failure detail: {}", e)
            # Fire-and-forget notification for failed CoinJoin
            phase = self.state.value if hasattr(self, "state") else ""
            amount = self._session.cj_amount
            spawn_task(
                get_notifier().notify_coinjoin_failed(
                    str(e), phase, amount, self._current_coinjoin_id()
                )
            )
            self.state = TakerState.FAILED
            if isinstance(e, CommitmentHistoryError):
                self._session.last_failure_reason = str(e)
                raise
            return None
        finally:
            # Before local taker signing, failure cannot produce a transaction
            # that spends our inputs, so locks can be released. At or after the
            # signing boundary, renew through the pending window because
            # cancellation, confirmation decline, or a failed broadcast can
            # leave a usable transaction.
            if self.state != TakerState.COMPLETE:
                self.release_input_locks()
            self._clear_coinjoin_log_context()

    def _select_makers_interactively(
        self,
        cj_amount: int,
        n: int,
        required_features: set[str] | None,
        is_sweep: bool = False,
    ) -> set[str] | None:
        """Let the user pick the makers (``--select-makers``).

        Returns the picked nicks, which the round then uses like ``--maker``,
        or ``None`` when the round cannot go on (state set to FAILED or
        CANCELLED).

        For a sweep, ``cj_amount`` is the most the inputs allow and makers are
        listed for it, so a maker whose maxsize is just below it is not shown.
        The real amount is lower by the picked makers' fees; when a picked
        maker does not accept it, the picker reopens with the reason.
        """
        from taker.maker_selector import select_makers_interactive

        choices = self.orderbook_manager.selectable_makers(cj_amount, required_features)
        if len(choices) < n:
            reason = (
                f"Not enough makers to choose from: need {n}, {len(choices)} can join this CoinJoin"
            )
            logger.error(reason)
            self._session.last_failure_reason = reason
            self.state = TakerState.FAILED
            return None

        logger.info(f"Launching interactive maker selector ({len(choices)} makers, need {n})...")

        def fee_total(makers: list[MakerChoice]) -> int:
            return self.orderbook_manager.selection_fee(makers, cj_amount)

        picked: list[str] = []
        notice = ""
        while True:
            try:
                picked = select_makers_interactive(
                    choices,
                    n,
                    cj_amount,
                    is_sweep=is_sweep,
                    selected=picked,
                    notice=notice,
                    fee_total=fee_total,
                )
            except RuntimeError as e:
                reason = str(e)
                logger.error(reason)
                self._session.last_failure_reason = reason
                self.state = TakerState.FAILED
                return None

            if not picked:
                logger.info("Maker selection cancelled by user")
                self.state = TakerState.CANCELLED
                return None

            problem = (
                self.orderbook_manager.sweep_selection_problem(
                    [c for c in choices if c.nick in picked], cj_amount, required_features
                )
                if is_sweep
                else None
            )
            if problem is None:
                break
            logger.warning("The picked makers cannot join this sweep, reopening the maker picker")
            logger.bind(sensitive=True).warning(problem)
            notice = problem

        logger.info(f"Manually selected makers: {', '.join(picked)}")
        return set(picked)

    async def _maybe_select_utxos_interactively(
        self, amount: int, mixdepth: int | None
    ) -> list[UTXOInfo] | None:
        """Run the interactive UTXO selector across the whole wallet.

        All mixdepths are displayed for a full-wallet overview. When
        ``mixdepth`` is ``None`` the user may select from any mixdepth (the
        TUI pins the source mixdepth to the first selected UTXO); when set,
        only that mixdepth is selectable and the rest is context.
        """
        if not self.config.select_utxos:
            logger.debug("Interactive UTXO selection not requested (--select-utxos not set)")
            return None

        from jmwallet.utxo_selector import select_utxos_interactive

        try:
            # Get ALL UTXOs (all mixdepths, including frozen/immature ones)
            # for display in the interactive selector. Ineligible UTXOs are
            # shown but rendered as unselectable ([-]) so the user sees the
            # full picture of their wallet.
            min_age = self.config.taker_utxo_age
            available_utxos: list[UTXOInfo] = []
            for md in range(self.wallet.mixdepth_count):
                available_utxos.extend(await self.wallet.get_utxos(md))
            if not available_utxos:
                reason = "No UTXOs in wallet"
                logger.error(reason)
                self._session.last_failure_reason = reason
                self.state = TakerState.FAILED
                return None

            # Check that at least some UTXOs are selectable (confirmed
            # enough, not frozen, not a fidelity bond, and in the pinned
            # mixdepth if any).
            candidates = (
                available_utxos
                if mixdepth is None
                else [u for u in available_utxos if u.mixdepth == mixdepth]
            )
            locked_inputs = self.wallet.get_locked_input_outpoints()
            if not selectable_for_interactive(
                candidates, min_age, excluded_outpoints=locked_inputs
            ):
                where = "wallet" if mixdepth is None else f"mixdepth {mixdepth}"
                reason = (
                    f"No eligible UTXOs in {where} "
                    f"(all {len(candidates)} UTXOs are frozen, immature, "
                    f"fidelity bonds, or in use)"
                )
                logger.error(reason)
                self._session.last_failure_reason = reason
                self.state = TakerState.FAILED
                return None

            # Populate only unlabeled non-bond UTXOs from wallet internals.
            # Preserve BIP-329 user labels and fidelity-bond labels.
            for utxo in available_utxos:
                if utxo.label is None and not utxo.is_fidelity_bond:
                    utxo.label = self.wallet.get_utxo_label_from_wallet(utxo.address)

            logger.bind(sensitive=True).info(
                f"Launching interactive UTXO selector ({len(available_utxos)} available, "
                f"target amount: {amount} sats, sweep: {amount == 0})..."
            )
            # Bonds (expired or not) are shown but never selectable: a bond
            # input would be disclosed to makers and then refused at signing.
            manually_selected_utxos = select_utxos_interactive(
                available_utxos,
                amount,
                allowed_mixdepth=mixdepth,
                min_confirmations=min_age,
                excluded_outpoints=locked_inputs,
                allow_fidelity_bonds=False,
            )

            if not manually_selected_utxos:
                logger.info("UTXO selection cancelled by user")
                self.state = TakerState.CANCELLED
                return None

            total_selected = sum(u.value for u in manually_selected_utxos)
            logger.bind(sensitive=True).info(
                f"Manually selected {len(manually_selected_utxos)} UTXOs "
                f"(total: {total_selected:,} sats)"
            )

            # Validate selected UTXOs have sufficient funds (for non-sweep)
            if amount > 0 and total_selected < amount:
                logger.error("Selected UTXOs have insufficient funds")
                logger.bind(sensitive=True).error(
                    "Selected UTXO funding detail: have {:,} sats, need at least {:,} sats",
                    total_selected,
                    amount,
                )
                self.state = TakerState.FAILED
                return None
        except RuntimeError as e:
            logger.error("Interactive UTXO selection failed")
            logger.bind(sensitive=True).error("Interactive UTXO selection detail: {}", e)
            self.state = TakerState.FAILED
            return None

        return manually_selected_utxos

    async def _run_auth_with_replacements(
        self,
        required_features: set[str] | None,
        get_private_key: Any,
        max_replacement_attempts: int,
        penalized_maker_keys: set[str] | None = None,
    ) -> bool:
        self.state = TakerState.AUTHENTICATING
        logger.debug("Phase 2: Sending !auth and receiving !ioauth...")

        auth_replacement_attempt = 0
        # Nicks that failed or could not be verified during this auth stage are
        # hard-excluded from re-selection so no auth session or PoDLE proof is replayed.
        failed_nicks: set[str] = set()
        target_makers = max(self._session.maker_target_count, self.config.minimum_makers)
        while True:
            auth_result = await self._session._phase_auth()

            current_makers = len(self._session.maker_sessions)
            if auth_result.success and current_makers >= target_makers:
                return True

            silent_nicks = set(auth_result.silent_makers)
            for failed_nick in auth_result.failed_makers:
                self.orderbook_manager.add_ignored_maker(
                    failed_nick, persist=failed_nick not in silent_nicks
                )
                failed_nicks.add(failed_nick)
                logger.debug(f"Added {failed_nick} to ignored makers (failed auth)")
            for unavailable_nick in auth_result.unavailable_makers:
                failed_nicks.add(unavailable_nick)
                logger.debug(
                    f"Hard-excluded {unavailable_nick} for this round "
                    "(UTXO verification unavailable)"
                )
            for unroutable_nick in auth_result.unroutable_makers:
                failed_nicks.add(unroutable_nick)
                logger.debug(
                    f"Hard-excluded {unroutable_nick} for this round "
                    "(key-only !pubkey without an accepted route)"
                )
            for over_budget_nick in auth_result.over_budget_makers:
                failed_nicks.add(over_budget_nick)
                logger.debug(
                    f"Hard-excluded {over_budget_nick} for this round "
                    "(inputs exceed the sweep fee budget)"
                )

            # A successful floor-level auth still needs target restoration. A
            # failed auth can only be recovered when it identified makers to replace.
            if not auth_result.success and not auth_result.needs_replacement:
                reason = "Auth phase failed without replaceable makers"
                logger.error(reason)
                self._session.last_failure_reason = reason
                self.state = TakerState.FAILED
                return False

            added_replacements = False
            replacement_commitment_ready = not auth_result.podle_revealed
            while (
                current_makers < target_makers
                and auth_replacement_attempt < max_replacement_attempts
            ):
                auth_replacement_attempt += 1
                needed = target_makers - current_makers
                logger.info(
                    f"Attempting maker replacement in auth phase "
                    f"(attempt {auth_replacement_attempt}/{max_replacement_attempts}): "
                    f"need {needed} more makers"
                )

                current_session_nicks = set(self._session.maker_sessions.keys())
                replacement_offers, _ = self.orderbook_manager.select_makers(
                    cj_amount=self._session.cj_amount,
                    n=needed,
                    hard_exclude_nicks=current_session_nicks | failed_nicks,
                    required_features=required_features,
                    penalized_maker_keys=penalized_maker_keys,
                )

                if not replacement_offers:
                    break

                affordable_offers = self._affordable_replacements(replacement_offers, failed_nicks)
                if affordable_offers is None:
                    return False
                if not affordable_offers:
                    # Skipped candidates are hard-excluded; select again.
                    continue
                replacement_offers = affordable_offers

                if len(replacement_offers) < needed:
                    logger.info(
                        f"Auth replacement selection is partial: found {len(replacement_offers)}, "
                        f"need {needed}; retrying the remaining deficit after mini-fill"
                    )

                if not replacement_commitment_ready:
                    if not await self._session.verify_own_inputs(self._session.preselected_utxos):
                        self.state = TakerState.FAILED
                        return False
                    if not self._rotate_commitment_for_auth_replacement(get_private_key):
                        break
                    replacement_commitment_ready = True

                before_mini_fill = current_makers
                if not await self._fill_replacement_makers(replacement_offers, failed_nicks):
                    reason = "Auth replacement mini-fill could not initialize"
                    logger.error(reason)
                    self._session.last_failure_reason = reason
                    self.state = TakerState.FAILED
                    return False
                current_makers = len(self._session.maker_sessions)
                added_replacements = added_replacements or current_makers > before_mini_fill

            # Replacement makers cannot be final survivors until this next auth
            # pass has verified their !ioauth responses.
            if added_replacements:
                continue

            if auth_result.success and current_makers >= self.config.minimum_makers:
                logger.warning(
                    f"Auth replacement attempts exhausted or no candidates remain; proceeding "
                    f"with {current_makers}/{target_makers} makers "
                    f"(minimum {self.config.minimum_makers})"
                )
                return True

            reason = (
                f"Auth phase failed: only {current_makers} authenticated makers remain, "
                f"below minimum {self.config.minimum_makers}"
            )
            logger.error(reason)
            self._session.last_failure_reason = reason
            self.state = TakerState.FAILED
            return False

    def _rotate_commitment_for_auth_replacement(self, get_private_key: Any) -> bool:
        """Prepare a fresh PoDLE proof after an auth-stage commitment disclosure."""
        if any(
            not maker_session.responded_auth
            for maker_session in self._session.maker_sessions.values()
        ):
            logger.error("Cannot rotate PoDLE while an unauthenticated maker session remains")
            return False

        new_commitment = self.podle_manager.generate_fresh_commitment(
            wallet_utxos=self._session.preselected_utxos,
            cj_amount=self._session.cj_amount,
            private_key_getter=get_private_key,
            min_confirmations=self.config.taker_utxo_age,
            min_percent=self.config.taker_utxo_amtpercent,
            max_retries=self.config.taker_utxo_retries,
        )
        if new_commitment is None:
            logger.warning("No fresh PoDLE commitment remains for auth-stage maker replacement")
            return False

        self._session.podle_commitment = new_commitment
        self._activate_coinjoin_log_context()
        logger.debug("Rotated PoDLE commitment for auth-stage maker replacement")
        return True

    async def _fill_replacement_makers(
        self, replacement_offers: dict[str, Any], failed_nicks: set[str]
    ) -> bool:
        """Run a mini fill phase for auth-stage replacement makers.

        Creates sessions, binds channels, sends !fill and processes the
        !pubkey responses via the shared helper (which also parses the
        features field, so replacement makers advertising neutrino_compat are
        not re-dropped in the next auth pass). Makers that do not produce a
        usable !pubkey are removed, ignored and added to ``failed_nicks`` so
        they are not re-selected within this round.

        Returns False only on unrecoverable state (missing PoDLE commitment or
        crypto session); "no maker responded" is left to the caller's
        replacement budget.
        """
        if not self._session.podle_commitment or not self._session.crypto_session:
            logger.error("Missing commitment or crypto session for replacement")
            return False

        for nick, offer in replacement_offers.items():
            self._session.maker_sessions[nick] = MakerSession(
                nick=nick, offer=offer, supports_neutrino_compat=False
            )
            logger.debug(f"Added replacement maker for auth: {nick}")
        logger.debug("Running fill phase for replacement makers...")
        new_maker_nicks = list(replacement_offers.keys())

        if self.config.bare_pubkey_policy == BarePubkeyPolicy.STRICT:
            await asyncio.gather(
                *(self.directory_client.connect_verified_direct(n, 5.0) for n in new_maker_nicks)
            )

        commitment_hex = self._session.podle_commitment.to_commitment_str()
        taker_pubkey = self._session.crypto_session.get_pubkey_hex()

        for nick in new_maker_nicks:
            binding = self.directory_client.bind_session(nick)
            session = self._session.maker_sessions[nick]
            if binding is None:
                logger.warning(f"No communication channel available for replacement maker {nick}")
                continue
            session.comm_channel = binding.channel_id
            if binding.is_direct:
                logger.debug(f"Will use DIRECT connection for replacement maker {nick}")
            else:
                logger.debug(f"Will use {binding.channel_id} for replacement maker {nick}")

        for nick in new_maker_nicks:
            session = self._session.maker_sessions[nick]
            fill_data = (
                f"{session.offer.oid} {self._session.cj_amount} {taker_pubkey} {commitment_hex}"
            )
            await self._session.send_fill(nick, fill_data)

        responses = await self.directory_client.wait_for_responses(
            expected_nicks=new_maker_nicks,
            expected_command="!pubkey",
            timeout=self.config.maker_timeout_sec,
            accept_response=self._session.accepts_pubkey,
        )

        for nick in new_maker_nicks:
            ready = False
            silent = nick not in responses
            if nick in responses and not responses[nick].get("error"):
                try:
                    response_data = responses[nick]["data"].strip()
                    ready = self._session.process_pubkey_response(
                        nick, response_data, responses[nick].get("connection_token")
                    )
                    if ready:
                        logger.debug(f"Replacement maker {nick} ready")
                except Exception as e:
                    logger.warning("Failed to process maker response")
                    logger.bind(sensitive=True).warning(
                        "Failed to process {} response: {}", nick, e
                    )
            else:
                logger.warning(f"Replacement maker {nick} didn't respond to !fill")
            if not ready:
                self._session.maker_sessions.pop(nick, None)
                failed_nicks.add(nick)
                self.orderbook_manager.add_ignored_maker(nick, persist=not silent)
        return True

    async def _run_fill_with_replacements(
        self,
        destination: str,
        selected_offers: dict[str, Any],
        required_features: set[str] | None,
        mixdepth: int,
        get_private_key: Any,
        max_replacement_attempts: int,
        penalized_maker_keys: set[str] | None = None,
    ) -> bool:
        self.state = TakerState.FILLING
        logger.debug("Phase 1: Sending !fill to makers...")
        directory_count = len(self.directory_client.clients)
        directories = [
            f"{client.host}:{client.port}" for client in self.directory_client.clients.values()
        ]
        logger.info(
            f"Routing via {directory_count} director{'y' if directory_count == 1 else 'ies'}: "
            f"{', '.join(directories)}"
        )
        if self.directory_client.prefer_direct_connections:
            logger.debug(
                "Direct connections preferred - will attempt to connect directly to makers"
            )
        else:
            logger.debug("Direct connections disabled - all messages relayed through directories")

        spawn_task(
            get_notifier().notify_coinjoin_start(
                self._session.cj_amount,
                len(self._session.maker_sessions),
                destination,
                self._current_coinjoin_id(),
            )
        )

        max_podle_retries = self.config.taker_utxo_retries
        replacement_attempt = 0
        podle_retry = 0
        failed_nicks: set[str] = set()
        target_makers = max(self._session.maker_target_count, self.config.minimum_makers)
        while True:
            session_size_before_fill = len(self._session.maker_sessions)
            fill_result = await self._session._phase_fill()

            n_blacklisted = len(fill_result.blacklist_makers)
            majority_blacklist = (
                fill_result.blacklist_error
                and session_size_before_fill > 0
                and n_blacklisted * 2 >= session_size_before_fill
            )

            if majority_blacklist and self._session.podle_commitment is not None:
                commitment_hex = self._session.podle_commitment.commitment.commitment.hex()
                try:
                    from jmcore.commitment_blacklist import add_commitment

                    add_commitment(commitment_hex)
                except Exception as exc:  # pragma: no cover - defensive
                    logger.warning(
                        f"Could not persist majority-reported blacklisted commitment: {exc}"
                    )

            silent_nicks = set(fill_result.silent_makers)
            if fill_result.blacklist_error and not majority_blacklist:
                logger.warning(
                    f"Minority blacklist rejection from {fill_result.blacklist_makers} "
                    f"({n_blacklisted}/{session_size_before_fill}). Ignoring those makers "
                    "and trying replacement with the same commitment."
                )
                for failed_nick in fill_result.failed_makers:
                    self.orderbook_manager.add_ignored_maker(
                        failed_nick, persist=failed_nick not in silent_nicks
                    )
                    failed_nicks.add(failed_nick)
                    logger.debug(f"Added {failed_nick} to ignored makers (minority blacklist)")
            elif fill_result.blacklist_error:
                logger.warning(
                    f"Majority blacklist rejection ({n_blacklisted}/{session_size_before_fill}) "
                    f"from {fill_result.blacklist_makers}. Rotating commitment and retrying."
                )
                blacklist_nicks = set(fill_result.blacklist_makers)
                for failed_nick in set(fill_result.failed_makers) - blacklist_nicks:
                    self.orderbook_manager.add_ignored_maker(
                        failed_nick, persist=failed_nick not in silent_nicks
                    )
                    failed_nicks.add(failed_nick)
                    logger.debug(f"Added {failed_nick} to ignored makers (failed fill)")
            elif fill_result.failed_makers:
                for failed_nick in fill_result.failed_makers:
                    self.orderbook_manager.add_ignored_maker(
                        failed_nick, persist=failed_nick not in silent_nicks
                    )
                    failed_nicks.add(failed_nick)
                    logger.debug(f"Added {failed_nick} to ignored makers (failed fill)")

            if majority_blacklist:
                if podle_retry < max_podle_retries - 1:
                    logger.warning(
                        f"Commitment blacklisted, retrying with new NUMS index "
                        f"(attempt {podle_retry + 2}/{max_podle_retries})..."
                    )
                    podle_retry += 1
                    # Only drop makers that failed in this fill. A maker that was on
                    # the ignore list before the round was selected on purpose (soft
                    # fallback or --maker), so a new commitment must not drop it.
                    prospective_offers = {
                        nick: offer
                        for nick, offer in selected_offers.items()
                        if nick not in failed_nicks
                    }
                    if not self._preflight_fee_headroom(prospective_offers):
                        return False
                    if not await self._session.verify_own_inputs(self._session.preselected_utxos):
                        self.state = TakerState.FAILED
                        return False
                    new_commitment = self.podle_manager.generate_fresh_commitment(
                        wallet_utxos=self._session.preselected_utxos,
                        cj_amount=self._session.cj_amount,
                        private_key_getter=get_private_key,
                        min_confirmations=self.config.taker_utxo_age,
                        min_percent=self.config.taker_utxo_amtpercent,
                        max_retries=self.config.taker_utxo_retries,
                    )
                    if new_commitment is None:
                        added = await self._session._expand_verified_preselected_utxos(mixdepth)
                        if added > 0:
                            if not self._preflight_fee_headroom(prospective_offers):
                                return False
                            logger.info(
                                f"Preselected UTXOs exhausted for PoDLE; added {added} "
                                f"additional UTXO(s) from mixdepth {mixdepth}, which will "
                                "also be spent in the CoinJoin."
                            )
                            new_commitment = self.podle_manager.generate_fresh_commitment(
                                wallet_utxos=self._session.preselected_utxos,
                                cj_amount=self._session.cj_amount,
                                private_key_getter=get_private_key,
                                min_confirmations=self.config.taker_utxo_age,
                                min_percent=self.config.taker_utxo_amtpercent,
                                max_retries=self.config.taker_utxo_retries,
                            )
                    if new_commitment is None:
                        if self._session.last_failure_reason:
                            reason = self._session.last_failure_reason
                        elif self._session.strict_input_selection:
                            reason = (
                                "No more PoDLE commitments available from the explicit "
                                "input UTXOs; automatic input expansion is disabled"
                            )
                        else:
                            reason = (
                                "No more PoDLE commitments available: all indices exhausted "
                                f"across all eligible UTXOs in mixdepth {mixdepth}"
                            )
                        logger.error(reason)
                        self._session.last_failure_reason = reason
                        self.state = TakerState.FAILED
                        return False

                    self._session.podle_commitment = new_commitment
                    self._activate_coinjoin_log_context()
                    self._session.maker_sessions = {
                        nick: MakerSession(nick=nick, offer=offer, supports_neutrino_compat=False)
                        for nick, offer in prospective_offers.items()
                    }
                    continue

                logger.error(
                    f"Fill phase failed after {max_podle_retries} PoDLE commitment attempts"
                )
                self.state = TakerState.FAILED
                return False

            current_makers = len(self._session.maker_sessions)
            if fill_result.success and current_makers >= target_makers:
                return True

            if not fill_result.success and not fill_result.needs_replacement:
                reason = "Fill phase failed without replaceable makers"
                logger.error(reason)
                self._session.last_failure_reason = reason
                self.state = TakerState.FAILED
                return False

            needed = target_makers - current_makers
            replacement_offers: dict[str, Offer] = {}
            while not replacement_offers:
                if replacement_attempt >= max_replacement_attempts:
                    if fill_result.success and current_makers >= self.config.minimum_makers:
                        logger.warning(
                            f"Fill replacement attempts exhausted; proceeding with "
                            f"{current_makers}/{target_makers} makers "
                            f"(minimum {self.config.minimum_makers})"
                        )
                        return True
                    reason = (
                        f"Fill phase failed: only {current_makers} responding makers remain, "
                        f"below minimum {self.config.minimum_makers}"
                    )
                    logger.error(reason)
                    self._session.last_failure_reason = reason
                    self.state = TakerState.FAILED
                    return False

                replacement_attempt += 1
                logger.info(
                    f"Attempting maker replacement (attempt {replacement_attempt}/"
                    f"{max_replacement_attempts}): need {needed} more makers"
                )

                current_session_nicks = set(self._session.maker_sessions.keys())
                candidate_offers, _ = self.orderbook_manager.select_makers(
                    cj_amount=self._session.cj_amount,
                    n=needed,
                    hard_exclude_nicks=current_session_nicks | failed_nicks,
                    required_features=required_features,
                    penalized_maker_keys=penalized_maker_keys,
                )

                if not candidate_offers:
                    if fill_result.success and current_makers >= self.config.minimum_makers:
                        logger.warning(
                            f"No fill replacements available; proceeding with {current_makers}/"
                            f"{target_makers} makers (minimum {self.config.minimum_makers})"
                        )
                        return True
                    reason = (
                        f"Fill phase failed: no replacements available and only "
                        f"{current_makers} makers remain (minimum {self.config.minimum_makers})"
                    )
                    logger.error(reason)
                    self._session.last_failure_reason = reason
                    self.state = TakerState.FAILED
                    return False

                # Skipped candidates are hard-excluded, so the next attempt selects others.
                affordable_offers = self._affordable_replacements(candidate_offers, failed_nicks)
                if affordable_offers is None:
                    return False
                replacement_offers = affordable_offers

            if len(replacement_offers) < needed:
                logger.info(
                    f"Fill replacement selection is partial: found {len(replacement_offers)}, "
                    f"need {needed}; retrying the remaining deficit"
                )

            for nick, offer in replacement_offers.items():
                self._session.maker_sessions[nick] = MakerSession(
                    nick=nick, offer=offer, supports_neutrino_compat=False
                )
                logger.info(f"Added replacement maker: {nick}")
            selected_offers.update(replacement_offers)

    async def _finalize_and_broadcast(self, destination: str) -> str | None:
        # Final confirmation before broadcast
        num_taker_inputs = len(self._session.selected_utxos)
        num_maker_inputs = sum(len(s.utxos) for s in self._session.maker_sessions.values())
        total_inputs = num_taker_inputs + num_maker_inputs

        tx = deserialize_transaction(self._session.final_tx)
        total_outputs = len(tx.outputs)
        total_output_value = sum(out.value for out in tx.outputs)

        taker_input_value = sum(utxo.value for utxo in self._session.selected_utxos)
        maker_input_value = sum(
            utxo["value"]
            for session in self._session.maker_sessions.values()
            for utxo in session.utxos
        )
        total_input_value = taker_input_value + maker_input_value
        actual_mining_fee = total_input_value - total_output_value

        final_fee_plan = self._session.maker_fee_plan()
        total_maker_fees = sum(final_fee_plan.values())
        total_cost = total_maker_fees + actual_mining_fee
        actual_vsize = calculate_tx_vsize(self._session.final_tx)
        actual_fee_rate = actual_mining_fee / actual_vsize if actual_vsize > 0 else 0.0

        minimum_fee_rate = self._session._minimum_fee_rate_sat_vb
        if minimum_fee_rate is None or not fee_rate_meets_minimum(
            actual_mining_fee, actual_vsize, minimum_fee_rate
        ):
            reason = (
                f"Final CoinJoin miner fee rate {actual_fee_rate:.2f} sat/vB is below required "
                f"{minimum_fee_rate:.2f} sat/vB"
                if minimum_fee_rate is not None
                else "Final CoinJoin miner fee rate could not be verified"
            )
            logger.error("Final CoinJoin miner fee rate is below the required minimum")
            logger.bind(sensitive=True).error("Final CoinJoin miner fee detail: {}", reason)
            self._session.last_failure_reason = reason
            self.state = TakerState.FAILED
            return None

        # Keep the ceiling on the same size model as the pre-sign check.
        # Witness-size variation must not reject an otherwise approved round
        # near the cap; exact signed size still governs the floor and reporting.
        policy_vsize = self._session.estimate_vsize(len(tx.inputs), total_outputs)
        policy_fee_rate = actual_mining_fee / policy_vsize
        if actual_mining_fee > self.config.max_fee_rate_sat_vb * policy_vsize:
            reason = (
                f"Final CoinJoin miner fee rate {policy_fee_rate:.2f} sat/vB exceeds safety cap "
                f"{self.config.max_fee_rate_sat_vb:.2f} sat/vB. "
                "Raise wallet.max_fee_rate_sat_vb explicitly only if you intend to pay this much."
            )
            logger.error("Final CoinJoin miner fee rate exceeds the safety cap")
            logger.bind(sensitive=True).error("Final CoinJoin miner fee detail: {}", reason)
            self._session.last_failure_reason = reason
            self.state = TakerState.FAILED
            return None

        logger.info("Final transaction ready to broadcast")
        sensitive_logger = logger.bind(sensitive=True)
        sensitive_logger.info("=" * 70)
        sensitive_logger.info("FINAL TRANSACTION SUMMARY - Ready to broadcast")
        sensitive_logger.info("=" * 70)
        sensitive_logger.info(f"CoinJoin amount:      {self._session.cj_amount:,} sats")
        sensitive_logger.info(f"Makers participating: {len(self._session.maker_sessions)}")
        sensitive_logger.info(
            f"  Makers: {', '.join(nick[:10] + '...' for nick in self._session.maker_sessions)}"
        )
        sensitive_logger.info(
            f"Transaction inputs:   {total_inputs} ({num_taker_inputs} yours, "
            f"{num_maker_inputs} makers)"
        )
        sensitive_logger.info(f"Transaction outputs:  {total_outputs}")
        sensitive_logger.info(f"Maker fees:           {total_maker_fees:,} sats")
        sensitive_logger.info(
            f"Mining fee:           {actual_mining_fee:,} sats ({actual_fee_rate:.2f} sat/vB)"
        )
        sensitive_logger.info(f"Total cost:           {total_cost:,} sats")
        sensitive_logger.info(
            f"Transaction size:     {actual_vsize} vbytes ({len(self._session.final_tx)} bytes)"
        )
        sensitive_logger.info("-" * 70)
        sensitive_logger.debug("Transaction hex (for manual verification/broadcast):")
        sensitive_logger.debug(self._session.final_tx.hex())
        sensitive_logger.info("=" * 70)

        if hasattr(self, "confirmation_callback") and self.confirmation_callback:
            try:
                maker_details = []
                for nick, session in self._session.maker_sessions.items():
                    fee = final_fee_plan[nick]
                    advertised_fee = calculate_cj_fee(
                        session.offer,
                        self._session.cj_amount,
                        False,
                    )
                    bond_value = session.offer.fidelity_bond_value
                    location = None
                    for client in self.directory_client.clients.values():
                        location = client._active_peers.get(nick)
                        if location and location != "NOT-SERVING-ONION":
                            break
                    maker_details.append(
                        {
                            "nick": nick,
                            "fee": fee,
                            "advertised_fee": advertised_fee,
                            "bond_value": bond_value,
                            "location": location,
                        }
                    )

                confirmed = await self._request_confirmation(
                    maker_details=maker_details,
                    cj_amount=self._session.cj_amount,
                    total_fee=total_cost,
                    destination=destination,
                    mining_fee=actual_mining_fee,
                    fee_rate=actual_fee_rate,
                    stage="broadcast",
                )
                if not confirmed:
                    logger.warning("User declined final broadcast confirmation")
                    self._session._log_manual_csv_entry(
                        total_maker_fees, actual_mining_fee, destination
                    )
                    self.state = TakerState.FAILED
                    return None
            except Exception as e:
                logger.error("Final CoinJoin confirmation failed")
                logger.bind(sensitive=True).error("Final confirmation error detail: {}", e)
                self.state = TakerState.FAILED
                return None

        self.state = TakerState.BROADCASTING
        logger.debug("Phase 5: Broadcasting transaction...")

        self._session.txid = await self._session._phase_broadcast()
        if not self._session.txid:
            logger.error("Broadcast failed")
            self.state = TakerState.FAILED
            return None

        self._session.last_used_nicks = set(self._session.maker_sessions)
        self._session.last_used_maker_keys = {
            key
            for session in self._session.maker_sessions.values()
            for key in maker_selection_keys(session.offer)
        }

        self.state = TakerState.COMPLETE
        logger.info("CoinJoin complete, broadcast method: {}", self._session.broadcast_method)
        logger.bind(sensitive=True).info("CoinJoin complete: txid={}", self._session.txid)

        try:
            updated = update_taker_awaiting_transaction_broadcast(
                destination_address=self._session.cj_destination,
                change_address=self._session.taker_change_address,  # Empty string if no change
                txid=self._session.txid,
                mining_fee=actual_mining_fee,
                broadcast_method=self._session.broadcast_method,
                broadcast_policy=self._session.broadcast_policy,
                broadcast_fallback_reason=self._session.broadcast_fallback_reason,
                data_dir=self.config.data_dir,
                wallet_fingerprint=self.wallet.wallet_fingerprint,
            )
            if updated:
                logger.bind(sensitive=True).debug(
                    f"Updated history entry for CJ txid {self._session.txid[:16]}..., "
                    f"mining_fee={actual_mining_fee} sats"
                )
            else:
                logger.warning("CoinJoin history may be inconsistent")
                logger.bind(sensitive=True).warning(
                    "No matching awaiting history entry for destination {}",
                    self._session.cj_destination,
                )

            destination_vout = self._session._get_taker_cj_output_index()
            await self._update_pending_transaction_now(
                self._session.txid,
                self._session.cj_destination,
                destination_vout if destination_vout is not None else -1,
                len(self._session.maker_sessions),
            )
        except Exception as e:
            logger.warning("Failed to update CoinJoin history")
            logger.bind(sensitive=True).warning("CoinJoin history update detail: {}", e)

        total_fees = total_maker_fees + actual_mining_fee
        spawn_task(
            get_notifier().notify_coinjoin_complete(
                self._session.txid,
                self._session.cj_amount,
                len(self._session.maker_sessions),
                total_fees,
                self._current_coinjoin_id(),
                broadcast_method=self._session.broadcast_method,
                broadcast_fallback_reason=self._session.broadcast_fallback_reason,
            )
        )

        return self._session.txid

    async def run_schedule(self, schedule: Schedule) -> bool:
        """
        Run a tumbler-style schedule of CoinJoins.

        Args:
            schedule: Schedule with multiple CoinJoin entries

        Returns:
            True if all entries completed successfully
        """
        self.schedule = schedule

        while not schedule.is_complete():
            entry = schedule.current_entry()
            if not entry:
                break

            logger.info(
                f"Running schedule entry {schedule.current_index + 1}/{len(schedule.entries)}"
            )

            # Calculate actual amount
            if entry.amount_fraction is not None:
                # Fraction of balance
                balance = await self.wallet.get_balance(entry.mixdepth)
                amount = int(balance * entry.amount_fraction)
            else:
                assert entry.amount is not None
                amount = entry.amount

            # Execute CoinJoin
            txid = await self.do_coinjoin(
                amount=amount,
                destination=entry.destination,
                mixdepth=entry.mixdepth,
                counterparty_count=entry.counterparty_count,
            )

            if not txid:
                logger.error(f"Schedule entry {schedule.current_index + 1} failed")
                return False

            # Advance schedule
            schedule.advance()

            # Wait between CoinJoins
            if entry.wait_time > 0 and not schedule.is_complete():
                logger.info(f"Waiting {entry.wait_time}s before next CoinJoin...")
                await asyncio.sleep(entry.wait_time)

        logger.info("Schedule complete!")
        return True
