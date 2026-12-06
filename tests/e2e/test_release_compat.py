"""Mixed-version CoinJoins between this tree and the previous NG release.

The ``release-compat`` Compose profile runs exactly two makers: ``maker1`` built
from this tree and ``maker-prev`` from the published release image selected by
``JM_COMPAT_RELEASE``. With two counterparties every round therefore mixes
versions on the maker side, and each test varies the taker version:

- a taker from this tree (in-process) against both makers;
- the release taker (``taker-prev`` container) against both makers.

``taker-prev`` only receives settings and flags that exist in the previous
release, so new options in this tree must not be added to its command.

Requires: ``./scripts/run_parallel_tests.sh --suite release-compat``
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from jmcore.models import NetworkType
from jmwallet.backends.descriptor_wallet import DescriptorWalletBackend
from jmwallet.wallet.service import WalletService
from loguru import logger
from taker.config import TakerConfig
from taker.taker import Taker

from tests.e2e.docker_utils import (
    docker_inspect_running,
    get_compose_cmd_prefix,
    get_container_name,
    get_orderbook_watcher_url,
)
from tests.e2e.rpc_utils import TEST_FUNDER_WALLET, rpc_call

pytestmark = pytest.mark.release_compat

_RPC_URL = os.environ.get("BITCOIN_RPC_URL", "http://127.0.0.1:18443")
_RPC_USER = os.environ.get("BITCOIN_RPC_USER", "test")
_RPC_PASSWORD = os.environ.get("BITCOIN_RPC_PASSWORD", "test")
_DIRECTORY_SERVER = f"127.0.0.1:{os.environ.get('DIRECTORY_PORT', '5222')}"

TAKER_MNEMONIC = (
    "burden notable love elephant orbit couch message galaxy elevator exile drop toilet"
)
CJ_AMOUNT = 50_000_000
COUNTERPARTIES = 2
COINJOIN_TIMEOUT = 420
_TXID_PATTERN = re.compile(r"coinjoin successful\s*:\s*([0-9a-f]{64})\b", re.IGNORECASE)


def _offer_makers() -> set[str] | None:
    url = f"{get_orderbook_watcher_url()}/orderbook.json"
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, json.JSONDecodeError, TimeoutError):
        return None
    return {offer["counterparty"] for offer in data.get("offers", [])}


def _wait_for_both_makers(timeout: float = 180.0) -> None:
    """Wait until exactly the two profile makers publish offers.

    A third maker would let a round succeed without the release maker, so the
    suite refuses to run rather than produce a misleading pass.
    """
    deadline = time.time() + timeout
    makers: set[str] | None = None
    while time.time() < deadline:
        makers = _offer_makers()
        if makers is not None and len(makers) == COUNTERPARTIES:
            logger.info(f"Orderbook makers ready: {sorted(makers)}")
            return
        time.sleep(2.0)
    pytest.fail(
        f"Expected exactly {COUNTERPARTIES} makers (maker1, maker-prev) in the "
        f"orderbook, last saw: {makers}"
    )


async def _new_destination() -> str:
    address: str = await rpc_call(
        "getnewaddress", ["", "bech32"], wallet=TEST_FUNDER_WALLET
    )
    return address


async def _assert_mixed_round(txid: str) -> None:
    """Confirm the CoinJoin and check it has one equal output per participant."""
    tx: dict[str, Any] = await rpc_call("getrawtransaction", [txid, True])
    values = [round(float(vout["value"]) * 100_000_000) for vout in tx["vout"]]
    assert values.count(CJ_AMOUNT) == COUNTERPARTIES + 1, values
    await rpc_call("generatetoaddress", [1, await _new_destination()])


def _compose(
    args: list[str], *, stdin: str | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [*get_compose_cmd_prefix(), *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=COINJOIN_TIMEOUT,
        check=False,
    )


@pytest.fixture(scope="module", autouse=True)
def release_compat_stack() -> None:
    for service in ("maker1", "maker-prev"):
        if not docker_inspect_running(get_container_name(service)):
            pytest.skip(
                f"{service} is not running. Start the stack with: "
                "docker compose --profile release-compat up -d"
            )
    label = (
        '{{.Config.Image}} {{index .Config.Labels "org.opencontainers.image.version"}}'
    )
    image = subprocess.run(
        ["docker", "inspect", "--format", label, get_container_name("maker-prev")],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    logger.info(f"Release under test (maker-prev): {image.stdout.strip()}")


@pytest_asyncio.fixture
async def taker_wallet() -> AsyncIterator[WalletService]:
    backend = DescriptorWalletBackend(
        rpc_url=_RPC_URL, rpc_user=_RPC_USER, rpc_password=_RPC_PASSWORD
    )
    data_dir = Path(os.environ["JOINMARKET_DATA_DIR"])
    wallet = WalletService(
        mnemonic=TAKER_MNEMONIC,
        backend=backend,
        network="regtest",
        mixdepth_count=5,
        data_dir=data_dir,
    )
    await wallet.sync_all()
    try:
        yield wallet
    finally:
        await wallet.close()


@pytest.mark.asyncio
@pytest.mark.timeout(COINJOIN_TIMEOUT + 180)
async def test_current_taker_with_current_and_release_makers(
    taker_wallet: WalletService,
) -> None:
    _wait_for_both_makers()
    balance = await taker_wallet.get_total_balance()
    assert balance > CJ_AMOUNT * 2, f"Taker wallet is not funded: {balance} sats"

    config = TakerConfig(
        mnemonic=TAKER_MNEMONIC,
        network=NetworkType.TESTNET,
        bitcoin_network=NetworkType.REGTEST,
        backend_type="descriptor_wallet",
        backend_config={
            "rpc_url": _RPC_URL,
            "rpc_user": _RPC_USER,
            "rpc_password": _RPC_PASSWORD,
        },
        directory_servers=[_DIRECTORY_SERVER],
        allow_clearnet_connections=True,
        counterparty_count=COUNTERPARTIES,
        minimum_makers=COUNTERPARTIES,
        maker_timeout_sec=60,
        order_wait_time=60.0,
        # The release maker charges a fee without a fidelity bond.
        bondless_makers_allowance_require_zero_fee=False,
        data_dir=taker_wallet.data_dir,
    )
    taker = Taker(taker_wallet, taker_wallet.backend, config)
    await taker.start()
    try:
        txid = await asyncio.wait_for(
            taker.do_coinjoin(
                amount=CJ_AMOUNT, destination=await _new_destination(), mixdepth=0
            ),
            timeout=COINJOIN_TIMEOUT,
        )
    finally:
        await taker.stop()

    assert txid, "CoinJoin with maker1 and maker-prev did not complete"
    await _assert_mixed_round(txid)


@pytest.mark.asyncio
@pytest.mark.timeout(COINJOIN_TIMEOUT + 180)
async def test_release_taker_with_current_and_release_makers() -> None:
    _wait_for_both_makers()
    # A fresh taker volume needs an explicit, empty PoDLE commitment history.
    init = _compose(
        [
            "run",
            "--rm",
            "--no-deps",
            "-T",
            "taker-prev",
            "jm-taker",
            "init-commitment-history",
            "--data-dir",
            "/home/jm/.joinmarket-ng",
        ],
        stdin="y\n",
    )
    init_output = init.stdout + init.stderr
    assert init.returncode == 0 or "already exists" in init_output, init_output

    destination = await _new_destination()
    # Flags below must exist in the previous release, not only in this tree.
    args = [
        "run",
        "--rm",
        "-T",
        "taker-prev",
        "jm-taker",
        "coinjoin",
        "--amount",
        str(CJ_AMOUNT),
        "--destination",
        destination,
        "--counterparties",
        str(COUNTERPARTIES),
        "--mixdepth",
        "0",
        "--network",
        "testnet",
        "--bitcoin-network",
        "regtest",
        "--backend",
        "descriptor_wallet",
        "--max-abs-fee",
        "100000",
        "--max-rel-fee",
        "0.01",
        "--no-bondless-zero-fee",
        "--log-level",
        "DEBUG",
        "--yes",
    ]
    result = _compose(args)
    output = result.stdout + result.stderr
    logger.info(f"taker-prev output:\n{output}")

    match = _TXID_PATTERN.search(output)
    assert result.returncode == 0 and match, (
        f"Release taker CoinJoin failed (rc={result.returncode}); see output above"
    )
    await _assert_mixed_round(match.group(1))
