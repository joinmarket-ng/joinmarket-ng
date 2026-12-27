"""Wallet data endpoints: display, UTXOs, addresses, seed, freeze, config, rescan, sign."""

from __future__ import annotations

import asyncio
import base64
import calendar
import datetime
from collections.abc import Iterable
from typing import Any

from bitcointx.core.key import CKey  # type: ignore[import-not-found]
from fastapi import APIRouter, Depends
from loguru import logger
from pydantic import AliasChoices, BaseModel

from jmcore.protocol import UTXOMetadata
from jmwallet.history import get_address_history_types, get_used_addresses
from jmwallet.wallet.bond_registry import create_bond_info, load_registry, save_registry
from jmwallet.wallet.constants import FIDELITY_BOND_BRANCH
from jmwallet.wallet.models import UTXOInfo
from jmwalletd.deps import (
    get_daemon_state,
    get_optional_token,
    require_auth,
    require_wallet_match,
    require_wallet_session,
)
from jmwalletd.errors import (
    ActionNotAllowed,
    CommitmentHistoryConflict,
    ConfigNotPresent,
    InvalidRequestFormat,
    YieldGeneratorDataUnreadable,
)
from jmwalletd.models import (
    CommitmentHistoryRequest,
    CommitmentHistoryResponse,
    ConfigGetRequest,
    ConfigGetResponse,
    ConfigSetRequest,
    FreezeBatchRequest,
    FreezeRequest,
    GetAddressResponse,
    GetSeedResponse,
    HistoryEntry,
    ListUtxosResponse,
    RescanBlockchainResponse,
    RescanInfoResponse,
    SignMessageRequest,
    SignMessageResponse,
    UTXOEntry,
    WalletDisplayAccount,
    WalletDisplayBranch,
    WalletDisplayEntry,
    WalletDisplayResponse,
    WalletHistoryResponse,
    WalletInfo,
    YieldGenReportResponse,
)
from jmwalletd.state import DaemonState

router = APIRouter()

_CONFIG_SECRET_FIELDS = frozenset(
    {
        "password",
        "rpc_password",
        "rpcpassword",
        "rpc_url",
        "mnemonic_password",
        "bip39_passphrase",
        "neutrino_auth_token",
    }
)


def _config_response_value(field: str, value: Any, *, section: str) -> str:
    """Mask secret fields even when overrides bypass typed settings values."""
    if (
        field in _CONFIG_SECRET_FIELDS or (section == "NOTIFICATIONS" and field == "urls")
    ) and value:
        return "**********"
    return str(value)


