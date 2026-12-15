from __future__ import annotations

import re
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
COMPONENTS = (
    "jmcore",
    "directory_server",
    "orderbook_watcher",
    "jmwallet",
    "maker",
    "taker",
    "tumbler",
    "jmwalletd",
)
PIN = re.compile(r"^([A-Za-z0-9_.\-]+)==([^\s\\;]+)", re.MULTILINE)


@pytest.mark.parametrize("lock_name", ["requirements.txt", "requirements-dev.txt"])
def test_component_locks_agree_on_shared_pins(lock_name: str) -> None:
    """Images and the installer pip-install several component locks together."""
    pins: dict[str, dict[str, str]] = {}
    for component in COMPONENTS:
        text = (PROJECT_ROOT / component / lock_name).read_text()
        for name, version in PIN.findall(text):
            key = re.sub(r"[-_.]+", "-", name).lower()
            pins.setdefault(key, {})[component] = version

    conflicts = {
        name: by_component
        for name, by_component in pins.items()
        if len(set(by_component.values())) > 1
    }
    assert conflicts == {}
