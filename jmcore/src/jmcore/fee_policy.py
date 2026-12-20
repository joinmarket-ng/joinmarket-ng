"""Shared miner-fee policy for wallet transactions and CoinJoin participants."""

from __future__ import annotations

import math
import re
from inspect import isawaitable
from typing import Any, NamedTuple

from loguru import logger

from jmcore.bitcoin import encode_varint

DEFAULT_MAX_FEE_RATE_SAT_VB = 100.0
P2WPKH_OUTPUT_SCRIPT_SIZE = 22

_LOW_FEE_ERROR = re.compile(
    r"CoinJoin miner fee rate ([0-9]{1,16}\.[0-9]{1,8}) sat/vB is below required "
    r"([0-9]{1,16}\.[0-9]{1,8}) sat/vB"
)


def format_low_fee_error(fee_rate: float, minimum_fee_rate: float) -> str:
    """Return a human-readable !error with only the two fee-policy values."""
    return (
        f"CoinJoin miner fee rate {fee_rate:.4f} sat/vB is below required "
        f"{minimum_fee_rate:.4f} sat/vB"
    )


def parse_low_fee_error(message: object) -> tuple[float, float] | None:
    """Extract bounded numeric diagnostics without logging arbitrary peer text.

    Accept the current and earlier decimal precision. Full matching excludes
    identifiers, terminal escapes, and extra lines from ordinary INFO logs.
    """
    if not isinstance(message, str):
        return None
    match = _LOW_FEE_ERROR.fullmatch(message)
    if match is None:
        return None
    fee_rate, minimum_fee_rate = map(float, match.groups())
    if minimum_fee_rate <= 0 or fee_rate > minimum_fee_rate:
        return None
    return fee_rate, minimum_fee_rate


class MinimumFeeRateExceedsCapError(ValueError):
    """Raised when a required minimum fee rate exceeds the configured cap."""

    def __init__(self, *, source: str, fee_rate: float) -> None:
        self.source = source
        self.fee_rate = fee_rate
        super().__init__(f"Minimum fee rate from {source} exceeds the configured maximum fee rate")


class MinimumFeeRate(NamedTuple):
    """Resolved minimum fee rate and the policy source that set it.

    ``source`` is a phrase for user-facing messages, or ``None`` when no source
    imposes a positive minimum.
    """

    rate: float
    source: str | None


def estimate_p2wpkh_vsize(num_inputs: int, num_outputs: int) -> int:
    """Return the conservative P2WPKH virtual-size estimate used by CoinJoin."""
    return num_inputs * 68 + num_outputs * 31 + 11


def output_script_extra_vsize(script: bytes) -> int:
    """Return the vbytes an output with ``script`` adds over a P2WPKH output."""
    return len(encode_varint(len(script))) + len(script) - (1 + P2WPKH_OUTPUT_SCRIPT_SIZE)


def fee_rate_meets_minimum(fee: int, vsize: int, minimum_fee_rate: float) -> bool:
    """Check whether an integer fee meets the exact minimum fee rate."""
    return fee >= 0 and vsize > 0 and fee >= minimum_fee_rate * vsize


def _is_valid_fee_rate(value: object, *, allow_zero: bool = False) -> bool:
    """Return whether a fee rate is finite and positive (or explicitly zero)."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and (value >= 0 if allow_zero else value > 0)
    )


def validate_min_fee_block_target(value: int) -> int:
    """Accept a confirmation target or -1 to disable the estimator floor."""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not (value == -1 or 1 <= value <= 1008)
    ):
        raise ValueError("Minimum fee block target must be -1 or between 1 and 1008")
    return value


async def resolve_min_fee_rate(
    backend: Any,
    *,
    block_target: int,
    max_fee_rate: float,
    static_floor: float = 0.0,
) -> MinimumFeeRate:
    """Resolve the highest available fee floor and name the source that set it.

    A block target of -1 skips estimation but still honors the local mempool
    minimum. With no positive source, return zero rather than inventing a floor.
    """
    if not _is_valid_fee_rate(static_floor, allow_zero=True):
        raise ValueError("Minimum fee static floor must be a finite nonnegative sat/vB value")
    if not _is_valid_fee_rate(max_fee_rate):
        raise ValueError("Maximum fee rate must be a finite positive sat/vB value")
    validate_min_fee_block_target(block_target)
    sources: list[tuple[str, float, str]] = []
    if static_floor > 0:
        sources.append(("static floor", static_floor, "the configured min_fee_rate_sat_vb floor"))

    try:
        mempool_minimum = await backend.get_mempool_min_fee()
        if mempool_minimum is not None:
            if _is_valid_fee_rate(mempool_minimum):
                sources.append(
                    (
                        "mempool minimum",
                        mempool_minimum,
                        "the local node's mempool minimum fee (mempoolminfee)",
                    )
                )
            else:
                logger.warning("Ignoring invalid local mempool minimum fee rate")
    except Exception as exc:
        logger.warning(f"Could not resolve local mempool minimum fee rate: {exc}")

    if block_target != -1:
        try:
            can_estimate = backend.can_estimate_fee()
            if isawaitable(can_estimate):
                can_estimate = await can_estimate
            if can_estimate:
                estimate = await backend.estimate_fee(block_target)
                if _is_valid_fee_rate(estimate):
                    sources.append(
                        (
                            "backend estimate",
                            estimate,
                            f"the fee estimate for a {block_target}-block target "
                            "(min_fee_block_target, -1 disables it)",
                        )
                    )
                else:
                    logger.warning("Ignoring invalid fee estimate for minimum miner-fee policy")
        except Exception as exc:
            logger.warning(f"Could not resolve fee estimate for minimum miner-fee policy: {exc}")

    if not sources:
        logger.debug("No source imposes a minimum CoinJoin miner fee rate")
        return MinimumFeeRate(0.0, None)
    source, minimum_fee_rate, description = max(sources, key=lambda entry: entry[1])
    if minimum_fee_rate > max_fee_rate:
        raise MinimumFeeRateExceedsCapError(source=source, fee_rate=minimum_fee_rate)
    logger.debug(
        "Minimum CoinJoin miner fee rate: {:.4f} sat/vB from {} (block target {})",
        minimum_fee_rate,
        source,
        block_target,
    )
    return MinimumFeeRate(minimum_fee_rate, description)
