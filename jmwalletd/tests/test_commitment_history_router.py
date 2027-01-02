"""Recovered wallets can be cleared for CoinJoin through the unlocked wallet's API."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from jmwallet.wallet.service import WalletService
from jmwalletd.state import DaemonState
from taker.config import TakerConfig
from taker.taker import Taker

_URL = "/api/v1/wallet/test_wallet.jmdat/commitment-history"


@pytest.fixture
def headers(auth_token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {auth_token}"}


@pytest.mark.parametrize(
    ("body", "used"),
    [
        ({"never_attempted_coinjoin": True}, set()),
        ({"commitments_json": '{"used": ["AB"], "external": {}}'}, {"ab"}),
    ],
)
def test_recovered_wallet_can_start_a_taker_after_confirmation(
    app_with_wallet: TestClient,
    daemon_state_with_wallet: DaemonState,
    headers: dict[str, str],
    body: dict[str, Any],
    used: set[str],
) -> None:
    state = daemon_state_with_wallet
    state.wallet_bip39_passphrase = "hidden identity"
    assert app_with_wallet.get(_URL, headers=headers).json() == {"status": "missing"}

    response = app_with_wallet.post(_URL, headers=headers, json=body)
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "ready"}
    assert app_with_wallet.get(_URL, headers=headers).json() == {"status": "ready"}

    backend = MagicMock()
    backend.can_provide_neutrino_metadata.return_value = False
    wallet = WalletService(
        state.wallet_mnemonic,
        backend,
        network="regtest",
        data_dir=state.data_dir,
        passphrase=state.wallet_bip39_passphrase,
    )
    config = TakerConfig(
        mnemonic=state.wallet_mnemonic,
        passphrase=state.wallet_bip39_passphrase,
        network="regtest",
        directory_servers=["localhost:5222"],
        data_dir=state.data_dir,
    )
    assert Taker(wallet, backend, config).podle_manager.used_commitments == used

    state.wallet_bip39_passphrase = ""
    assert app_with_wallet.get(_URL, headers=headers).json() == {"status": "unauthorized"}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"never_attempted_coinjoin": False},
        {"never_attempted_coinjoin": True, "commitments_json": '{"used": [], "external": {}}'},
    ],
)
def test_request_without_one_explicit_choice_is_rejected(
    app_with_wallet: TestClient, headers: dict[str, str], body: dict[str, Any]
) -> None:
    assert app_with_wallet.post(_URL, headers=headers, json=body).status_code == 422
    assert app_with_wallet.get(_URL, headers=headers).json() == {"status": "missing"}


def test_refusals_are_reported_to_the_client(
    app_with_wallet: TestClient,
    daemon_state_with_wallet: DaemonState,
    headers: dict[str, str],
) -> None:
    response = app_with_wallet.post(_URL, headers=headers, json={"commitments_json": "nope"})
    assert response.status_code == 400
    assert "not a valid commitments.json" in response.json()["message"]

    history = daemon_state_with_wallet.data_dir / "cmtdata" / "commitments.json"
    history.parent.mkdir(exist_ok=True)
    history.write_text("damaged")
    response = app_with_wallet.post(_URL, headers=headers, json={"never_attempted_coinjoin": True})
    assert response.status_code == 409
    assert history.read_text() == "damaged"
    assert app_with_wallet.get(_URL, headers=headers).json() == {"status": "invalid"}


def test_requires_the_unlocked_wallet(app_with_wallet: TestClient, headers: dict[str, str]) -> None:
    body = {"never_attempted_coinjoin": True}
    other = _URL.replace("test_wallet", "other")
    assert app_with_wallet.get(_URL).status_code == 401
    assert app_with_wallet.post(_URL, json=body).status_code == 401
    assert app_with_wallet.get(other, headers=headers).status_code == 404
    assert app_with_wallet.post(other, headers=headers, json=body).status_code == 404
