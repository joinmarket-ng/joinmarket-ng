"""Tests for POST /api/v1/wallet/{walletname}/delete."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from tumbler.persistence import plan_path

from jmcore.paths import get_wallet_metadata_path
from jmwallet.backends.descriptor_wallet import get_mnemonic_fingerprint
from jmwalletd.app import create_app
from jmwalletd.deps import set_daemon_state
from jmwalletd.state import CoinjoinState, DaemonState
from jmwalletd.wallet_ops import _save_wallet_file

MNEMONIC = "abandon " * 11 + "about"
OTHER_MNEMONIC = "legal winner thank year wave sausage worth useful legal winner thank yellow"
FINGERPRINT = get_mnemonic_fingerprint(MNEMONIC, "")
URL = "/api/v1/wallet/test_wallet.jmdat/delete"


@pytest.fixture
def authed_client(daemon_state_with_wallet: DaemonState) -> tuple[TestClient, str]:
    application = create_app(data_dir=daemon_state_with_wallet.data_dir)
    set_daemon_state(daemon_state_with_wallet)
    pair = daemon_state_with_wallet.token_authority.issue("test_wallet.jmdat")
    return TestClient(application), pair.token


def _save(path: Path, mnemonic: str = MNEMONIC, password: str = "pw") -> None:
    # bip39_passphrase="" saves a confirmed wallet identity without a passphrase.
    _save_wallet_file(
        wallet_path=path,
        mnemonic=mnemonic,
        password=password,
        wallet_type="sw-fb",
        bip39_passphrase="",
    )


@pytest.fixture
def wallet_file(daemon_state_with_wallet: DaemonState) -> Path:
    path = daemon_state_with_wallet.wallets_dir / "test_wallet.jmdat"
    _save(path)
    return path


@pytest.fixture
def state_files(daemon_state_with_wallet: DaemonState) -> list[Path]:
    data_dir = daemon_state_with_wallet.data_dir
    paths = [
        get_wallet_metadata_path(data_dir, fingerprint=FINGERPRINT),
        data_dir / f"address_history_{FINGERPRINT}.jsonl",
    ]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}\n")
    return paths


@pytest.fixture(autouse=True)
def no_rescan_or_neutrino(daemon_state_with_wallet: DaemonState):  # type: ignore[no-untyped-def]
    with (
        patch.object(
            DaemonState, "live_rescan_status", AsyncMock(return_value=(False, None))
        ) as rescan,
        patch(
            "jmwalletd.wallet_deletion._remove_neutrino_watches", AsyncMock(return_value=0)
        ) as neutrino,
    ):
        yield rescan, neutrino


def _post(client: TestClient, token: str, **body: object):  # type: ignore[no-untyped-def]
    return client.post(
        URL, json={"password": "pw", **body}, headers={"Authorization": f"Bearer {token}"}
    )


def test_dry_run_by_default_deletes_nothing(
    authed_client: tuple[TestClient, str],
    daemon_state_with_wallet: DaemonState,
    wallet_file: Path,
    state_files: list[Path],
) -> None:
    client, token = authed_client

    resp = _post(client, token)

    assert resp.status_code == 200
    data = resp.json()
    assert data["dry_run"] is True
    assert data["fingerprint"] == FINGERPRINT
    assert data["files"][-1] == "test_wallet.jmdat"
    assert set(data["files"]) == {p.name for p in state_files} | {"test_wallet.jmdat"}
    assert data["possibly_shared_with"] == []
    assert wallet_file.exists() and all(p.exists() for p in state_files)
    assert daemon_state_with_wallet.wallet_loaded


def test_delete_locks_wallet_and_removes_its_files(
    authed_client: tuple[TestClient, str],
    daemon_state_with_wallet: DaemonState,
    wallet_file: Path,
    state_files: list[Path],
    no_rescan_or_neutrino: tuple[AsyncMock, AsyncMock],
) -> None:
    client, token = authed_client

    resp = _post(client, token, dry_run=False)

    assert resp.status_code == 200
    assert resp.json()["files"][-1] == "test_wallet.jmdat"
    assert not wallet_file.exists()
    assert not any(p.exists() for p in state_files)
    assert not daemon_state_with_wallet.wallet_loaded
    no_rescan_or_neutrino[1].assert_awaited_once()


@pytest.mark.parametrize(
    ("other_mnemonic", "other_password", "shared"),
    [
        (MNEMONIC, "pw", True),  # same wallet, readable: confirmed shared
        (MNEMONIC, "other", True),  # unreadable: may be shared
        (OTHER_MNEMONIC, "pw", False),  # readable, another wallet
    ],
)
def test_state_kept_when_another_wallet_file_may_share_it(
    authed_client: tuple[TestClient, str],
    daemon_state_with_wallet: DaemonState,
    wallet_file: Path,
    state_files: list[Path],
    no_rescan_or_neutrino: tuple[AsyncMock, AsyncMock],
    other_mnemonic: str,
    other_password: str,
    shared: bool,
) -> None:
    client, token = authed_client
    other = daemon_state_with_wallet.wallets_dir / "other.jmdat"
    _save(other, other_mnemonic, other_password)

    resp = _post(client, token, dry_run=False)

    assert resp.status_code == 200
    assert resp.json()["possibly_shared_with"] == (["other.jmdat"] if shared else [])
    assert resp.json()["state_kept"] is shared
    assert not wallet_file.exists()
    assert other.exists()
    assert all(p.exists() for p in state_files) is shared
    assert no_rescan_or_neutrino[1].await_count == (0 if shared else 1)


def test_failed_cleanup_keeps_wallet_file(
    authed_client: tuple[TestClient, str],
    wallet_file: Path,
    state_files: list[Path],
) -> None:
    client, token = authed_client
    with (
        patch(
            "jmwalletd.wallet_deletion._remove_neutrino_watches",
            AsyncMock(side_effect=RuntimeError("neutrino unreachable")),
        ),
        pytest.raises(RuntimeError),
    ):
        _post(client, token, dry_run=False)

    assert wallet_file.exists()
    assert all(p.exists() for p in state_files)


@pytest.mark.parametrize("busy", ["maker", "tumbler", "rescan"])
def test_busy_wallet_is_refused(
    authed_client: tuple[TestClient, str],
    daemon_state_with_wallet: DaemonState,
    wallet_file: Path,
    no_rescan_or_neutrino: tuple[AsyncMock, AsyncMock],
    busy: str,
) -> None:
    client, token = authed_client
    if busy == "maker":
        daemon_state_with_wallet.coinjoin_state = CoinjoinState.MAKER_RUNNING
    elif busy == "tumbler":
        daemon_state_with_wallet.coinjoin_state = CoinjoinState.TUMBLER_RUNNING
    else:
        no_rescan_or_neutrino[0].return_value = (True, 0.5)

    resp = _post(client, token, dry_run=False)

    assert resp.status_code == 409
    assert wallet_file.exists()
    assert daemon_state_with_wallet.wallet_loaded


def test_wrong_password_backs_off(
    authed_client: tuple[TestClient, str],
    daemon_state_with_wallet: DaemonState,
    wallet_file: Path,
) -> None:
    client, token = authed_client

    wrong = _post(client, token, password="wrong", dry_run=False)
    retry = _post(client, token, dry_run=False)

    assert wrong.status_code == 403
    assert "invalid_token" not in wrong.headers.get("WWW-Authenticate", "")
    assert retry.status_code == 429
    assert wallet_file.exists()
    assert daemon_state_with_wallet.wallet_loaded


def test_older_file_without_identity_is_deleted_but_its_state_is_kept(
    authed_client: tuple[TestClient, str],
    daemon_state_with_wallet: DaemonState,
    state_files: list[Path],
    no_rescan_or_neutrino: tuple[AsyncMock, AsyncMock],
) -> None:
    """Without a saved fingerprint, nothing can prove whose labels and history these are."""
    client, token = authed_client
    path = daemon_state_with_wallet.wallets_dir / "test_wallet.jmdat"
    _save_wallet_file(wallet_path=path, mnemonic=MNEMONIC, password="pw", wallet_type="sw-fb")

    assert _post(client, token, password="wrong", dry_run=False).status_code == 403
    assert path.exists()
    daemon_state_with_wallet.reset_unlock_failures("test_wallet.jmdat")
    resp = _post(client, token, dry_run=False, delete_history=True, delete_bond_registry=True)

    assert resp.status_code == 200
    data = resp.json()
    assert (data["fingerprint"], data["state_kept"]) == (None, True)
    assert data["files"] == ["test_wallet.jmdat"]
    assert not path.exists()
    assert all(p.exists() for p in state_files)
    no_rescan_or_neutrino[1].assert_not_awaited()


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize(
    ("owner", "deleted"), [("test_wallet.jmdat", True), ("test_wallet", False)]
)
def test_tumbler_plan_goes_with_the_wallet_that_owns_it(
    authed_client: tuple[TestClient, str],
    daemon_state_with_wallet: DaemonState,
    wallet_file: Path,
    owner: str,
    deleted: bool,
    shared: bool,
) -> None:
    """A new wallet with the same name must not find the old wallet's destinations."""
    client, token = authed_client
    plan = plan_path(owner, daemon_state_with_wallet.data_dir)
    plan.write_text(f"wallet_name: {owner}\n")
    if shared:
        _save(daemon_state_with_wallet.wallets_dir / "other.jmdat")

    preview = _post(client, token).json()
    assert plan.exists()
    resp = _post(client, token, dry_run=False)

    assert resp.status_code == 200
    assert resp.json()["files"] == preview["files"]
    assert (plan.name in preview["files"]) is deleted
    assert plan.exists() is not deleted
    assert not wallet_file.exists()


def test_unreadable_tumbler_plan_does_not_block_deletion(
    authed_client: tuple[TestClient, str],
    daemon_state_with_wallet: DaemonState,
    wallet_file: Path,
) -> None:
    client, token = authed_client
    plan = plan_path("test_wallet.jmdat", daemon_state_with_wallet.data_dir)
    plan.write_text("[")

    assert _post(client, token, dry_run=False).status_code == 200
    assert plan.exists()
    assert not wallet_file.exists()


@pytest.mark.parametrize(
    ("url", "authorized", "status"),
    [
        (URL, False, 401),
        ("/api/v1/wallet/other.jmdat/delete", True, 404),
    ],
)
def test_rejected_requests(
    authed_client: tuple[TestClient, str],
    wallet_file: Path,
    url: str,
    authorized: bool,
    status: int,
) -> None:
    client, token = authed_client
    headers = {"Authorization": f"Bearer {token}"} if authorized else {}

    resp = client.post(url, json={"password": "pw", "dry_run": False}, headers=headers)

    assert resp.status_code == status
    assert wallet_file.exists()
