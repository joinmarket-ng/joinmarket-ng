"""Pydantic request/response models for the wallet daemon API.

All models match the schemas defined in the reference JoinMarket OpenAPI spec
(jm-wallet-rpc.yaml) to ensure JAM compatibility.
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, SecretStr, model_validator


def is_utf8_encodable(value: str) -> bool:
    """Return whether ``value`` can appear in a response or a token."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _validate_wallet_name(value: str) -> str:
    """Require a single filename so wallet paths cannot escape wallets/."""
    if not value or value in {".", ".."} or "/" in value or "\\" in value or "\x00" in value:
        raise ValueError("walletname must be a single non-empty filename")
    if not is_utf8_encodable(value):
        raise ValueError("walletname must be valid Unicode")
    return value


WalletName = Annotated[str, AfterValidator(_validate_wallet_name)]

# ---------------------------------------------------------------------------
# Shared / Error
# ---------------------------------------------------------------------------


class ErrorMessage(BaseModel):
    """Standard error response body."""

    message: str = ""


# ---------------------------------------------------------------------------
# Token / Auth
# ---------------------------------------------------------------------------


class TokenRequest(BaseModel):
    """POST /api/v1/token request."""

    grant_type: str
    refresh_token: str


class TokenResponse(BaseModel):
    """Token issuance response (used by create, unlock, recover, refresh)."""

    walletname: str = ""
    token: str
    token_type: str = "bearer"
    expires_in: int = 1800
    scope: str = ""
    refresh_token: str


# ---------------------------------------------------------------------------
# Wallet lifecycle
# ---------------------------------------------------------------------------


class CreateWalletRequest(BaseModel):
    """POST /api/v1/wallet/create request."""

    walletname: WalletName
    password: str
    bip39_passphrase: SecretStr = Field(default_factory=lambda: SecretStr(""))
    wallettype: str = "sw-fb"


class CreateWalletResponse(BaseModel):
    """Response for wallet create and recover."""

    walletname: str
    seedphrase: str
    token: str
    token_type: str = "bearer"
    expires_in: int = 1800
    scope: str = ""
    refresh_token: str


class RecoverWalletRequest(BaseModel):
    """POST /api/v1/wallet/recover request."""

    walletname: WalletName
    password: str
    bip39_passphrase: SecretStr = Field(default_factory=lambda: SecretStr(""))
    wallettype: str = "sw-fb"
    seedphrase: str
    scan_range: int | None = Field(
        default=None,
        ge=1,
        le=10_000,
        description=(
            "Regular address indices to import per branch during descriptor-backend recovery. "
            "Widen-only: values below the configured [wallet].scan_range are "
            "raised to it, so legacy gaplimit-style values cannot shrink "
            "coverage."
        ),
    )


class UnlockWalletRequest(BaseModel):
    """POST /api/v1/wallet/{walletname}/unlock request."""

    password: str
    bip39_passphrase: SecretStr = Field(default_factory=lambda: SecretStr(""))


class UnlockWalletResponse(BaseModel):
    """Response for wallet unlock."""

    walletname: str
    token: str
    token_type: str = "bearer"
    expires_in: int = 1800
    scope: str = ""
    refresh_token: str


class ChangePasswordRequest(BaseModel):
    """POST /api/v1/wallet/{walletname}/changepassword request."""

    password: SecretStr = Field(description="The current wallet-file password.")
    new_password: SecretStr = Field(min_length=1)


class ChangePasswordResponse(BaseModel):
    """Response for wallet password change."""

    walletname: str


class DeleteWalletRequest(BaseModel):
    """POST /api/v1/wallet/{walletname}/delete request."""

    password: SecretStr = Field(description="The current wallet-file password.")
    bip39_passphrase: SecretStr = Field(
        default=SecretStr(""), description="The BIP39 passphrase, for wallets that use one."
    )
    dry_run: bool = Field(
        default=True, description="Only report what would be deleted. Set false to delete."
    )
    delete_history: bool = Field(
        default=False, description="Also delete this wallet's rows from the CoinJoin history."
    )
    delete_bond_registry: bool = Field(
        default=False, description="Also delete this wallet's fidelity-bond registry entries."
    )


