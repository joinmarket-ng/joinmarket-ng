"""
Tumble runner.

Executes a :class:`~tumbler.plan.Plan` against a live wallet plus blockchain
and directory backends. The runner owns the Taker / MakerBot lifecycle for the
duration of each phase and is responsible for:

* transitioning phase and plan statuses through
  :data:`~tumbler.plan.PhaseStatus`,
* persisting the plan to YAML on every state change (so that a restart of
  jmwalletd can resume),
* guaranteeing that the Taker and MakerBot are torn down in ``finally`` even
  on cancellation, without closing the shared wallet,
* honouring cooperative cancellation via :meth:`TumbleRunner.request_stop`.

The runner is intentionally agnostic of the transport in front of it
(CLI, jmwalletd router, tests). All external dependencies are injected via
the :class:`RunnerContext` dataclass so that unit tests can substitute fakes.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, cast

from jmcore.settings import get_settings
from jmwallet.history import read_history
from jmwallet.wallet.service import WalletService
from loguru import logger
from taker.orderbook import maker_nick_selection_key
from taker.podle_manager import CommitmentHistoryError

from tumbler.persistence import save_plan
from tumbler.plan import (
    BitcoinNetwork,
    MakerSessionPhase,
    Phase,
    PhaseStatus,
    Plan,
    PlanStatus,
    TakerCoinjoinPhase,
    validate_tumbler_destinations,
)

_LOW_CONFIRMATION_HINTS = (
    "No eligible UTXOs in mixdepth",
    "No suitable UTXOs for PoDLE",
    "Wait for more confirmations",
    "confirmation(s)",
)

# Failure prefix emitted by the taker's pre-flight eligibility check (see
# ``taker.eligibility.NO_ELIGIBLE_PREFIX``). Combined with a zero spendable
# balance it identifies a phase that can never succeed and should be skipped.
_UNFUNDED_HINT = "No eligible UTXOs in mixdepth"

_SHOWN_DESTINATION_ERROR = (
    "Makers saw this exit address in a CoinJoin that did not complete, so paying it now "
    "would link it to your coins. Start a new plan with a new address."
)

_DOUBLE_SPENT_ERROR = (
    "The CoinJoin of this phase was double spent and can no longer confirm. "
    "Check the wallet's recent transactions, then start a new plan."
)


def _shown_destinations(data_dir: Path | None) -> set[str]:
    """Return casefolded addresses makers may have seen in an unfinished round.

    A maker that receives ``!tx`` and withholds ``!sig`` knows every output of
    that round. The taker records the destination before sending ``!tx``, so
    the history also covers crashes and resumed plans.
    """
    return {
        entry.destination_address.casefold()
        for entry in read_history(data_dir, role_filter="taker")
        if entry.destination_address and not entry.success
    }


def reject_shown_destinations(destinations: Sequence[str], data_dir: Path) -> None:
    """Raise ``ValueError`` if a new plan would pay an address makers already saw.

    ``data_dir`` is the taker's data directory, where its history is stored.
    """
    shown = _shown_destinations(data_dir)
    positions = [str(i) for i, d in enumerate(destinations, start=1) if d.casefold() in shown]
    if positions:
        raise ValueError(
            f"Makers saw the destination at position {', '.join(positions)} in an earlier "
            "CoinJoin that did not complete, so paying it now would link it to your coins. "
            "Use a new address."
        )


def _accepts_maker_penalty(do_coinjoin: Callable[..., Any]) -> bool:
    """Return whether a taker supports the ``penalized_maker_keys`` argument."""
    parameters = inspect.signature(do_coinjoin).parameters
    return "penalized_maker_keys" in parameters or any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )


class _BackendFactory(Protocol):
    """Awaitable that returns a fresh blockchain backend."""

    async def __call__(self) -> Any: ...  # pragma: no cover - protocol


class _TakerFactory(Protocol):
    """Builds a Taker for a single taker-coinjoin phase."""

    async def __call__(self, phase: TakerCoinjoinPhase) -> Any: ...  # pragma: no cover


class _MakerFactory(Protocol):
    """Builds a MakerBot for a maker-session phase."""

    async def __call__(self, phase: MakerSessionPhase) -> Any: ...  # pragma: no cover


@dataclass
class RunnerContext:
    """
    Collected dependencies for a :class:`TumbleRunner`.

    ``taker_factory`` / ``maker_factory`` return *started-capable* objects;
    the runner calls ``.start()`` on the taker itself so the wallet-sync
    cost is counted against the phase, not the factory.
    """

    wallet_service: WalletService
    wallet_name: str
    data_dir: Path | None
    taker_factory: _TakerFactory
    maker_factory: _MakerFactory | None = None
    # Callback invoked right after ``save_plan`` so the daemon can push
    # websocket updates to the UI.
    on_state_changed: Callable[[Plan], None] | None = None
    # Override for tests: replacement for ``asyncio.sleep``.
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    # Confirmation gate between phases. After a taker-CJ phase broadcasts
    # a txid, the next phase is delayed until that txid reaches
    # ``min_confirmations_between_phases`` confirmations. This mirrors the
    # reference tumbler's ``restart_waiter`` and prevents the next phase
    # from hitting the Taker's ``taker_utxo_age`` wall when it tries to
    # spend an unconfirmed output. Set to ``0`` to disable.
    min_confirmations_between_phases: int = 6
    # A sweep only takes coins with at least the taker's ``taker_utxo_age``
    # confirmations and would leave younger ones behind. Before a sweep the
    # gate therefore waits for at least this many, even when
    # ``min_confirmations_between_phases`` is lower or 0.
    sweep_min_confirmations: int = 0
    # Optional callback returning the current confirmation count of a txid,
    # or ``None`` if the transaction is not (yet) visible to the backend.
    # Required when ``min_confirmations_between_phases > 0``.
    get_confirmations: Callable[[str], Awaitable[int | None]] | None = None
    # Polling interval for ``get_confirmations``. Tests override this to
    # keep runs fast.
    confirmation_poll_interval: float = 30.0
    # How often to emit a "still waiting" progress log while the
    # confirmation gate polls. Independent of ``confirmation_poll_interval``
    # so we can poll often (cheap) but log sparingly. Set to ``0`` to log
    # on every poll.
    confirmation_progress_log_interval: float = 60.0
    # Maximum wall-clock seconds the confirmation gate will keep waiting
    # when the backend has *never* returned a numeric confirmation count
    # for the broadcast txid. Some light-client backends (e.g. neutrino)
    # cannot resolve arbitrary transactions by txid and ``get_transaction``
    # always returns ``None``; without this fallback the runner would stall
    # forever between phases. After this timeout we log a clear warning
    # and proceed to the inter-phase wait, trusting the broadcast we
    # already observed. If the backend has returned at least one numeric
    # confirmation count, the gate stays in standard polling mode (the
    # backend can see the tx, it just hasn't matured yet) and this
    # timeout does not apply. Set to ``0`` to disable the fallback (the
    # original always-block behaviour).
    confirmation_unknown_timeout: float = 1800.0
    # Delay before retrying a failed taker phase. Applied with a simple
    # linear backoff: ``retry_delay_seconds * attempt_count``.
    retry_delay_seconds: float = 1800.0


class TumbleRunner:
    """Runs a :class:`Plan` through to completion, updating it in place."""

    def __init__(self, plan: Plan, ctx: RunnerContext):
        self.plan = plan
        self.ctx = ctx
        raw_wallet_network = getattr(ctx.wallet_service, "network", None)
        wallet_network_value = getattr(raw_wallet_network, "value", raw_wallet_network)
        wallet_network = cast(
            BitcoinNetwork | None,
            wallet_network_value if isinstance(wallet_network_value, str) else None,
        )
        if (
            plan.network is not None
            and wallet_network is not None
            and plan.network != wallet_network
        ):
            raise ValueError(
                f"tumbler plan network {plan.network!r} does not match "
                f"active wallet network {wallet_network!r}"
            )
        effective_network = wallet_network or plan.network
        if effective_network is not None:
            validate_tumbler_destinations(plan.destinations, effective_network)
            if plan.network is None:
                plan.network = effective_network
        self._stop_requested = asyncio.Event()
        self._active_taker: Any | None = None
        self._active_maker: Any | None = None
        # The taker's data directory can differ from the plan's.
        self._history_dir = ctx.data_dir
        # Public nickname and fidelity-bond identities in the previous
        # successful taker phase. The next phase probabilistically penalizes
        # them by 0.8 per avoidable overlap. Persisting only the preceding
        # phase's identities preserves that behavior across a restart without
        # creating a deterministic blacklist or changing fidelity-bond values.
        self._previous_phase_maker_keys = set(plan.previous_phase_maker_keys)

    # -------------------------------------------------------------- lifecycle

    async def run(self) -> Plan:
        """Execute every phase in order. Idempotent for already-finished plans."""
        if self.plan.status == PlanStatus.COMPLETED:
            return self.plan
        self.plan.status = PlanStatus.RUNNING
        self.plan.error = None
        self._persist()

        try:
            while True:
                phase = self.plan.current()
                if phase is None:
                    break
                if self._stop_requested.is_set():
                    phase.status = PhaseStatus.CANCELLED
                    self.plan.status = PlanStatus.CANCELLED
                    self._persist()
                    return self.plan
                if phase.status != PhaseStatus.AWAITING_CONFIRMATION:
                    await self._run_one_phase(phase)
                if phase.status == PhaseStatus.FAILED:
                    if isinstance(phase, MakerSessionPhase):
                        # Maker sessions are optional privacy enhancers: a
                        # failed session (e.g. transient Tor trouble) must not
                        # kill the whole tumble. Per the documented design a
                        # failed maker session is not retried; mark it SKIPPED
                        # (keeping the error text for operators) and proceed.
                        logger.warning(
                            "tumbler phase {}: maker session failed; continuing",
                            phase.index,
                        )
                        logger.bind(sensitive=True).warning(
                            "tumbler phase {}: maker session failed ({}); "
                            "continuing with the next phase",
                            phase.index,
                            phase.error,
                        )
                        phase.status = PhaseStatus.SKIPPED
                        self.plan.current_phase += 1
                        self._persist()
                        continue
                    if await self._mark_skipped_if_unfunded(phase):
                        # Nothing to mix in that mixdepth: advance without
                        # retries, confirmation gate (no txid was broadcast)
                        # or inter-phase wait.
                        self.plan.current_phase += 1
                        self._persist()
                        continue
                    try:
                        retry = await self._try_tweak_for_retry(phase)
                    except _StopRequestedError:
                        # A stop arrived during the retry back-off wait.
                        # Treat the phase (and plan) as cancelled rather
                        # than letting the exception escape ``run()`` and
                        # surface as a generic runner crash.
                        phase.status = PhaseStatus.CANCELLED
                        phase.finished_at = datetime.now(UTC)
                        self.plan.status = PlanStatus.CANCELLED
                        self._persist()
                        return self.plan
                    if retry:
                        # Re-run the same phase index; bookkeeping
                        # (attempt_count, PENDING reset) has been applied.
                        self._persist()
                        continue
                    self.plan.status = PlanStatus.FAILED
                    self.plan.error = phase.error
                    self._persist()
                    return self.plan
                if phase.status == PhaseStatus.CANCELLED:
                    self.plan.status = PlanStatus.CANCELLED
                    self._persist()
                    return self.plan
                # Persist a broadcast taker phase, including its txid, before
                # the confirmation gate. ``AWAITING_CONFIRMATION`` is
                # resumable, so a restart neither skips the gate nor replays
                # the CoinJoin.
                self._persist()
                # Before advancing, wait for the phase's output(s) to reach
                # ``taker_utxo_age`` confirmations so the next phase does not
                # try to spend an unconfirmed UTXO. This mirrors the reference
                # tumbler's ``restart_waiter``.
                next_index = self.plan.current_phase + 1
                has_next = next_index < len(self.plan.phases)
                if has_next and phase.status == PhaseStatus.AWAITING_CONFIRMATION:
                    try:
                        await self._wait_for_phase_confirmations(phase)
                    except _StopRequestedError:
                        self.plan.status = PlanStatus.CANCELLED
                        self._persist()
                        return self.plan
                    except _ConflictedTransactionError:
                        # Never repeated, also not on resume: the replacement
                        # may already have paid this phase's destination.
                        logger.warning(
                            "tumbler phase {}: CoinJoin was double spent; failing plan",
                            phase.index,
                        )
                        phase.status = PhaseStatus.FAILED
                        phase.error = _DOUBLE_SPENT_ERROR
                        phase.finished_at = datetime.now(UTC)
                        self.plan.status = PlanStatus.FAILED
                        self.plan.error = phase.error
                        self._persist()
                        return self.plan
                if phase.status == PhaseStatus.AWAITING_CONFIRMATION:
                    phase.status = PhaseStatus.COMPLETED
                    phase.finished_at = datetime.now(UTC)
                self.plan.current_phase += 1
                self._persist()
                if phase.wait_seconds > 0 and self.plan.current() is not None:
                    next_phase = self.plan.current()
                    next_phase_index = next_phase.index if next_phase is not None else "?"
                    try:
                        await self._wait_interruptibly_with_progress(
                            phase.wait_seconds,
                            label=(
                                f"inter-phase delay before phase {next_phase_index}"
                                f" (after phase {phase.index})"
                            ),
                        )
                    except _StopRequestedError:
                        self.plan.status = PlanStatus.CANCELLED
                        self._persist()
                        return self.plan
        except CommitmentHistoryError as exc:
            logger.error("Commitment history requires operator action; stopping tumble")
            logger.bind(sensitive=True).error("Commitment history failure: {}", exc)
            self.plan.status = PlanStatus.FAILED
            self.plan.error = str(exc)
            self._persist()
            return self.plan
        finally:
            await self._teardown_active()

        self.plan.status = PlanStatus.COMPLETED
        self._persist()
        return self.plan

    def request_stop(self) -> None:
        """Signal the runner to stop between phases (and interrupt the active one)."""
        self._stop_requested.set()

    async def stop_and_wait(self, task: asyncio.Task[Plan], grace_period: float = 30.0) -> Plan:
        """Request a stop and await the underlying task's completion.

        Signals the cooperative stop and tears down active taker/maker
        resources (closing directory connections, which unblocks most in-flight
        network I/O). Then waits up to ``grace_period`` seconds for the task to
        wind down on its own. If it does not -- e.g. a phase is stuck deep in a
        network exchange that does not poll the stop event -- the task is
        force-cancelled so ``/stop`` cannot hang indefinitely.
        """
        self.request_stop()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(grace_period, 0.0)
        teardown_task = asyncio.create_task(self._teardown_active())

        try:
            remaining = max(0.0, deadline - loop.time())
            await asyncio.wait_for(asyncio.shield(teardown_task), timeout=remaining)
            remaining = max(0.0, deadline - loop.time())
            return await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
        except TimeoutError:
            logger.warning(
                "tumble task did not stop within {}s grace period; force-cancelling",
                grace_period,
            )
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                # The stop caller may disappear while shutdown is in progress.
                # Cancel both child operations, briefly reap them, and persist a
                # terminal state only when the actual runner has stopped.
                teardown_task.cancel()
                task.cancel()
                cancel_timeout = max(min(grace_period, 5.0), 0.1)
                await asyncio.wait({teardown_task, task}, timeout=cancel_timeout)
                if task.done():
                    self._record_cancelled_plan()
                raise
            # Otherwise the runner itself was cancelled, for example by another
            # stop request. Reap it and normalize its plan below.
        except Exception:
            # The runner ended with an error. Normalize its plan below.
            pass

        teardown_task.cancel()
        task.cancel()
        # A task can suppress cancellation. Bound this second wait as well so
        # the stop endpoint never hangs after issuing force-cancel.
        cancel_timeout = max(min(grace_period, 5.0), 0.1)
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=cancel_timeout)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                task.cancel()
                await asyncio.wait({task}, timeout=cancel_timeout)
                if task.done():
                    self._record_cancelled_plan()
                raise
        except TimeoutError as exc:
            raise RuntimeError("tumble task ignored force-cancellation") from exc
        except Exception:
            pass

        if not task.done():
            raise RuntimeError("tumble task did not terminate after cancellation")
        self._record_cancelled_plan()
        return self.plan

    def _record_cancelled_plan(self) -> None:
        """Persist cancellation after the underlying runner has terminated."""
        if self.plan.status not in (PlanStatus.COMPLETED, PlanStatus.FAILED):
            current = self.plan.current()
            if current is not None and current.status == PhaseStatus.RUNNING:
                current.status = PhaseStatus.CANCELLED
                current.finished_at = datetime.now(UTC)
            self.plan.status = PlanStatus.CANCELLED
            self._persist()

    # ------------------------------------------------------------ phase impl

    async def _run_one_phase(self, phase: Phase) -> None:
        phase.status = PhaseStatus.RUNNING
        phase.started_at = datetime.now(UTC)
        phase.error = None
        self._persist()
        try:
            if isinstance(phase, TakerCoinjoinPhase):
                await self._run_taker_phase(phase)
            elif isinstance(phase, MakerSessionPhase):
                await self._run_maker_phase(phase)
            else:  # pragma: no cover - exhaustiveness
                raise RuntimeError(f"unknown phase kind: {phase!r}")
        except _StopRequestedError:
            phase.status = PhaseStatus.CANCELLED
        except asyncio.CancelledError:
            phase.status = PhaseStatus.CANCELLED
            raise
        except CommitmentHistoryError as exc:
            phase.status = PhaseStatus.FAILED
            phase.error = str(exc)
            raise
        except TakerPhaseError as exc:
            # Known, already-explained failure (e.g. not enough makers).
            # The taker itself has logged the cause; no traceback needed.
            logger.error("tumbler phase {} failed", phase.index)
            logger.bind(sensitive=True).error("tumbler phase {} failed: {}", phase.index, exc)
            phase.status = PhaseStatus.FAILED
            phase.error = str(exc)
        except Exception as exc:
            logger.error("tumbler phase {} failed", phase.index)
            logger.bind(sensitive=True).exception("tumbler phase {} failed", phase.index)
            phase.status = PhaseStatus.FAILED
            phase.error = f"{type(exc).__name__}: {exc}"
        else:
            phase.status = (
                PhaseStatus.AWAITING_CONFIRMATION
                if isinstance(phase, TakerCoinjoinPhase)
                else PhaseStatus.COMPLETED
            )
        finally:
            if phase.status != PhaseStatus.AWAITING_CONFIRMATION:
                phase.finished_at = datetime.now(UTC)

    # -------------------------------------------------------- retry (taker) ---

    async def _try_tweak_for_retry(self, phase: Phase) -> bool:
        """Rearm a failed taker phase for retry.

        The runner no longer mutates ``counterparty_count``: taker-side maker
        selection and replacement logic already adapts to the live orderbook,
        while runner-side lowering was actively wrong for unrelated failures
        like insufficient confirmations on the source mixdepth.

        Retries preserve every sampled phase attribute, including its external
        destination unless makers already saw it (see
        ``_avoid_shown_destination``).
        """
        if not isinstance(phase, TakerCoinjoinPhase):
            return False

        max_retries = self.plan.parameters.max_phase_retries
        # ``attempt_count`` counts *completed* attempts; we've just
        # finished the (attempt_count+1)-th one, so compare against
        # ``max_retries`` before incrementing.
        if phase.attempt_count >= max_retries:
            logger.warning(
                "tumbler phase {} exhausted retry budget ({} attempts), failing plan",
                phase.index,
                phase.attempt_count + 1,
            )
            return False

        if not self._avoid_shown_destination(phase):
            phase.error = _SHOWN_DESTINATION_ERROR
            return False

        phase.attempt_count += 1

        # Rearm the phase: clear terminal state so ``_run_one_phase``
        # can run it again cleanly.
        phase.status = PhaseStatus.PENDING
        phase.started_at = None
        phase.finished_at = None
        previous_error = phase.error or ""
        phase.error = None

        retry_delay = max(float(self.ctx.retry_delay_seconds), 0.0)
        if retry_delay > 0:
            wait_seconds = retry_delay * phase.attempt_count
            if any(hint in previous_error for hint in _LOW_CONFIRMATION_HINTS):
                logger.info(
                    "tumbler phase {} retry {}: waiting {:.1f}s for confirmations/UTXO age",
                    phase.index,
                    phase.attempt_count,
                    wait_seconds,
                )
            else:
                logger.info(
                    "tumbler phase {} retry {}: waiting {:.1f}s before retry",
                    phase.index,
                    phase.attempt_count,
                    wait_seconds,
                )
            await self._wait_interruptibly(wait_seconds)
        return True

    def _avoid_shown_destination(self, phase: TakerCoinjoinPhase) -> bool:
        """Keep ``phase`` from paying an address makers saw in a failed round.

        Paying the same address later would tell those makers which output of
        the failed round is ours.

        The phase moves to ``INTERNAL`` when a later phase spends the deposit.
        Returns ``False`` when it cannot continue without a new address.
        """
        destination = phase.destination
        if destination == "INTERNAL" or destination.casefold() not in _shown_destinations(
            self._history_dir
        ):
            return True
        if not self._later_phase_spends_internal_deposit(phase):
            return False
        logger.warning(
            "tumbler phase {}: makers saw its exit address in a failed CoinJoin; "
            "sending to the next mixdepth instead",
            phase.index,
        )
        logger.bind(sensitive=True).warning(
            "tumbler phase {}: this plan will not pay {}; do not use that address again",
            phase.index,
            destination,
        )
        phase.destination = "INTERNAL"
        return True

    def _later_phase_spends_internal_deposit(self, phase: TakerCoinjoinPhase) -> bool:
        next_mixdepth = (phase.mixdepth + 1) % self.ctx.wallet_service.mixdepth_count
        return any(
            isinstance(p, TakerCoinjoinPhase)
            and p.index > phase.index
            and p.status == PhaseStatus.PENDING
            and p.mixdepth == next_mixdepth
            for p in self.plan.phases
        )

    # ------------------------------------------- skip unfunded (taker) ------

    async def _mark_skipped_if_unfunded(self, phase: Phase) -> bool:
        """Convert a failed taker phase into ``SKIPPED`` when its source
        mixdepth has no spendable funds.

        A taker phase that fails with "No eligible UTXOs" after the taker's
        own wallet sync, on a mixdepth whose spendable (unfrozen, non-bond)
        balance is zero, can never succeed no matter how often it is
        retried: there is nothing to mix there. This happens when funds are
        frozen after the plan was built, or when the plan's stage-2 chain
        visits a mixdepth the actual coin flow never reached. Skipping keeps
        the rest of the plan alive instead of burning hours of retry
        back-off and then failing the whole tumble.

        Unconfirmed funds still count towards the spendable balance, so a
        phase that merely awaits confirmations is retried, not skipped.
        """
        if not isinstance(phase, TakerCoinjoinPhase):
            return False
        if _UNFUNDED_HINT not in (phase.error or ""):
            return False
        balance = await self._spendable_balance(phase.mixdepth)
        if balance is None or balance > 0:
            return False
        logger.warning("tumbler phase {} has no spendable funds; skipping phase", phase.index)
        logger.bind(sensitive=True).warning(
            "tumbler phase {}: mixdepth {} has no spendable funds; skipping phase ({})",
            phase.index,
            phase.mixdepth,
            phase.error,
        )
        phase.status = PhaseStatus.SKIPPED
        phase.finished_at = datetime.now(UTC)
        return True

    async def _spendable_balance(self, mixdepth: int) -> int | None:
        """Spendable (unfrozen, non-bond) balance of ``mixdepth`` in sats.

        Returns ``None`` when the balance cannot be determined; callers must
        treat that as "unknown" and keep the ordinary retry behaviour.
        """
        get_balance = self.ctx.wallet_service.get_balance
        try:
            return int(await get_balance(mixdepth, include_fidelity_bonds=False))
        except TypeError:
            # Back-compat with wallet fakes lacking the kwarg.
            try:
                return int(await get_balance(mixdepth))
            except Exception:
                logger.error("spendable balance check failed")
                logger.bind(sensitive=True).exception(
                    "spendable balance check failed for mixdepth {}", mixdepth
                )
                return None
        except Exception:
            logger.error("spendable balance check failed")
            logger.bind(sensitive=True).exception(
                "spendable balance check failed for mixdepth {}", mixdepth
            )
            return None

    # -------------------------------------- taker (single CJ) ---------------

    async def _run_taker_phase(self, phase: TakerCoinjoinPhase) -> None:
        taker = await self.ctx.taker_factory(phase)
        self._active_taker = taker
        taker_config = getattr(taker, "config", None)
        self._history_dir = getattr(taker_config, "data_dir", self.ctx.data_dir)
        try:
            self._raise_if_stopped()
            if not self._avoid_shown_destination(phase):
                raise TakerPhaseError(_SHOWN_DESTINATION_ERROR)
            try:
                await taker.start()
            except Exception:
                self._raise_if_stopped()
                raise
            self._raise_if_stopped()
            destination = await self._resolve_destination(phase)
            amount = await self._resolve_amount(phase, taker)
            # ``Taker.do_coinjoin(amount, destination, mixdepth, counterparty_count)``
            # returns the broadcast txid as a str, or None on failure.
            # ``penalized_maker_keys`` discourages consecutive phases from
            # sharing makers while retaining a non-zero selection probability.
            # Older taker implementations may not accept the kwarg, so it is
            # only passed when supported.
            do_coinjoin_kwargs: dict[str, Any] = {
                "amount": amount,
                "destination": destination,
                "mixdepth": phase.mixdepth,
                "counterparty_count": phase.counterparty_count,
            }
            if self._previous_phase_maker_keys and _accepts_maker_penalty(taker.do_coinjoin):
                do_coinjoin_kwargs["penalized_maker_keys"] = set(self._previous_phase_maker_keys)
            result = await taker.do_coinjoin(**do_coinjoin_kwargs)
            if result is None:
                # The taker also returns None when a step after broadcast fails.
                # Retrying then would start a second CoinJoin.
                broadcast_txid = getattr(taker, "txid", None)
                if isinstance(broadcast_txid, str) and broadcast_txid:
                    logger.warning("tumbler phase {} failed after broadcast", phase.index)
                    result = broadcast_txid
            if result is None:
                taker_reason = getattr(taker, "last_failure_reason", None)
                taker_state = getattr(taker, "state", None)
                detail = (
                    f": {taker_reason}" if isinstance(taker_reason, str) and taker_reason else ""
                )
                raise TakerPhaseError(
                    "CoinJoin did not broadcast: taker returned no txid "
                    f"(state={taker_state!s}; see taker logs above for the cause{detail})"
                )
            if isinstance(result, str):
                phase.txid = result
            else:
                # Defensive: some fakes return an object with a .txid attribute.
                txid = getattr(result, "txid", None)
                if isinstance(txid, str):
                    phase.txid = txid
            # Capture public identities from the makers in the broadcast. Fall
            # back to nickname keys for older takers that do not expose bond
            # identities.
            used_keys = getattr(taker, "last_used_maker_keys", None)
            if isinstance(used_keys, set) and used_keys:
                self._set_previous_phase_maker_keys(used_keys)
            else:
                used_nicks = getattr(taker, "last_used_nicks", None)
                if isinstance(used_nicks, set) and used_nicks:
                    self._set_previous_phase_maker_keys(
                        maker_nick_selection_key(nick) for nick in used_nicks
                    )
                else:
                    # Successful phase but no identity info: clear stale state.
                    self._set_previous_phase_maker_keys(())
        finally:
            await self._teardown_taker()

    def _raise_if_stopped(self) -> None:
        if self._stop_requested.is_set():
            raise _StopRequestedError()

    def _set_previous_phase_maker_keys(self, keys: Any) -> None:
        """Keep the in-memory selection penalty and persisted resume state aligned."""
        self._previous_phase_maker_keys = {key for key in keys if isinstance(key, str)}
        self.plan.previous_phase_maker_keys = sorted(self._previous_phase_maker_keys)

    async def _resolve_amount(self, phase: TakerCoinjoinPhase, taker: Any | None = None) -> int:
        """Resolve phase amount in satoshis.

        ``TakerCoinjoinPhase`` exposes either an absolute ``amount`` (sats) or
        an ``amount_fraction`` of the mixdepth's CoinJoin-selectable capacity.
        Resolve immediately before dispatch using the same confirmation,
        fidelity-bond, lock, and md0 rules as automatic taker selection.
        """
        if phase.amount is not None:
            return phase.amount
        fraction = phase.amount_fraction
        assert fraction is not None  # guaranteed by TakerCoinjoinPhase validator
        if fraction == 0.0:
            # Sweep sentinel: Taker.do_coinjoin treats amount=0 as sweep.
            return 0
        config = getattr(taker, "config", None)
        min_confirmations = int(getattr(config, "taker_utxo_age", 0))
        reserved = self.ctx.wallet_service.get_locked_input_outpoints()
        balance = await self.ctx.wallet_service.get_coinjoin_balance(
            phase.mixdepth,
            min_confirmations=min_confirmations,
            exclude=reserved,
        )
        amount = int(int(balance) * fraction)
        if phase.rounding_sigfigs is not None and amount > 0:
            # Privacy: obfuscate the relationship between balance and CJ
            # amount by rounding to a few significant figures (matches the
            # reference ``rounding`` schedule entry).
            from tumbler.plan import round_to_significant_figures

            amount = round_to_significant_figures(amount, phase.rounding_sigfigs)
        return amount

    async def _resolve_destination(self, phase: TakerCoinjoinPhase) -> str:
        """Resolve the 'INTERNAL' sentinel to a concrete next-mixdepth address."""
        if phase.destination != "INTERNAL":
            return phase.destination
        next_mixdepth = (phase.mixdepth + 1) % self.ctx.wallet_service.mixdepth_count
        return self._get_internal_address(next_mixdepth)

    def _get_internal_address(self, mixdepth: int) -> str:
        """Allocate a durably reserved internal address for a tumbler output."""
        return str(self.ctx.wallet_service.get_new_internal_address(mixdepth))

    async def _teardown_taker(self) -> None:
        taker = self._active_taker
        self._active_taker = None
        if taker is None:
            return
        # Defense in depth: make sure any persisted input locks from a failed
        # round are released before the next attempt builds a fresh Taker.
        # A leaked lock would otherwise surface as "No eligible UTXOs ...
        # locked by another in-flight CoinJoin" until the lock TTL expires.
        with contextlib.suppress(Exception):
            release = getattr(taker, "release_input_locks", None)
            # ``TakerState`` is a StrEnum; compare by value so this module
            # stays decoupled from the taker package (mock takers included).
            if callable(release) and getattr(taker, "state", None) != "complete":
                release()
        try:
            # Prefer ``stop(close_wallet=False)`` when the taker supports it,
            # so we leave the shared wallet open for the next phase.
            stop = taker.stop
            try:
                await stop(close_wallet=False)
            except TypeError:
                # Back-compat with Takers that do not yet expose the kwarg;
                # fall back to manual teardown that mirrors ``stop`` minus
                # the ``wallet.close()`` call.
                await self._manual_taker_teardown(taker)
        except Exception:  # pragma: no cover - teardown best effort
            logger.error("taker teardown error")
            logger.bind(sensitive=True).exception("taker teardown error")

    async def _manual_taker_teardown(self, taker: Any) -> None:
        taker.running = False
        tasks = list(getattr(taker, "_background_tasks", []))
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if hasattr(taker, "_background_tasks"):
            taker._background_tasks.clear()
        directory_client = getattr(taker, "directory_client", None)
        if directory_client is not None:
            with contextlib.suppress(Exception):
                await directory_client.close_all()

    # -------------------------------------- maker session -------------------

    async def _run_maker_phase(self, phase: MakerSessionPhase) -> None:
        if self.ctx.maker_factory is None:
            raise RuntimeError(
                "plan contains a MakerSessionPhase but no maker_factory was provided"
            )
        maker = await self.ctx.maker_factory(phase)
        self._active_maker = maker
        start_task = asyncio.create_task(maker.start())
        try:
            deadline = _deadline(phase)
            last_served = phase.cj_served
            last_progress = _now()
            while True:
                if maker_finished(maker, phase, start_task):
                    break
                if self._stop_requested.is_set():
                    raise _StopRequestedError()
                if deadline is not None and _now() >= deadline:
                    break
                if phase.cj_served != last_served:
                    last_served = phase.cj_served
                    last_progress = _now()
                if (
                    phase.idle_timeout_seconds is not None
                    and (_now() - last_progress).total_seconds() >= phase.idle_timeout_seconds
                ):
                    logger.info(
                        "maker phase %s: idle timeout (%.1fs) reached with %d cj served",
                        phase.index,
                        phase.idle_timeout_seconds,
                        phase.cj_served,
                    )
                    break
                await self.ctx.sleep(1.0)
        finally:
            await self._teardown_maker(start_task)
        # Surface start-task failures (e.g., Tor unavailable) as phase failure.
        if start_task.done() and not start_task.cancelled():
            exc = start_task.exception()
            if exc is not None:
                raise exc

    async def _teardown_maker(self, start_task: asyncio.Task[None]) -> None:
        maker = self._active_maker
        self._active_maker = None
        if maker is None:
            return
        try:
            await maker.stop()
        except Exception:
            logger.error("maker teardown error")
            logger.bind(sensitive=True).exception("maker teardown error")
        if not start_task.done():
            start_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await start_task

    # -------------------------------------- misc helpers -------------------

    async def _teardown_active(self) -> None:
        await self._teardown_taker()
        if self._active_maker is not None:
            # _run_maker_phase always wraps teardown itself, but a cancellation
            # raised between the factory and the try block would strand the
            # reference. Best-effort stop here.
            try:
                await self._active_maker.stop()
            except Exception:  # pragma: no cover
                logger.error("stray maker teardown failed")
                logger.bind(sensitive=True).exception("stray maker teardown failed")
            self._active_maker = None

    async def _wait_interruptibly(self, seconds: float) -> None:
        if seconds <= 0:
            return
        sleep_task: asyncio.Future[None] = asyncio.ensure_future(self.ctx.sleep(seconds))
        stop_task: asyncio.Task[bool] = asyncio.create_task(self._stop_requested.wait())
        waitables: set[asyncio.Future[Any]] = {sleep_task, stop_task}
        done, pending = await asyncio.wait(waitables, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        if stop_task in done and self._stop_requested.is_set():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await sleep_task
            raise _StopRequestedError()
        with contextlib.suppress(asyncio.CancelledError):
            await stop_task
        await sleep_task

    async def _wait_interruptibly_with_progress(self, seconds: float, *, label: str) -> None:
        """Sleep for ``seconds``, emitting a single start log with local ETA."""
        if seconds <= 0:
            return
        started = _now()
        eta = started + _td_from_seconds(seconds)
        eta_local = eta.astimezone() if eta.tzinfo is not None else eta
        logger.info(
            "tumbler: {} -- sleeping {:.0f}s (until {})",
            label,
            seconds,
            eta_local.isoformat(timespec="seconds"),
        )
        await self._wait_interruptibly(seconds)

    def _next_taker_phase_is_sweep(self, phase: Phase) -> bool:
        following = next(
            (
                p
                for p in self.plan.phases
                if p.index > phase.index and isinstance(p, TakerCoinjoinPhase)
            ),
            None,
        )
        return following is not None and following.is_sweep

    async def _wait_for_phase_confirmations(self, phase: Phase) -> None:
        """Wait for the phase's broadcast txid(s) to reach the confirmation gate.

        Raises ``_StopRequestedError`` if a stop is signalled while polling, and
        ``_ConflictedTransactionError`` once a conflicting transaction is as deep
        as the gate itself (Bitcoin Core reports that as negative confirmations).
        Silently returns if the gate is disabled, no callback is wired, or the
        phase produced no txids (e.g., a maker session).

        If the backend never returns a numeric confirmation count (e.g.
        neutrino, which cannot resolve arbitrary transactions by txid), the
        gate falls back to the inter-phase wait after
        ``confirmation_unknown_timeout`` seconds so the plan can keep
        progressing instead of stalling forever.
        """
        min_conf = self.ctx.min_confirmations_between_phases
        if self._next_taker_phase_is_sweep(phase):
            min_conf = max(min_conf, self.ctx.sweep_min_confirmations)
        if min_conf <= 0:
            return
        get_confirmations = self.ctx.get_confirmations
        if get_confirmations is None:
            return
        txids = _phase_txids(phase)
        if not txids:
            return
        poll_interval = self.ctx.confirmation_poll_interval
        progress_interval = self.ctx.confirmation_progress_log_interval
        unknown_timeout = self.ctx.confirmation_unknown_timeout
        for txid in txids:
            logger.bind(sensitive=True).info(
                "tumbler: waiting for txid {} to reach {} confirmations (polling every {:.0f}s)",
                txid,
                min_conf,
                poll_interval,
            )
            wait_started = _now()
            last_progress_log = wait_started
            ever_resolved = False
            poll_count = 0
            unknown_warned = False
            while True:
                if self._stop_requested.is_set():
                    raise _StopRequestedError()
                try:
                    confirmations = await get_confirmations(txid)
                except Exception:  # pragma: no cover - transient backend errors
                    logger.error("Confirmation lookup failed; retrying")
                    logger.bind(sensitive=True).exception(
                        "get_confirmations({}) failed; retrying", txid
                    )
                    confirmations = None
                poll_count += 1
                if confirmations is not None:
                    ever_resolved = True
                    if confirmations >= min_conf:
                        logger.bind(sensitive=True).info(
                            "tumbler: txid {} reached {} confirmations after {:.0f}s",
                            txid,
                            confirmations,
                            (_now() - wait_started).total_seconds(),
                        )
                        break
                    # A shallower conflict can still be undone by a reorg.
                    if confirmations <= -min_conf:
                        raise _ConflictedTransactionError()
                # Periodic progress log so the user can see the runner is
                # alive even when the backend is slow or silent.
                now = _now()
                elapsed = (now - wait_started).total_seconds()
                since_last_log = (now - last_progress_log).total_seconds()
                if progress_interval <= 0 or since_last_log >= progress_interval:
                    if confirmations is None:
                        logger.bind(sensitive=True).info(
                            "tumbler: txid {} still unresolved by backend "
                            "after {:.0f}s ({} polls); will keep polling",
                            txid,
                            elapsed,
                            poll_count,
                        )
                    else:
                        logger.bind(sensitive=True).info(
                            "tumbler: txid {} at {}/{} confirmations after {:.0f}s",
                            txid,
                            confirmations,
                            min_conf,
                            elapsed,
                        )
                    last_progress_log = now
                # Fallback: if the backend has *never* resolved this txid
                # (e.g. neutrino), break the gate after the configured
                # timeout so the plan can proceed to the inter-phase wait.
                if not ever_resolved and unknown_timeout > 0 and elapsed >= unknown_timeout:
                    if not unknown_warned:
                        logger.warning(
                            "tumbler: backend cannot resolve the confirmation gate; continuing "
                            "to the inter-phase wait"
                        )
                        logger.bind(sensitive=True).warning(
                            "tumbler: backend cannot resolve txid {} after "
                            "{:.0f}s ({} polls). The backend could not "
                            "confirm that the transaction exists; "
                            "continuing to the inter-phase wait without "
                            "the {}-confirmation gate. If your "
                            "backend supports get_transaction (Bitcoin Core "
                            "or mempool.space), confirmations would be "
                            "tracked normally.",
                            txid,
                            elapsed,
                            poll_count,
                            min_conf,
                        )
                        unknown_warned = True
                    break
                try:
                    await asyncio.wait_for(
                        self._stop_requested.wait(),
                        timeout=poll_interval,
                    )
                except TimeoutError:
                    continue
                raise _StopRequestedError()

    def _persist(self) -> None:
        save_plan(self.plan, self.ctx.data_dir)
        if self.ctx.on_state_changed is not None:
            try:
                self.ctx.on_state_changed(self.plan)
            except Exception:  # pragma: no cover
                logger.error("on_state_changed callback failed")
                logger.bind(sensitive=True).exception("on_state_changed callback failed")


# -- Small standalone helpers, exposed for test access -----------------------


class _StopRequestedError(Exception):
    """Internal sentinel raised when a cooperative stop is requested."""


class _ConflictedTransactionError(Exception):
    """Internal sentinel raised when a broadcast txid can no longer confirm."""


class TakerPhaseError(Exception):
    """Raised when a taker-coinjoin phase fails for a known, already-logged reason.

    Runner catches this without emitting a traceback: the taker itself has
    already logged the specific cause (e.g. "not enough compatible makers").
    """


def _now() -> datetime:
    return datetime.now(UTC)


def _phase_txids(phase: Phase) -> list[str]:
    """Return txids produced by a phase, if any."""
    if isinstance(phase, TakerCoinjoinPhase):
        return [phase.txid] if phase.txid else []
    # Maker sessions do not produce a single broadcast txid we control.
    return []


def _deadline(phase: MakerSessionPhase) -> datetime | None:
    if phase.duration_seconds is None:
        return None
    return _now().replace() + _td_from_seconds(phase.duration_seconds)


def _td_from_seconds(seconds: float) -> Any:
    from datetime import timedelta

    return timedelta(seconds=seconds)


def maker_finished(maker: Any, phase: MakerSessionPhase, start_task: asyncio.Task[None]) -> bool:
    """True if the maker's start task is already done or the cj target is met."""
    if start_task.done():
        return True
    if phase.target_cj_count is not None:
        served = int(getattr(maker, "coinjoins_completed", 0))
        phase.cj_served = served
        if served >= phase.target_cj_count:
            return True
    return False


_ = get_settings  # noqa: F841 - kept for future contexts that need it
