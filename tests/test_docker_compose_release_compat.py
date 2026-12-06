from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import yaml
from jmcore.fee_quantization import QUANT_REL

COMPOSE_FILE = Path(__file__).resolve().parents[1] / "docker-compose.yml"
RELEASE_SERVICES = ("maker-prev", "taker-prev")


def _services() -> dict[str, dict]:
    return yaml.safe_load(COMPOSE_FILE.read_text(encoding="utf-8"))["services"]


def test_release_services_only_run_published_images() -> None:
    """A local build fallback would silently test this tree against itself."""
    services = _services()
    for name in RELEASE_SERVICES:
        service = services[name]
        assert "build" not in service, name
        assert service["image"].startswith("ghcr.io/"), name
        assert "${JM_COMPAT_RELEASE:-latest}" in service["image"], name


def test_release_compat_round_mixes_one_current_and_one_release_maker() -> None:
    services = _services()
    makers = sorted(
        name
        for name, service in services.items()
        if "release-compat" in service.get("profiles", []) and name.startswith("maker")
    )
    assert makers == ["maker-prev", "maker1"]

    fees = [
        Decimal(
            dict(item.split("=", 1) for item in services[name]["environment"])[
                "MAKER__CJ_FEE_RELATIVE"
            ]
        )
        for name in makers
    ]
    assert len(set(fees)) == len(fees)
    assert all(fee in QUANT_REL for fee in fees)