class DeleteWalletResponse(BaseModel):
    """Response for wallet deletion, or its dry run."""

    walletname: str
    dry_run: bool
    fingerprint: str | None = Field(
        description="Null for an older wallet file that does not say which wallet it holds."
    )
    files: list[str] = Field(
        description="Files deleted, or that would be deleted, with the wallet file last."
    )
    possibly_shared_with: list[str] = Field(
        description=(
            "Other wallet files that hold, or may hold, the same wallet. Not checked when "
            "fingerprint is null."
        )
    )
    state_kept: bool = Field(
        description=(
            "Whether labels, history, bond registry entries, scan state and Neutrino watches "
            "are kept, because possibly_shared_with is not empty or fingerprint is null."
        )
    )
    neutrino_watches_removed: int = 0
    history_entries: int = 0
    bond_entries: int = 0


class LockWalletResponse(BaseModel):
    """Response for wallet lock."""

    walletname: str
    already_locked: bool


class ListWalletsResponse(BaseModel):
    """Response for GET /api/v1/wallet/all."""

    wallets: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Wallet info / display
# ---------------------------------------------------------------------------


class GetInfoResponse(BaseModel):
    """Response for GET /api/v1/getinfo."""

    version: str
    backend: str


class SessionResponse(BaseModel):
    """Response for GET /api/v1/session."""

    session: bool
    maker_running: bool
    coinjoin_in_process: bool
    schedule: list[list[str | int | float]] | None = None
    wallet_name: str = ""
    offer_list: list[dict[str, str | int | float]] | None = None
    nickname: str | None = None
    rescanning: bool = False
    block_height: int | None = None
    descriptor_wallet_name: str | None = None
    broadcast_policy: str | None = None
    broadcast_method: str | None = None
    broadcast_fallback_reason: str | None = None


class WalletDisplayEntry(BaseModel):
    """A single address entry in the wallet display."""

    hd_path: str
    address: str
    amount: str
    available_balance: str = "0.00000000"
    status: str = ""
    label: str = ""
    extradata: str = ""


class WalletDisplayBranch(BaseModel):
    """A branch (external/internal/bond) within an account."""

    branch: str
    balance: str
    available_balance: str = "0.00000000"
    entries: list[WalletDisplayEntry] = Field(default_factory=list)


class WalletDisplayAccount(BaseModel):
    """A single account (mixdepth) in the wallet display."""

    account: str
    account_balance: str
    available_balance: str = "0.00000000"
    branches: list[WalletDisplayBranch] = Field(default_factory=list)


class WalletInfo(BaseModel):
    """The walletinfo object within the display response."""

    wallet_name: str = "JM wallet"
    total_balance: str = "0.00000000"
    available_balance: str = "0.00000000"
    accounts: list[WalletDisplayAccount] = Field(default_factory=list)


class WalletDisplayResponse(BaseModel):
    """Response for GET /api/v1/wallet/{walletname}/display."""

    walletname: str
    walletinfo: WalletInfo


# ---------------------------------------------------------------------------
# Addresses
# ---------------------------------------------------------------------------


class GetAddressResponse(BaseModel):
    """Response for new address / timelock address requests."""

    address: str


# ---------------------------------------------------------------------------
# UTXOs
# ---------------------------------------------------------------------------


class UTXOEntry(BaseModel):
    """A single UTXO in the listutxos response."""

    utxo: str  # "txid:vout"
    address: str
    path: str
    label: str = ""
    value: int
    tries: int = 0
    tries_remaining: int = 3
    external: bool = False
    mixdepth: int
    confirmations: int
    frozen: bool = False
    # Present only for timelocked fidelity bond UTXOs. Formatted as the legacy
    # joinmarket-clientserver UTC datetime string (e.g. "2025-06-01 00:00:00")
    # so JAM (which keys fidelity-bond detection off a truthy ``locktime``)
    # treats the UTXO as a bond. Regular UTXOs omit the field entirely.
    locktime: str | None = None


class ListUtxosResponse(BaseModel):
    """Response for GET /api/v1/wallet/{walletname}/utxos."""

    utxos: list[UTXOEntry] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Transaction history
# ---------------------------------------------------------------------------


