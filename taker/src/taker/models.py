"""
Taker data models for CoinJoin protocol state management.

Contains the state enum, session data, and phase result types
used throughout the CoinJoin protocol execution.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any

from jmcore.encryption import CryptoSession
from jmcore.models import Offer
from pydantic import ConfigDict, Field
from pydantic.dataclasses import dataclass


class TakerState(StrEnum):
    """Taker protocol states."""

    IDLE = "idle"
    FETCHING_ORDERBOOK = "fetching_orderbook"
    SELECTING_MAKERS = "selecting_makers"
    FILLING = "filling"
    AUTHENTICATING = "authenticating"
    BUILDING_TX = "building_tx"
    COLLECTING_SIGNATURES = "collecting_signatures"
    BROADCASTING = "broadcasting"
    COMPLETE = "complete"
    FAILED = "failed"
    CANCELLED = "cancelled"  # User cancelled the operation


@dataclass(config=ConfigDict(arbitrary_types_allowed=True))
class MakerSession:
    """Session data for a single maker."""

    nick: str
    offer: Offer
    utxos: list[dict[str, Any]] = Field(default_factory=list)
    cj_address: str = ""
    change_address: str = ""
    pubkey: str = ""  # Maker's NaCl public key (hex)
    auth_pubkey: str = ""  # Maker's EC auth public key from !ioauth (hex)
    crypto: CryptoSession | None = None  # Encryption session with this maker
    signature: dict[str, Any] | None = None
    responded_fill: bool = False
    responded_auth: bool = False
    responded_sig: bool = False
    supports_neutrino_compat: bool = False  # Supports extended UTXO metadata for Neutrino
    # True when the signed !pubkey body carried a field after the NaCl key. A
    # key-only body can be another signed message re-labelled, so it is not
    # trusted for !auth over a relayed channel (see BarePubkeyPolicy).
    pubkey_extended: bool = False
    # The !fill body last sent to this maker, which its !pubkey must answer.
    fill_request: str = ""
    fill_connection: object | None = Field(default=None, repr=False, exclude=True)
    pubkey_connection: object | None = Field(default=None, repr=False, exclude=True)
    # Communication channel used for this session (must be consistent throughout)
    # "direct" = peer-to-peer onion connection
    # "directory:<host>:<port>" = relayed through specific directory
    comm_channel: str = ""


@dataclass
class PhaseResult:
    """Result from a CoinJoin phase with failed maker tracking.

    Used to communicate phase outcomes and enable maker replacement logic.
    """

    success: bool
    failed_makers: list[str] = Field(default_factory=list)
    # Makers whose UTXOs could not be verified because the local backend was
    # unavailable. They are excluded for this round but must not be blacklisted.
    unavailable_makers: list[str] = Field(default_factory=list)
    # Sweep makers whose inputs the fixed fee budget cannot fund in this round.
    # They are excluded for this round but must not be blacklisted.
    over_budget_makers: list[str] = Field(default_factory=list)
    # Makers with a key-only !pubkey that the bare-pubkey policy would not
    # authenticate to in this round. Excluded for the round, never blacklisted:
    # a relay can provoke this, so persisting it would let it ban honest makers.
    unroutable_makers: list[str] = Field(default_factory=list)
    # Subset of failed_makers that never answered in this phase. A relay can
    # provoke silence, so these are excluded in-process but never persisted.
    silent_makers: list[str] = Field(default_factory=list)
    blacklist_error: bool = False  # True if any maker rejected due to blacklisted commitment
    # Subset of failed_makers that specifically rejected with a "blacklist" error.
    # Used so the taker can tell "minority blacklist rejection" (probably a lying
    # or out-of-sync maker -> ignore + replace the maker) from "majority blacklist
    # rejection" (commitment really is known -> rotate commitment).
    blacklist_makers: list[str] = Field(default_factory=list)
    # True once this auth pass has sent a PoDLE revelation to at least one maker.
    # Auth-stage replacements must use a fresh commitment after that point.
    podle_revealed: bool = False

    @property
    def needs_replacement(self) -> bool:
        """True if phase failed due to makers that can be replaced."""
        return not self.success and bool(
            self.failed_makers
            or self.unavailable_makers
            or self.over_budget_makers
            or self.unroutable_makers
        )
