"""Tests for :mod:`tumbler.persistence`."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from tumbler.builder import PlanBuilder, TumbleParameters
from tumbler.persistence import (
    PlanCorruptError,
    PlanNotFoundError,
    PlanOwnershipError,
    delete_plan,
    load_plan,
    load_plan_file,
    plan_path,
    save_plan,
)
from tumbler.plan import Plan


def _build_plan(wallet_name: str = "Satoshi") -> Plan:
    params = TumbleParameters(
        destinations=[
            "bcrt1qdest0000000000000000000000000000000000aaa",
            "bcrt1qdest0000000000000000000000000000000000bbb",
            "bcrt1qdest0000000000000000000000000000000000ccc",
        ],
        mixdepth_balances={0: 1_000_000, 1: 500_000, 2: 0, 3: 0, 4: 0},
        seed=1,
    )
    return PlanBuilder(wallet_name, params).build()


class TestPlanPath:
    def test_strips_jmdat_suffix(self, tmp_path: Path) -> None:
        a = plan_path("Satoshi", tmp_path)
        b = plan_path("Satoshi.jmdat", tmp_path)
        assert a == b
        assert a.name == "Satoshi.yaml"

    def test_rejects_unsafe_names(self, tmp_path: Path) -> None:
        for name in ["", "../etc/passwd", "foo/bar", ".", ".."]:
            with pytest.raises(ValueError):
                plan_path(name, tmp_path)

    def test_creates_schedules_subdir(self, tmp_path: Path) -> None:
        plan_path("Satoshi", tmp_path)
        assert (tmp_path / "schedules").is_dir()


class TestSaveLoad:
    def test_roundtrip_preserves_all_fields(self, tmp_path: Path) -> None:
        plan = _build_plan()
        save_plan(plan, tmp_path)
        loaded = load_plan("Satoshi", tmp_path)
        assert loaded.model_dump(mode="json") == plan.model_dump(mode="json")

    def test_save_is_atomic(self, tmp_path: Path) -> None:
        plan = _build_plan()
        save_plan(plan, tmp_path)
        # No stray temp files should remain in the schedules directory.
        schedules = tmp_path / "schedules"
        leftovers = [p for p in schedules.iterdir() if p.name.startswith(".")]
        assert leftovers == []

    def test_load_missing_raises(self, tmp_path: Path) -> None:
        with pytest.raises(PlanNotFoundError):
            load_plan("nope", tmp_path)

    def test_corrupt_yaml_raises(self, tmp_path: Path) -> None:
        target = plan_path("Bad", tmp_path)
        target.write_text("not: valid: yaml: [[[")
        with pytest.raises(PlanCorruptError):
            load_plan("Bad", tmp_path)

    def test_schema_violation_raises(self, tmp_path: Path) -> None:
        target = plan_path("BadSchema", tmp_path)
        target.write_text(yaml.safe_dump({"wallet_name": "x"}))  # missing destinations
        with pytest.raises(PlanCorruptError):
            load_plan("BadSchema", tmp_path)

    def test_save_updates_updated_at(self, tmp_path: Path) -> None:
        plan = _build_plan()
        first = plan.updated_at
        save_plan(plan, tmp_path)
        assert plan.updated_at >= first

    def test_old_plan_without_new_fields_loads(self, tmp_path: Path) -> None:
        target = plan_path("Old", tmp_path)
        target.write_text(
            yaml.safe_dump(
                {
                    "wallet_name": "Old",
                    "destinations": ["synthetic-exit"],
                    "phases": [],
                }
            )
        )
        loaded = load_plan("Old", tmp_path)
        assert loaded.network is None
        assert loaded.previous_phase_maker_keys == []

    def test_networked_duplicate_plan_fails_schema_loading(self, tmp_path: Path) -> None:
        target = plan_path("Duplicate", tmp_path)
        address = "bcrt1qw508d6qejxtdg4y5r3zarvary0c5xw7kygt080"
        target.write_text(
            yaml.safe_dump(
                {
                    "wallet_name": "Duplicate",
                    "network": "regtest",
                    "destinations": [address, address.upper()],
                    "phases": [],
                }
            )
        )
        with pytest.raises(PlanCorruptError, match="duplicate destination"):
            load_plan("Duplicate", tmp_path)

    def test_file_permissions_restrictive(self, tmp_path: Path) -> None:
        plan = _build_plan()
        path = save_plan(plan, tmp_path)
        mode = path.stat().st_mode & 0o777
        # Best effort: at minimum, group/other should not have write.
        assert mode & 0o022 == 0


class TestDelete:
    def test_delete_existing(self, tmp_path: Path) -> None:
        plan = _build_plan()
        save_plan(plan, tmp_path)
        assert delete_plan(plan.wallet_name, tmp_path) is True
        assert delete_plan(plan.wallet_name, tmp_path) is False


class TestOwnership:
    @pytest.mark.parametrize(
        ("owner", "other"), [("Satoshi", "Satoshi.jmdat"), ("Satoshi.jmdat", "Satoshi")]
    )
    def test_other_wallet_cannot_touch_the_plan(
        self, tmp_path: Path, owner: str, other: str
    ) -> None:
        path = save_plan(_build_plan(owner), tmp_path)
        before = path.read_bytes()

        with pytest.raises(PlanOwnershipError):
            load_plan(other, tmp_path)
        with pytest.raises(PlanOwnershipError):
            save_plan(_build_plan(other), tmp_path)
        with pytest.raises(PlanOwnershipError):
            delete_plan(other, tmp_path)

        assert path.read_bytes() == before
        assert load_plan(owner, tmp_path).wallet_name == owner

    @pytest.mark.parametrize("content", ["not: valid: yaml: [[[", "- a", "status: pending"])
    def test_plan_without_a_readable_owner_is_preserved(self, tmp_path: Path, content: str) -> None:
        path = plan_path("Satoshi", tmp_path)
        path.write_text(content)

        with pytest.raises(PlanCorruptError):
            save_plan(_build_plan(), tmp_path)
        with pytest.raises(PlanCorruptError):
            delete_plan("Satoshi", tmp_path)

        assert path.read_text() == content

    def test_load_by_path_uses_the_stored_name(self, tmp_path: Path) -> None:
        for name in ("X.jmdat", "X.jmdat.jmdat"):
            path = save_plan(_build_plan(name), tmp_path)
            assert load_plan_file(path).wallet_name == name

    def test_load_by_path_rejects_a_misplaced_plan(self, tmp_path: Path) -> None:
        path = save_plan(_build_plan(), tmp_path)
        moved = path.rename(path.with_name("Other.yaml"))
        with pytest.raises(PlanOwnershipError):
            load_plan_file(moved)