def _format_bond_locktime(locktime: int | None) -> str | None:
    """Render a fidelity bond locktime as the legacy UTC datetime string.

    Matches joinmarket-clientserver's ``wallet_showutxos`` output
    (``datetime.utcfromtimestamp(0) + timedelta(seconds=locktime)``), e.g.
    ``"2025-06-01 00:00:00"``. Returns ``None`` for non-bond UTXOs so the field
    is omitted from the response.
    """
    if locktime is None:
        return None
    dt = datetime.datetime.fromtimestamp(locktime, tz=datetime.UTC)
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _available_balance(utxos: Iterable[UTXOInfo]) -> int:
    """Sum the coins that can be spent now: not frozen and not in a locked bond."""
    return sum(u.value for u in utxos if not u.frozen and not u.is_locked)


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/{walletname}/display
# ---------------------------------------------------------------------------
@router.get("/wallet/{walletname}/display", operation_id="displaywallet")
async def wallet_display(
    walletname: str,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> WalletDisplayResponse:
    """Return full wallet display with accounts, branches, and entries."""
    ws, _generation = require_wallet_session(state, token, walletname)
    rescanning, _progress = await state.live_rescan_status()
    require_wallet_session(state, token, walletname)
    if not rescanning:
        await ws.sync_with_registered_bonds()
        require_wallet_session(state, token, walletname)

    # Load history data so address statuses (cj-out, change, etc.) are
    # classified correctly.  Without this, all funded internal addresses
    # fall through to the "non-cj-change" default.
    used_addresses = get_used_addresses(state.data_dir, wallet_fingerprint=ws.wallet_fingerprint)
    history_addresses = get_address_history_types(
        state.data_dir,
        wallet_fingerprint=ws.wallet_fingerprint,
        preserve_flagged_roles=True,
    )

    accounts: list[WalletDisplayAccount] = []
    total_balance = 0
    total_available = 0

    for mixdepth in range(ws.mixdepth_count):
        # Not get_balance(): it leaves out frozen coins, which are still owned.
        utxos = await ws.get_utxos(mixdepth)
        require_wallet_session(state, token, walletname)
        account_balance = sum(u.value for u in utxos)
        account_available = _available_balance(utxos)
        total_balance += account_balance
        total_available += account_available

        # Build external and internal branches.
        branches: list[WalletDisplayBranch] = []
        branch_defs = [(0, "external addresses\tm/84'"), (1, "internal addresses\tm/84'")]
        for change, branch_label in branch_defs:
            address_infos = ws.get_address_info_for_mixdepth(
                mixdepth,
                change,
                used_addresses=used_addresses,
                history_addresses=history_addresses,
            )
            branch_balance = sum(ai.balance for ai in address_infos)
            branch_available = sum(_available_balance(ai.utxos) for ai in address_infos)

            entries: list[WalletDisplayEntry] = []
            for ai in address_infos:
                entries.append(
                    WalletDisplayEntry(
                        hd_path=ai.path,
                        address=ai.address,
                        amount=f"{ai.balance / 1e8:.8f}",
                        available_balance=f"{_available_balance(ai.utxos) / 1e8:.8f}",
                        status=ai.status,
                        label="",
                        extradata="",
                    )
                )

            branches.append(
                WalletDisplayBranch(
                    branch=f"{branch_label}/{mixdepth}'/{change}",
                    balance=f"{branch_balance / 1e8:.8f}",
                    available_balance=f"{branch_available / 1e8:.8f}",
                    entries=entries,
                )
            )

        accounts.append(
            WalletDisplayAccount(
                account=str(mixdepth),
                account_balance=f"{account_balance / 1e8:.8f}",
                available_balance=f"{account_available / 1e8:.8f}",
                branches=branches,
            )
        )

    return WalletDisplayResponse(
        walletname=walletname,
        walletinfo=WalletInfo(
            wallet_name="JM wallet",
            total_balance=f"{total_balance / 1e8:.8f}",
            available_balance=f"{total_available / 1e8:.8f}",
            accounts=accounts,
        ),
    )


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/{walletname}/utxos
# ---------------------------------------------------------------------------
@router.get("/wallet/{walletname}/utxos", operation_id="listutxos")
async def list_utxos(
    walletname: str,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> ListUtxosResponse:
    """List all UTXOs in the wallet."""
    ws, _generation = require_wallet_session(state, token, walletname)
    rescanning, _progress = await state.live_rescan_status()
    require_wallet_session(state, token, walletname)
    if not rescanning:
        await ws.sync_with_registered_bonds()
        require_wallet_session(state, token, walletname)
    utxo_entries: list[UTXOEntry] = []

    for mixdepth in range(ws.mixdepth_count):
        utxos = ws.utxo_cache.get(mixdepth, [])
        for u in utxos:
            utxo_entries.append(
                UTXOEntry(
                    utxo=u.outpoint,
                    address=u.address,
                    path=u.path,
                    label=u.label or "",
                    value=u.value,
                    tries=0,
                    tries_remaining=3,
                    external=False,
                    mixdepth=u.mixdepth,
                    confirmations=u.confirmations,
                    frozen=u.frozen,
                    locktime=_format_bond_locktime(u.locktime),
                )
            )

    return ListUtxosResponse(utxos=utxo_entries)


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/{walletname}/history
# ---------------------------------------------------------------------------
@router.get("/wallet/{walletname}/history", operation_id="wallethistory")
async def wallet_history(
    walletname: str,
    limit: int | None = None,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> WalletHistoryResponse:
    """Return the active wallet's CoinJoin/spend history (from history.csv).

    Entries are scoped to the active wallet's master fingerprint and returned
    most-recent first. Pass ``?limit=N`` to cap the number of entries. This is
    the same data the ``jm-wallet history`` CLI reads; it is read-only.
    """
    from jmwallet.history import read_history

    ws, _generation = require_wallet_session(state, token, walletname)

    entries = read_history(
        state.data_dir,
        limit=limit,
        wallet_fingerprint=ws.wallet_fingerprint,
    )

    _cj_roles = {"maker", "taker"}
    history = [
        HistoryEntry(
            timestamp=e.timestamp,
            completed_at=e.completed_at,
            confirmed_at=e.confirmed_at,
            role=e.role,
            success=e.success,
            failure_reason=e.failure_reason,
            confirmations=e.confirmations,
            txid=e.txid,
            amount=e.transfer_amount,
            cj_amount=e.cj_amount if (e.role in _cj_roles and e.cj_amount > 0) else None,
            peer_count=e.peer_count if e.role in _cj_roles else None,
            counterparty_nicks=e.counterparty_nicks if e.role in _cj_roles else "",
            fee_received=e.fee_received,
            txfee_contribution=e.txfee_contribution,
            total_maker_fees_paid=e.total_maker_fees_paid,
            mining_fee_paid=e.mining_fee_paid,
            net_fee=e.net_fee,
            source_mixdepth=e.source_mixdepth if e.role != "deposit" else None,
            destination_address=e.destination_address,
            change_address=e.change_address,
            utxos_used=e.utxos_used,
            broadcast_method=e.broadcast_method,
            broadcast_policy=e.broadcast_policy,
            broadcast_fallback_reason=e.broadcast_fallback_reason,
            network=e.network,
            source=e.source,
        )
        for e in entries
    ]
    return WalletHistoryResponse(history=history)


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/{walletname}/address/new/{mixdepth}
# ---------------------------------------------------------------------------
@router.get("/wallet/{walletname}/address/new/{mixdepth}", operation_id="getaddress")
async def get_new_address(
    walletname: str,
    mixdepth: str,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> GetAddressResponse:
    """Get a new receive address for the specified mixdepth."""
    ws, _generation = require_wallet_session(state, token, walletname)
    try:
        md = int(mixdepth)
    except ValueError as exc:
        raise InvalidRequestFormat(f"Invalid mixdepth: {mixdepth}") from exc

    if md < 0 or md >= ws.mixdepth_count:
        raise InvalidRequestFormat(f"Mixdepth {md} out of range (0-{ws.mixdepth_count - 1})")

    address = await ws.get_new_address_verified(md)
    require_wallet_session(state, token, walletname)
    return GetAddressResponse(address=address)


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/{walletname}/address/timelock/new/{lockdate}
# ---------------------------------------------------------------------------
@router.get(
    "/wallet/{walletname}/address/timelock/new/{lockdate}", operation_id="gettimelockaddress"
)
async def get_timelock_address(
    walletname: str,
    lockdate: str,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> GetAddressResponse:
    """Get a new timelocked (fidelity bond) address.

    The lockdate should be in YYYY-mm format (e.g., "2025-06").
    """
    ws, _generation = require_wallet_session(state, token, walletname)
    try:
        parts = lockdate.split("-")
        if len(parts) != 2:
            msg = "Expected YYYY-mm"
            raise ValueError(msg)
        year, month = int(parts[0]), int(parts[1])
        if month < 1 or month > 12:
            msg = "Month must be 1-12"
            raise ValueError(msg)
    except (ValueError, IndexError) as exc:
        msg = f"Invalid lockdate format: {lockdate}. Expected YYYY-mm."
        raise InvalidRequestFormat(msg) from exc

    # Convert lockdate to locktime (first day of the month as UNIX timestamp).
    dt = datetime.datetime(year, month, 1, tzinfo=datetime.UTC)
    locktime = calendar.timegm(dt.timetuple())

    # Each locktime maps to exactly one timenumber (BIP32 child index).
    # The reference JoinMarket implementation does not support multiple
    # addresses per locktime.
    from jmcore.timenumber import timestamp_to_timenumber

    timenumber = timestamp_to_timenumber(locktime)

    address = ws.get_fidelity_bond_address(timenumber, locktime)

    # Persist the bond to the registry so the maker can pick it up at startup.
    # Disable the legacy fallback so foreign bonds are never copied into this
    # wallet's per-wallet file on save (#492).
    registry = load_registry(state.data_dir, ws.wallet_fingerprint, allow_legacy_fallback=False)
    if not registry.get_bond_by_address(address):
        pubkey_hex = (
            ws.get_fidelity_bond_key(timenumber, locktime)
            .get_public_key_bytes(compressed=True)
            .hex()
        )
        witness_script = ws.get_fidelity_bond_script(timenumber, locktime)
        path = f"{ws.root_path}/0'/{FIDELITY_BOND_BRANCH}/{timenumber}"
        bond_info = create_bond_info(
            address=address,
            locktime=locktime,
            index=timenumber,
            path=path,
            pubkey_hex=pubkey_hex,
            witness_script=witness_script,
            network=ws.network,
        )
        registry.add_bond(bond_info)
        save_registry(registry, state.data_dir, ws.wallet_fingerprint)
        logger.debug(
            "Registered fidelity bond address {} (timenumber={}, locktime={}) in registry",
            address,
            timenumber,
            locktime,
        )

    return GetAddressResponse(address=address)


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/{walletname}/getseed
# ---------------------------------------------------------------------------
@router.get("/wallet/{walletname}/getseed", operation_id="getseed")
async def get_seed(
    walletname: str,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> GetSeedResponse:
    """Return the wallet's BIP39 mnemonic seed phrase."""
    require_wallet_session(state, token, walletname)
    if not state.wallet_mnemonic:
        raise ActionNotAllowed("Seed phrase is not available in daemon state.")
    return GetSeedResponse(seedphrase=state.wallet_mnemonic)


def _validate_outpoint_format(utxo_str: str) -> None:
    """Validate a ``txid:vout`` string, raising :class:`InvalidRequestFormat` on failure."""
    parts = utxo_str.split(":")
    if len(parts) != 2:
        raise InvalidRequestFormat(f"Invalid UTXO format: {utxo_str}. Expected txid:vout.")

    try:
        int(parts[1])
    except ValueError as exc:
        raise InvalidRequestFormat(f"Invalid vout in UTXO: {utxo_str}") from exc


def _validate_and_normalize_outpoint(utxo_str: str) -> tuple[str, int]:
    """Validate a ``txid:vout`` string and return its canonical identity.

    Stricter than :func:`_validate_outpoint_format`, and reuses
    :class:`jmcore.protocol.UTXOMetadata`'s validation (the same contract the
    rest of the protocol enforces) instead of a parallel, weaker
    reimplementation: the txid must be exactly 64 hex characters -- checked
    with ``binascii.unhexlify``, which (unlike ``bytes.fromhex``) rejects
    embedded whitespace, so a 64-character string that is actually fewer than
    32 real bytes padded with spaces is caught -- and the vout must fit the
    Bitcoin uint32 range (``0`` to ``0xFFFFFFFF``).

    Returns ``(lowercase_txid, vout)`` so callers can both deduplicate and
    build the same canonical ``"txid:vout"`` string the wallet's UTXO cache
    and metadata store use as their key. Freeze-batch normalizes to this
    before applying (not just for duplicate detection), because a
    wrongly-cased or zero-padded outpoint would otherwise be accepted,
    written to the metadata store under that literal key, and return success
    -- without ever touching the real cached UTXO, which is keyed by the
    canonical form.
    """
    parts = utxo_str.split(":")
    if len(parts) != 2:
        raise InvalidRequestFormat(f"Invalid UTXO format: {utxo_str}. Expected txid:vout.")

    txid, vout_str = parts
    try:
        vout = int(vout_str)
    except ValueError as exc:
        raise InvalidRequestFormat(f"Invalid vout in UTXO: {utxo_str}") from exc

    try:
        UTXOMetadata(txid=txid, vout=vout)
    except ValueError as exc:
        raise InvalidRequestFormat(f"Invalid UTXO {utxo_str}: {exc}") from exc

    return txid.lower(), vout


def _commitment_history_response(state: DaemonState) -> CommitmentHistoryResponse:
    from taker.podle_manager import commitment_history_status

    return CommitmentHistoryResponse(
        status=commitment_history_status(
            state.data_dir,
            mnemonic=state.wallet_mnemonic,
            passphrase=state.wallet_bip39_passphrase,
        )
    )


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/{walletname}/commitment-history
# ---------------------------------------------------------------------------
@router.get("/wallet/{walletname}/commitment-history", operation_id="getcommitmenthistory")
async def get_commitment_history(
    walletname: str,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> CommitmentHistoryResponse:
    """Report whether the commitment history lets this wallet start CoinJoins."""
    require_wallet_session(state, token, walletname)
    if not state.wallet_mnemonic:
        raise ActionNotAllowed("Seed phrase is not available in daemon state.")
    return _commitment_history_response(state)


# ---------------------------------------------------------------------------
# POST /api/v1/wallet/{walletname}/commitment-history
# ---------------------------------------------------------------------------
@router.post("/wallet/{walletname}/commitment-history", operation_id="setcommitmenthistory")
async def set_commitment_history(
    walletname: str,
    body: CommitmentHistoryRequest,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> CommitmentHistoryResponse:
    """Import this wallet's commitment history, or confirm that it never had one.

    Existing commitments are never removed, and no other wallet is authorized.
    """
    from taker.podle_manager import (
        CommitmentHistoryError,
        InvalidCommitmentImportError,
        confirm_commitment_history,
    )

    require_wallet_session(state, token, walletname)
    if not state.wallet_mnemonic:
        raise ActionNotAllowed("Seed phrase is not available in daemon state.")
    try:
        confirm_commitment_history(
            state.data_dir,
            mnemonic=state.wallet_mnemonic,
            passphrase=state.wallet_bip39_passphrase,
            history_json=body.commitments_json,
        )
    except InvalidCommitmentImportError as exc:
        raise InvalidRequestFormat(str(exc)) from exc
    except CommitmentHistoryError as exc:
        raise CommitmentHistoryConflict(str(exc)) from exc
    return _commitment_history_response(state)


# ---------------------------------------------------------------------------
# POST /api/v1/wallet/{walletname}/freeze
# ---------------------------------------------------------------------------
@router.post("/wallet/{walletname}/freeze", operation_id="freeze")
async def freeze_utxo(
    walletname: str,
    body: FreezeRequest,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> dict[str, str]:
    """Freeze or unfreeze a UTXO."""
    ws, _generation = require_wallet_session(state, token, walletname)
    if state.taker_running:
        raise ActionNotAllowed("Cannot freeze/unfreeze UTXOs while a coinjoin is in progress.")

    utxo_str = body.utxo_string
    _validate_outpoint_format(utxo_str)

    if body.freeze:
        ws.freeze_utxo(utxo_str)
    else:
        ws.unfreeze_utxo(utxo_str)

    return {}


# ---------------------------------------------------------------------------
# POST /api/v1/wallet/{walletname}/freeze-batch
# ---------------------------------------------------------------------------
@router.post("/wallet/{walletname}/freeze-batch", operation_id="freezebatch")
async def freeze_utxos_batch(
    walletname: str,
    body: FreezeBatchRequest,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> dict[str, str]:
    """Freeze and/or unfreeze several UTXOs in one atomic request (issue #596).

    Mixed directions are allowed in the same batch. Every entry is validated
    before anything is written; if any outpoint is malformed or repeated, the
    whole request is rejected and nothing on disk changes.
    """
    ws, _generation = require_wallet_session(state, token, walletname)
    if state.taker_running:
        raise ActionNotAllowed("Cannot freeze/unfreeze UTXOs while a coinjoin is in progress.")

    # Validate, dedupe, and canonicalize in one pass: normalizing here (rather
    # than deferring to the store) means the outpoint actually applied is the
    # same string the wallet's UTXO cache and metadata store already key on,
    # so a wrongly-cased or zero-padded request can't silently freeze nothing
    # while still reporting success.
    seen: set[tuple[str, int]] = set()
    normalized_entries: list[tuple[str, bool]] = []
    for entry in body.entries:
        txid, vout = _validate_and_normalize_outpoint(entry.utxo_string)
        if (txid, vout) in seen:
            raise InvalidRequestFormat(f"Duplicate UTXO in batch: {entry.utxo_string}")
        seen.add((txid, vout))
        normalized_entries.append((f"{txid}:{vout}", entry.freeze))

    try:
        ws.set_utxos_frozen(normalized_entries)
    except ValueError as exc:
        # Belt-and-braces: the store re-checks duplicates itself, so this
        # should be unreachable given the pre-check above.
        raise InvalidRequestFormat(str(exc)) from exc

    return {}


# ---------------------------------------------------------------------------
# POST /api/v1/wallet/{walletname}/configget
# ---------------------------------------------------------------------------

# Translation table for reference JoinMarket ``[POLICY]`` field names that
# differ in our Pydantic settings or live in a different sub-model.
_POLICY_FIELD_MAP: dict[str, tuple[str, str]] = {
    # reference_field -> (our_settings_attr, our_field_name)
    "tx_fees": ("wallet", "default_fee_block_target"),
    "tx_fees_factor": ("taker", "tx_fee_factor"),
    "max_cj_fee_abs": ("taker", "max_cj_fee_abs"),
    "max_cj_fee_rel": ("taker", "max_cj_fee_rel"),
    "max_sweep_fee_change": ("taker", "max_sweep_fee_change"),
    "minimum_makers": ("taker", "minimum_makers"),
    "gaplimit": ("wallet", "gap_limit"),
}

# Sensible defaults for fields the reference has but we don't model.
_POLICY_DEFAULTS: dict[str, str] = {}


@router.post("/wallet/{walletname}/configget", operation_id="configget")
async def config_get(
    walletname: str,
    body: ConfigGetRequest,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> ConfigGetResponse:
    """Read a config variable (in-memory override takes priority)."""
    require_wallet_session(state, token, walletname)
    section = body.section.upper()
    field_name = body.field.lower()

    # Check in-memory overrides first.
    if section in state.config_overrides and field_name in state.config_overrides[section]:
        return ConfigGetResponse(
            configvalue=_config_response_value(
                field_name, state.config_overrides[section][field_name], section=section
            )
        )

    # Fall back to the settings system.
    from jmcore.settings import get_settings

    try:
        settings = get_settings()

        # Special handling for POLICY fields that JAM requests.
        if section == "POLICY":
            if field_name in _POLICY_DEFAULTS:
                return ConfigGetResponse(configvalue=_POLICY_DEFAULTS[field_name])

            if field_name in _POLICY_FIELD_MAP:
                attr, real_field = _POLICY_FIELD_MAP[field_name]
                subsettings = getattr(settings, attr)
                value = getattr(subsettings, real_field)
                return ConfigGetResponse(configvalue=str(value))

        declared_field, value = _get_setting_value(settings, section, field_name)
        return ConfigGetResponse(
            configvalue=_config_response_value(declared_field, value, section=section)
        )
    except (AttributeError, KeyError) as exc:
        raise ConfigNotPresent(f"Config not found: [{section}] {field_name}") from exc


def _declared_field_name(model: type[BaseModel], name: str) -> str | None:
    """Resolve a declared settings field, including its accepted alias spellings."""
    if name in model.model_fields:
        return name
    for field_name, info in model.model_fields.items():
        alias = info.validation_alias
        if isinstance(alias, AliasChoices) and name in alias.choices:
            return field_name
    return None


def _get_setting_value(settings: Any, section: str, field: str) -> tuple[str, Any]:
    """Look up a config value from the settings hierarchy.

    Maps the reference implementation's config section names to our
    Pydantic settings structure. Only declared fields (or their alias
    spellings, such as ``wallet_with_passphrase``) are readable; the
    declared field name is returned so secret masking cannot be bypassed
    through an alias.
    """
    # Map reference section names to our settings attributes.
    section_map: dict[str, str] = {
        "POLICY": "wallet",
        "BLOCKCHAIN": "bitcoin",
        "TIMEOUT": "network",
        "LOGGING": "logging",
        "DAEMON": "network",
    }

    attr_name = section_map.get(section, section.lower())
    subsettings = getattr(settings, attr_name, None)
    if attr_name not in type(settings).model_fields or subsettings is None:
        msg = f"Unknown section: {section}"
        raise KeyError(msg)

    declared_field = _declared_field_name(type(subsettings), field)
    value = None if declared_field is None else getattr(subsettings, declared_field, None)
    if declared_field is None or value is None:
        msg = f"Unknown field: {field}"
        raise KeyError(msg)

    return declared_field, value


# ---------------------------------------------------------------------------
# POST /api/v1/wallet/{walletname}/configset
# ---------------------------------------------------------------------------
@router.post("/wallet/{walletname}/configset", operation_id="configsetting")
async def config_set(
    walletname: str,
    body: ConfigSetRequest,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> dict[str, str]:
    """Set a config variable (in-memory only, not persisted)."""
    require_wallet_session(state, token, walletname)
    section = body.section.upper()
    field_name = body.field.lower()

    if section not in state.config_overrides:
        state.config_overrides[section] = {}

    state.config_overrides[section][field_name] = body.value
    logger.info("Config override updated")
    return {}


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/{walletname}/rescanblockchain/{blockheight}
# ---------------------------------------------------------------------------
def _is_light_client_rescan(backend: Any) -> bool:
    """Light clients (Neutrino) rescan watched addresses instead of a Core wallet."""
    return (
        not hasattr(backend, "start_background_rescan")
        and not hasattr(backend, "rescan_blockchain")
        and getattr(backend, "supports_watch_address", False) is True
    )


def _supports_rescan(backend: Any) -> bool:
    return (
        hasattr(backend, "start_background_rescan")
        or hasattr(backend, "rescan_blockchain")
        or _is_light_client_rescan(backend)
    )


async def _run_light_client_rescan(state: DaemonState, blockheight: int) -> None:
    """Rescan a light-client (Neutrino) wallet's history from ``blockheight``.

    One server-side pass covers the regular addresses and all fidelity bond
    candidates, so bond discovery for imported wallets happens here rather
    than during recovery. The server reports no progress fraction.
    """
    ws = state.wallet_service
    # The post-unlock sync shares the backend; let it finish first so both do
    # not queue scans on the server. Its ``finally`` clears the daemon flags.
    sync_task = state._wallet_sync_task
    if sync_task is not None and not sync_task.done():
        await asyncio.wait({sync_task})
    state.rescanning = True
    state.rescan_progress = None

    await ws.rescan_light_client_history(blockheight)
    await ws.sync_with_registered_bonds()


async def _run_rescan(state: DaemonState, blockheight: int) -> None:
    """Drive a blockchain rescan and keep daemon-side progress up to date.

    The scan runs inside Bitcoin Core and is started again if Core stops during
    it, so the rescan is only reported as finished once it really is. If Core is
    already rescanning (e.g. after wallet recovery), the existing scan is
    tracked instead of surfacing RPC error -4.
    """
    ws = state.wallet_service
    backend = ws.backend

    def _on_progress(progress: float) -> None:
        state.rescan_progress = progress

    try:
        already = None
        if hasattr(backend, "get_rescan_status"):
            already = await backend.get_rescan_status()

        if already is not None and already.get("in_progress"):
            logger.info("Bitcoin Core is already rescanning; tracking the existing scan")
            await ws.wait_for_history_scan(_on_progress)
        elif hasattr(backend, "start_background_rescan"):
            if not await ws.start_history_rescan(blockheight):
                await ws.wait_for_history_scan(_on_progress)
        elif _is_light_client_rescan(backend):
            await _run_light_client_rescan(state, blockheight)
        else:
            await backend.rescan_blockchain(blockheight)
    except Exception as exc:
        state.rescan_error = str(exc)
        logger.error("Rescan failed")
        logger.bind(sensitive=True).exception("Rescan failed")
    finally:
        state.rescanning = False
        state.rescan_progress = 0.0
        # A rescan can make transactions the label reconstruction previously
        # failed to fetch available; let the next sync retry them.
        ws._label_reconstruction_attempted.clear()


@router.get("/wallet/{walletname}/rescanblockchain/{blockheight}", operation_id="rescanblockchain")
async def rescan_blockchain(
    walletname: str,
    blockheight: int,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> RescanBlockchainResponse:
    """Trigger a blockchain rescan from the given block height."""
    ws, _generation = require_wallet_session(state, token, walletname)
    backend = ws.backend

    if not _supports_rescan(backend):
        raise ActionNotAllowed("Rescan not supported by the current backend.")

    if state._rescan_task is not None and not state._rescan_task.done():
        logger.info("Rescan tracking task already active; returning existing operation")
        return RescanBlockchainResponse(walletname=walletname)

    # No await from here until the task exists, so a wallet lock either sees it
    # or has already invalidated this request's token.
    state.rescanning = True
    state.rescan_progress = None if _is_light_client_rescan(backend) else 0.0
    state.rescan_error = None

    # Keep a reference so the task is not garbage-collected mid-flight and
    # can be cancelled on wallet lock.
    state._rescan_task = asyncio.create_task(_run_rescan(state, blockheight))
    return RescanBlockchainResponse(walletname=walletname)


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/{walletname}/getrescaninfo
# ---------------------------------------------------------------------------
@router.get("/wallet/{walletname}/getrescaninfo", operation_id="getrescaninfo")
async def get_rescan_info(
    walletname: str,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> RescanInfoResponse:
    """Get rescan progress information (Bitcoin Core is the source of truth)."""
    require_wallet_session(state, token, walletname)
    rescanning, progress = await state.live_rescan_status()
    require_wallet_session(state, token, walletname)
    if rescanning:
        return RescanInfoResponse(rescanning=True, progress=progress)
    return RescanInfoResponse(rescanning=False, error=state.rescan_error)


# ---------------------------------------------------------------------------
# POST /api/v1/wallet/{walletname}/signmessage
# ---------------------------------------------------------------------------
@router.post("/wallet/{walletname}/signmessage", operation_id="signmessage")
async def sign_message(
    walletname: str,
    body: SignMessageRequest,
    _auth: dict[str, Any] = Depends(require_auth),
    _wallet: None = Depends(require_wallet_match),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> SignMessageResponse:
    """Sign a message with a wallet key at the given HD path."""
    ws, _generation = require_wallet_session(state, token, walletname)

    try:
        # Parse the HD path to derive the address, then get the key.
        # The hd_path format is like "m/84'/0'/0'/0/5".
        # We look up the address from the path components.
        parts = body.hd_path.replace("'", "").split("/")
        if len(parts) < 5:
            raise InvalidRequestFormat(f"Invalid HD path: {body.hd_path}")

        # Extract mixdepth, change, index from the path.
        mixdepth = int(parts[3])
        change = int(parts[4]) if len(parts) > 4 else 0
        index = int(parts[5]) if len(parts) > 5 else 0

        address = ws.get_address(mixdepth, change, index)
        key = ws.get_key_for_address(address)
        if key is None:
            raise InvalidRequestFormat(f"Cannot derive key for path: {body.hd_path}")

        from jmcore.crypto import bitcoin_message_hash

        msg_hash = bitcoin_message_hash(body.message)
        compact_signature, recovery_id = CKey(key.private_key).sign_compact(msg_hash)
        signature = base64.b64encode(bytes([31 + recovery_id]) + compact_signature).decode()

        return SignMessageResponse(
            signature=signature,
            message=body.message,
            address=address,
        )
    except (InvalidRequestFormat, ValueError) as exc:
        raise InvalidRequestFormat(f"Signing failed: {exc}") from exc
    except Exception as exc:
        raise InvalidRequestFormat(f"Signing failed: {exc}") from exc


# ---------------------------------------------------------------------------
# GET /api/v1/wallet/yieldgen/report
# ---------------------------------------------------------------------------
@router.get("/wallet/yieldgen/report", operation_id="yieldgenreport")
async def yieldgen_report(
    _auth: dict[str, Any] = Depends(require_auth),
    state: DaemonState = Depends(get_daemon_state),
    token: str | None = Depends(get_optional_token),
) -> YieldGenReportResponse:
    """Return the yield generator (maker earnings) report.

    The joinmarket-ng maker logs its activity to ``history.csv`` (its single
    source of truth) rather than the legacy ``yigen-statement.csv`` file, so the
    report is synthesized from the successful maker rows of ``history.csv`` in
    the reference comma-separated format the Earn report UI expects (a header
    row followed by one row per CoinJoin).
    """
    from jmwallet.history import format_yield_generator_report

    ws, _generation = require_wallet_session(state, token, state.wallet_name)

    try:
        rows = format_yield_generator_report(
            state.data_dir,
            wallet_fingerprint=ws.wallet_fingerprint,
        )
    except Exception as exc:
        raise YieldGeneratorDataUnreadable(str(exc)) from exc

    return YieldGenReportResponse(yigen_data=rows)