class HistoryEntry(BaseModel):
    """A single CoinJoin/spend record from the wallet history (history.csv).

    Mirrors ``jmwallet.history.TransactionHistoryEntry``; surfaced read-only so
    frontends can display past activity (maker earnings, taker spends, sends).
    """

    timestamp: str
    completed_at: str = ""
    confirmed_at: str = ""
    role: Literal["maker", "taker", "send", "deposit"] = "taker"
    success: bool = True
    failure_reason: str = ""
    confirmations: int = 0
    txid: str = ""
    amount: int = 0
    cj_amount: int | None = None
    peer_count: int | None = None
    counterparty_nicks: str = ""
    fee_received: int = 0
    txfee_contribution: int = 0
    total_maker_fees_paid: int = 0
    mining_fee_paid: int = 0
    net_fee: int = 0
    source_mixdepth: int | None = None
    destination_address: str = ""
    change_address: str = ""
    utxos_used: str = ""
    broadcast_method: str = ""
    broadcast_policy: str = ""
    broadcast_fallback_reason: str = ""
    network: str = ""
    # "protocol" for rows recorded at protocol time (authoritative);
    # "onchain" for rows reconstructed from blockchain data after a seed
    # import (best-effort guesses).
    source: Literal["protocol", "onchain"] = "protocol"


class WalletHistoryResponse(BaseModel):
    """Response for GET /api/v1/wallet/{walletname}/history.

    ``history`` is ordered most-recent first.
    """

    history: list[HistoryEntry] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Seed
# ---------------------------------------------------------------------------


class GetSeedResponse(BaseModel):
    """Response for GET /api/v1/wallet/{walletname}/getseed."""

    seedphrase: str


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------


class TxInput(BaseModel):
    """A transaction input."""

    outpoint: str
    scriptSig: str = ""
    nSequence: int = 4294967295
    witness: str = ""


class TxOutput(BaseModel):
    """A transaction output."""

    value_sats: int
    scriptPubKey: str
    address: str


class TxInfo(BaseModel):
    """Full transaction information."""

    hex: str
    inputs: list[TxInput] = Field(default_factory=list)
    outputs: list[TxOutput] = Field(default_factory=list)
    txid: str
    nLockTime: int = 0
    nVersion: int = 2
    # Confirmation count when known (set by the transaction monitor: ``0`` while
    # in the mempool, >=1 once mined). ``None`` for a freshly broadcast tx.
    confirmations: int | None = None


#: Hard upper bound for satoshi amounts: 21M BTC * 1e8 sat/BTC.
#: Used to reject impossible amounts at the API boundary so downstream code
#: (which uses ``int.to_bytes(8, ...)`` for serialization) never crashes on
#: out-of-range values.
MAX_MONEY_SATS = 21_000_000 * 100_000_000


class DirectSendRequest(BaseModel):
    """POST /api/v1/wallet/{walletname}/taker/direct-send request.

    ``amount_sats`` is the amount to send in satoshis; ``0`` means sweep the
    entire mixdepth. ``mixdepth`` is the source account index.

    ``input_utxos`` is an optional explicit list of ``"txid:vout"`` strings
    (issue #587). When given, exactly those UTXOs are spent and automatic
    coin selection is skipped entirely, including for sweeps
    (``amount_sats: 0`` + ``input_utxos`` sweeps only the listed inputs).
    Every listed UTXO must already be unfrozen and belong to ``mixdepth``;
    anything unusable is rejected with a reason rather than falling back to
    automatic selection. Omit the field (the default) to keep the previous
    auto-selecting behavior; an explicit empty list is always an error.

    ``rbf`` controls BIP125 replacement signaling and defaults to ``True``.
    Set it to ``False`` to retain anti-fee-sniping locktime without opting in
    to replacement.

    ``txfee`` sets the miner fee for this send only, with the reference
    ``[POLICY] tx_fees`` semantics: ``1``-``1000`` is a block confirmation
    target, anything above is a rate in sat/kvB (``5000`` is 5 sat/vB). It
    takes precedence over a ``configset`` ``tx_fees`` value. Omit it or send
    ``0`` to use the configured fee policy. A value beyond the money supply
    is rejected here rather than silently falling back to the configured
    policy, so an explicit fee is never replaced by a different one.
    """

    mixdepth: int = Field(..., ge=0)
    amount_sats: int = Field(..., ge=0, le=MAX_MONEY_SATS)
    destination: str
    txfee: int | None = Field(default=None, ge=0, le=MAX_MONEY_SATS)
    input_utxos: list[str] | None = None
    rbf: bool = True


class DirectSendResponse(BaseModel):
    """Response for direct-send."""

    txinfo: TxInfo


# ---------------------------------------------------------------------------
# Coinjoin / Taker
# ---------------------------------------------------------------------------


