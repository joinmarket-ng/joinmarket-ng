"""
YAML persistence for tumbler plans.

Plans live under ``<data_dir>/schedules/<wallet_name>.yaml``. The file is the
canonical source of truth for an in-progress tumble; the runner overwrites it
on every state transition and reads it on startup to resume.

Wallets ``X`` and ``X.jmdat`` map to the same file, so the stored
``wallet_name`` decides which of them owns it. A plan is never read, replaced
or deleted on behalf of any other wallet.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

import yaml
from jmcore.paths import get_default_data_dir
from pydantic import ValidationError

from tumbler.plan import Plan

SCHEDULES_SUBDIR = "schedules"


class PlanNotFoundError(FileNotFoundError):
    """Raised when no plan exists for the given wallet."""


class PlanCorruptError(ValueError):
    """Raised when an on-disk plan cannot be parsed or validated."""


class PlanOwnershipError(ValueError):
    """Raised when a plan file belongs to a different wallet."""


def _schedules_dir(data_dir: Path | str | None) -> Path:
    base = Path(data_dir) if data_dir is not None else get_default_data_dir()
    path = base / SCHEDULES_SUBDIR
    path.mkdir(parents=True, exist_ok=True)
    # Mode 0o700 mirrors how the installer hardens the data dir.
    try:
        path.chmod(0o700)
    except OSError:  # pragma: no cover - best effort on exotic filesystems
        pass
    return path


def plan_path(wallet_name: str, data_dir: Path | str | None = None) -> Path:
    """Return the absolute path where ``wallet_name``'s plan is stored."""
    return _schedules_dir(data_dir) / _plan_filename(wallet_name)


def _plan_filename(wallet_name: str) -> str:
    if not wallet_name:
        raise ValueError("wallet_name must be non-empty")
    if "/" in wallet_name or "\\" in wallet_name or wallet_name in {".", ".."}:
        raise ValueError(f"wallet_name is not a safe filename: {wallet_name!r}")
    # Strip a trailing ".jmdat" if the caller passes the full file name; the
    # plan file is keyed by the wallet's stem so both spellings land at the
    # same path.
    stem = wallet_name
    if stem.endswith(".jmdat"):
        stem = stem[: -len(".jmdat")]
    return f"{stem}.yaml"


def _read_mapping(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (yaml.YAMLError, UnicodeDecodeError) as exc:
        raise PlanCorruptError(f"plan at {path} is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise PlanCorruptError(f"plan at {path} is not a mapping")
    return raw


def _validate(raw: dict[str, Any], path: Path) -> Plan:
    try:
        return Plan.model_validate(raw)
    except ValidationError as exc:
        raise PlanCorruptError(f"plan at {path} failed schema validation: {exc}") from exc


def _require_owner(raw: dict[str, Any], wallet_name: str, path: Path) -> None:
    owner = raw.get("wallet_name")
    if not isinstance(owner, str):
        raise PlanCorruptError(f"plan at {path} does not name its wallet")
    if owner != wallet_name:
        raise PlanOwnershipError(
            f"plan at {path} belongs to wallet {owner!r}, not {wallet_name!r}; "
            "use that exact wallet name, or move the file away if it is not wanted"
        )


def save_plan(plan: Plan, data_dir: Path | str | None = None) -> Path:
    """
    Atomically write ``plan`` to disk and return the path.

    The write is atomic against concurrent readers: we write to a sibling
    temp file in the same directory and then ``os.replace`` it.

    Raises :class:`PlanOwnershipError` instead of replacing another wallet's plan.
    """
    target = plan_path(plan.wallet_name, data_dir)
    if target.exists():
        _require_owner(_read_mapping(target), plan.wallet_name, target)
    plan.touch()
    payload = plan.model_dump(mode="json")
    # ``sort_keys=False`` preserves field order so the file stays readable.
    serialized = yaml.safe_dump(payload, sort_keys=False, default_flow_style=False)

    directory = target.parent
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=directory)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    try:
        target.chmod(0o600)
    except OSError:  # pragma: no cover
        pass
    return target


def load_plan(wallet_name: str, data_dir: Path | str | None = None) -> Plan:
    """Load ``wallet_name``'s plan. Raises if missing, corrupt or owned by another wallet."""
    target = plan_path(wallet_name, data_dir)
    if not target.exists():
        raise PlanNotFoundError(f"no tumbler plan found for wallet {wallet_name!r}")
    raw = _read_mapping(target)
    plan = _validate(raw, target)
    _require_owner(raw, wallet_name, target)
    return plan


def load_plan_file(path: Path) -> Plan:
    """Load a plan by path, for callers that enumerate the schedules directory."""
    plan = _validate(_read_mapping(path), path)
    try:
        expected = _plan_filename(plan.wallet_name)
    except ValueError as exc:
        raise PlanCorruptError(f"plan at {path} has an unsafe wallet name") from exc
    if expected != path.name:
        raise PlanOwnershipError(f"plan at {path} belongs in {expected!r}")
    return plan


def find_plan(wallet_name: str, data_dir: Path | str | None = None) -> Path | None:
    """Return the path of ``wallet_name``'s plan, even one that no longer validates.

    Returns ``None`` when there is no plan or it belongs to another wallet.
    """
    target = plan_path(wallet_name, data_dir)
    try:
        _require_owner(_read_mapping(target), wallet_name, target)
    except (FileNotFoundError, PlanOwnershipError):
        return None
    return target


def delete_plan(wallet_name: str, data_dir: Path | str | None = None) -> bool:
    """
    Remove a wallet's plan file. Returns ``True`` if a file was removed,
    ``False`` if no plan existed.
    """
    target = plan_path(wallet_name, data_dir)
    try:
        _require_owner(_read_mapping(target), wallet_name, target)
        target.unlink()
    except FileNotFoundError:
        return False
    return True