class DoCoinjoinRequest(BaseModel):
    """POST /api/v1/wallet/{walletname}/taker/coinjoin request.

    ``counterparties`` is the number of makers requested in the coinjoin;
    the lower bound of 2 matches the minimum the taker protocol can run with,
    and the upper bound prevents a malformed request from triggering large
    allocations / long-running RPC under the auth boundary.

    ``input_utxos`` is an optional explicit list of ``"txid:vout"`` strings.
    When given, the CoinJoin spends exactly those UTXOs. Omit the field to
    preserve automatic coin selection.

    ``txfee`` sets the miner fee for this CoinJoin only, with the same
    semantics and bounds as on ``DirectSendRequest``: ``1``-``1000`` is a
    block target, anything above is a rate in sat/kvB. It takes precedence
    over a ``configset`` ``tx_fees`` value; omit it or send ``0`` to use the
    configured fee policy.
    """

    mixdepth: int = Field(..., ge=0)
    amount_sats: int = Field(..., ge=0, le=MAX_MONEY_SATS)
    counterparties: int = Field(..., ge=2, le=20)
    destination: str
    txfee: int | None = Field(default=None, ge=0, le=MAX_MONEY_SATS)
    input_utxos: list[str] | None = None


class DoCoinjoinResponse(BaseModel):
    """POST /api/v1/wallet/{walletname}/taker/coinjoin response (202).

    ``run_id`` is an opaque identifier for the run this request started. It
    matches ``TakerStatusResponse.run_id`` for as long as ``taker/status``
    reports this run, so a caller can tell its own run apart from an earlier
    or later one without comparing request times (issue #676).
    """

    run_id: str


class TakerStatusResponse(BaseModel):
    """GET /api/v1/wallet/{walletname}/taker/status response.

    Reports the outcome of the most recent single-shot ``taker/coinjoin``
    call (or the live one, while ``running`` is true), mirroring the
    status/txid/error shape of ``TumblerPhaseResponse`` so a caller has
    real evidence of what happened instead of inferring it from wallet-level
    side effects such as a changed utxo set (issue #627).

    ``status`` is a ``TakerState`` value (e.g. ``"complete"``, ``"failed"``,
    ``"cancelled"``, ``"broadcasting"``) or ``None`` if no taker run has
    happened yet this session. A ``txid`` being present does not by itself
    mean the CoinJoin is final: check ``status == "complete"`` for a good
    broadcast, and confirmation status separately via the wallet history.

    Even ``status == "complete"`` is not on its own a verified broadcast: with
    a peer policy that allows delivery without local mempool access (e.g.
    ``broadcast_method`` starting with ``"makers-unverified:"``), the taker
    reports completion once a maker accepted delivery, not once it has
    confirmed the tx is actually in the mempool. Check ``broadcast_method``
    to tell the two apart before wording a success message.

    ``run_id`` is the opaque id ``taker/coinjoin`` returned for the run being
    reported, or ``None`` if no taker run has happened yet this session. Match
    it against the id of your own request before treating the rest of the
    response as that request's outcome.
    """

    running: bool
    status: str | None = None
    txid: str | None = None
    error: str | None = None
    broadcast_method: str | None = None
    run_id: str | None = None


class TumblerPlanRequest(BaseModel):
    """POST /api/v1/wallet/{walletname}/tumbler/plan request.

    Destinations are the external bitcoin addresses the tumble should
    ultimately sweep funds to; order is significant (first destination
    maps to the first non-empty landing mixdepth). ``parameters`` lets
    the caller override the builder defaults; omit for sensible knobs.
    ``force`` overrides a pending-only plan on disk; plans that are
    ``RUNNING`` in the daemon are always protected (stop first).
    """

    destinations: list[str] = Field(..., min_length=1)
    parameters: dict[str, object] | None = None
    force: bool = False


class TumblerPhaseResponse(BaseModel):
    """A single phase rendered for the API. Keeps the discriminator flat."""

    kind: str
    index: int
    status: str
    wait_seconds: float
    started_at: str | None = None
    finished_at: str | None = None
    error: str | None = None
    # Optional variant fields; only the ones relevant to ``kind`` are populated.
    mixdepth: int | None = None
    amount: int | None = None
    amount_fraction: float | None = None
    counterparty_count: int | None = None
    destination: str | None = None
    txid: str | None = None
    duration_seconds: float | None = None
    target_cj_count: int | None = None
    idle_timeout_seconds: float | None = None
    cj_served: int | None = None
    attempt_count: int | None = None


class TumblerPlanResponse(BaseModel):
    """Response body returned by tumbler plan / status endpoints."""

    plan_id: str
    wallet_name: str
    status: str
    destinations: list[str]
    current_phase: int
    phases: list[TumblerPhaseResponse]
    created_at: str
    updated_at: str
    error: str | None = None
    # True iff the plan was found in ``RUNNING`` on disk but no runner is
    # live in the daemon; set by the status endpoint so the UI can flag it.
    stale: bool = False


# ---------------------------------------------------------------------------
# Maker
# ---------------------------------------------------------------------------


class StartMakerRequest(BaseModel):
    """POST /api/v1/wallet/{walletname}/maker/start request.

    All fields are strings per the reference implementation.
    """

    txfee: str
    cjfee_a: str
    cjfee_r: str
    ordertype: str
    minsize: str


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


class ConfigGetRequest(BaseModel):
    """POST /api/v1/wallet/{walletname}/configget request."""

    section: str
    field: str


class ConfigGetResponse(BaseModel):
    """Response for configget."""

    configvalue: str


class ConfigSetRequest(BaseModel):
    """POST /api/v1/wallet/{walletname}/configset request."""

    section: str
    field: str
    value: str


# ---------------------------------------------------------------------------
# Freeze
# ---------------------------------------------------------------------------


class FreezeRequest(BaseModel):
    """POST /api/v1/wallet/{walletname}/freeze request.

    Note: the field name uses a hyphen in the reference API JSON.
    We use Field(alias=...) to handle this.
    """

    utxo_string: str = Field(alias="utxo-string")
    freeze: bool

    model_config = {"populate_by_name": True}


class FreezeBatchEntry(BaseModel):
    """One entry of a POST /api/v1/wallet/{walletname}/freeze-batch request.

    Same field name and hyphenated wire alias as :class:`FreezeRequest`, so a
    caller migrating from one-at-a-time calls to a batch just wraps the same
    entries in a list.
    """

    utxo_string: str = Field(alias="utxo-string")
    freeze: bool

    model_config = {"populate_by_name": True}


class FreezeBatchRequest(BaseModel):
    """POST /api/v1/wallet/{walletname}/freeze-batch request (issue #596).

    Applies every entry atomically: either the whole batch lands or, if any
    entry is invalid, none of it does. An empty list and a repeated outpoint
    are both rejected outright rather than treated as a partial no-op, since
    a duplicate has no well-defined outcome (list order alone would decide
    it) and an empty list is more likely a client bug than "no preference".
    """

    entries: list[FreezeBatchEntry] = Field(..., min_length=1, max_length=500)


# ---------------------------------------------------------------------------
# Commitment history
# ---------------------------------------------------------------------------


class CommitmentHistoryRequest(BaseModel):
    """POST /api/v1/wallet/{walletname}/commitment-history request.

    Exactly one field must be given.
    """

    commitments_json: str | None = Field(
        default=None,
        description=(
            "Unmodified text of the wallet's complete, trusted commitments.json. "
            "Its entries are added to the existing history."
        ),
    )
    never_attempted_coinjoin: Literal[True] | None = Field(
        default=None,
        description=(
            "The user's explicit confirmation that this wallet has never attempted a "
            "CoinJoin as a taker, in any software, including failed attempts."
        ),
    )

    @model_validator(mode="after")
    def _require_exactly_one(self) -> CommitmentHistoryRequest:
        if (self.commitments_json is None) == (self.never_attempted_coinjoin is None):
            raise ValueError("Provide either commitments_json or never_attempted_coinjoin")
        return self


class CommitmentHistoryResponse(BaseModel):
    """Whether the commitment history lets this wallet start CoinJoins as a taker."""

    status: Literal["ready", "missing", "unauthorized", "invalid"]


# ---------------------------------------------------------------------------
# Sign message
# ---------------------------------------------------------------------------


class SignMessageRequest(BaseModel):
    """POST /api/v1/wallet/{walletname}/signmessage request."""

    hd_path: str
    message: str


class SignMessageResponse(BaseModel):
    """Response for signmessage."""

    signature: str
    message: str
    address: str


# ---------------------------------------------------------------------------
# Rescan
# ---------------------------------------------------------------------------


class RescanBlockchainResponse(BaseModel):
    """Response for rescanblockchain."""

    walletname: str


class RescanInfoResponse(BaseModel):
    """Response for getrescaninfo."""

    rescanning: bool
    progress: float | None = None
    error: str | None = None


# ---------------------------------------------------------------------------
# Yield generator report
# ---------------------------------------------------------------------------


class YieldGenReportResponse(BaseModel):
    """Response for yieldgen/report."""

    yigen_data: list[str] = Field(default_factory=list)
