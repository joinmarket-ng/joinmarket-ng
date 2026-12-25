"""Tests for coinjoin endpoints."""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from fastapi.testclient import TestClient

from jmwalletd.deps import get_daemon_state
from jmwalletd.state import CoinjoinState
from taker.models import TakerState


@pytest.fixture
def authed_client(app_with_wallet: TestClient, auth_token: str) -> tuple[TestClient, str]:
    """Return an authenticated client and the token used."""
    return app_with_wallet, auth_token


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


class TestDirectSend:
    @patch("jmwalletd.send.do_direct_send")
    def test_direct_send_success(
        self,
        mock_send: AsyncMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        client, token = authed_client

        # Mock the result object
        mock_result = Mock()
        mock_result.txid = "txid123"
        mock_result.tx_hex = "rawhex"
        mock_result.hex = "rawhex"
        mock_result.model_dump.return_value = {}
        # Make attributes accessible
        mock_result.inputs = []
        mock_result.outputs = []
        mock_result.locktime = 0
        mock_result.version = 2

        mock_send.return_value = mock_result

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/direct-send",
            json={
                "mixdepth": 0,
                "amount_sats": 1000,
                "destination": "bcrt1qdest",
                "txfee": 500,
            },
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        assert resp.json()["txinfo"]["txid"] == "txid123"
        mock_send.assert_awaited_once()
        assert mock_send.call_args.kwargs["rbf"] is True

    @patch("jmwalletd.send.do_direct_send")
    def test_direct_send_forwards_rbf_opt_out(
        self,
        mock_send: AsyncMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        client, token = authed_client
        mock_send.return_value = Mock(
            txid="txid123",
            tx_hex="rawhex",
            inputs=[],
            outputs=[],
            locktime=840_000,
            version=2,
        )

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/direct-send",
            json={
                "mixdepth": 0,
                "amount_sats": 1000,
                "destination": "bcrt1qdest",
                "rbf": False,
            },
            headers=_auth_headers(token),
        )

        assert resp.status_code == 200
        assert mock_send.call_args.kwargs["rbf"] is False
        assert resp.json()["txinfo"]["nVersion"] == 2
        assert resp.json()["txinfo"]["nLockTime"] == 840_000

    @patch("jmwalletd.send.do_direct_send")
    def test_direct_send_honors_configset_fee_rate(
        self,
        mock_send: AsyncMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """Regression (issue #566): a sat/vB rate set via configset (JAM fee
        modal) must be forwarded to the direct-send path instead of being
        silently ignored."""
        client, token = authed_client
        state = get_daemon_state()
        state.config_overrides["POLICY"] = {
            "tx_fees": "5000",
            "tx_fees_factor": "0.4",
        }

        mock_result = Mock()
        mock_result.txid = "txid123"
        mock_result.tx_hex = "rawhex"
        mock_result.hex = "rawhex"
        mock_result.model_dump.return_value = {}
        mock_result.inputs = []
        mock_result.outputs = []
        mock_result.locktime = 0
        mock_result.version = 2
        mock_send.return_value = mock_result

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/direct-send",
            json={
                "mixdepth": 0,
                "amount_sats": 1000,
                "destination": "bcrt1qdest",
                "txfee": 0,
            },
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200

        _, kwargs = mock_send.call_args
        assert kwargs["fee_rate"] == 5.0
        assert kwargs["fee_target_blocks"] is None
        assert kwargs["tx_fee_factor"] == 0.4

    @patch("jmwalletd.send.do_direct_send")
    def test_direct_send_uses_configured_fee_defaults(
        self,
        mock_send: AsyncMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        client, token = authed_client
        mock_send.return_value = Mock(
            txid="txid123",
            tx_hex="rawhex",
            hex="rawhex",
            inputs=[],
            outputs=[],
            locktime=0,
            version=2,
        )

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/direct-send",
            json={"mixdepth": 0, "amount_sats": 1000, "destination": "bcrt1qdest"},
            headers=_auth_headers(token),
        )

        assert resp.status_code == 200
        kwargs = mock_send.call_args.kwargs
        assert kwargs["fee_target_blocks"] == 3
        assert kwargs["tx_fee_factor"] == 0.2

    @patch("jmwalletd.send.do_direct_send")
    @pytest.mark.parametrize(
        ("configset_tx_fees", "request_tx_fee", "expected_fee_rate", "expected_target"),
        [
            (None, 25000, 25.0, None),
            (None, 1, None, 1),
            ("6", 40000, 40.0, None),
            ("5000", 2, None, 2),
        ],
        ids=[
            "rate-without-configset",
            "target-without-configset",
            "rate-clears-configset-target",
            "target-clears-configset-rate",
        ],
    )
    def test_direct_send_request_txfee_takes_precedence(
        self,
        mock_send: AsyncMock,
        authed_client: tuple[TestClient, str],
        configset_tx_fees: str | None,
        request_tx_fee: int,
        expected_fee_rate: float | None,
        expected_target: int | None,
    ) -> None:
        """Regression (issue #636): the fee picked on JAM's Send page arrives
        only as ``txfee`` in the request body and used to be dropped."""
        client, token = authed_client
        state = get_daemon_state()
        if configset_tx_fees is not None:
            state.config_overrides["POLICY"] = {"tx_fees": configset_tx_fees}
        mock_send.return_value = Mock(
            txid="txid123", tx_hex="rawhex", inputs=[], outputs=[], locktime=0, version=2
        )

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/direct-send",
            json={
                "mixdepth": 0,
                "amount_sats": 1000,
                "destination": "bcrt1qdest",
                "txfee": request_tx_fee,
            },
            headers=_auth_headers(token),
        )

        assert resp.status_code == 200
        kwargs = mock_send.call_args.kwargs
        assert kwargs["fee_rate"] == expected_fee_rate
        assert kwargs["fee_target_blocks"] == expected_target

    @patch("jmwalletd.send.do_direct_send")
    @pytest.mark.parametrize(
        ("configset_tx_fees", "expected_fee_rate", "expected_target"),
        [(None, None, 3), ("2000", 2.0, None)],
        ids=["settings-default", "configset"],
    )
    def test_direct_send_request_txfee_does_not_leak_into_later_requests(
        self,
        mock_send: AsyncMock,
        authed_client: tuple[TestClient, str],
        configset_tx_fees: str | None,
        expected_fee_rate: float | None,
        expected_target: int | None,
    ) -> None:
        client, token = authed_client
        state = get_daemon_state()
        if configset_tx_fees is not None:
            state.config_overrides["POLICY"] = {"tx_fees": configset_tx_fees}
        overrides_before = {
            section: dict(fields) for section, fields in state.config_overrides.items()
        }
        mock_send.return_value = Mock(
            txid="txid123", tx_hex="rawhex", inputs=[], outputs=[], locktime=0, version=2
        )
        body = {"mixdepth": 0, "amount_sats": 1000, "destination": "bcrt1qdest"}

        first = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/direct-send",
            json={**body, "txfee": 40000},
            headers=_auth_headers(token),
        )
        second = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/direct-send",
            json=body,
            headers=_auth_headers(token),
        )

        assert first.status_code == 200
        assert second.status_code == 200
        assert len(mock_send.call_args_list) == 2
        first_kwargs, second_kwargs = (recorded.kwargs for recorded in mock_send.call_args_list)
        assert first_kwargs["fee_rate"] == 40.0
        assert first_kwargs["fee_target_blocks"] is None
        assert second_kwargs["fee_rate"] == expected_fee_rate
        assert second_kwargs["fee_target_blocks"] == expected_target
        assert state.config_overrides == overrides_before

    @patch("jmwalletd.send.do_direct_send")
    def test_direct_send_rejects_unusable_request_txfee(
        self,
        mock_send: AsyncMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """A ``txfee`` too large to express in sat/vB is rejected, instead of
        sending with the configset fee the caller did not ask for."""
        client, token = authed_client
        state = get_daemon_state()
        state.config_overrides["POLICY"] = {"tx_fees": "5000"}

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/direct-send",
            json={
                "mixdepth": 0,
                "amount_sats": 1000,
                "destination": "bcrt1qdest",
                "txfee": 10**309,
            },
            headers=_auth_headers(token),
        )

        assert resp.status_code == 422
        mock_send.assert_not_called()

    def test_direct_send_while_taker_running(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.taker_running = True

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/direct-send",
            json={"mixdepth": 0, "amount_sats": 1000, "destination": "addr"},
            headers=_auth_headers(token),
        )
        assert resp.status_code == 400

    @patch("jmwalletd.send.do_direct_send")
    def test_direct_send_forwards_input_utxos(
        self,
        mock_send: AsyncMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """Explicit input UTXOs (issue #587) reach do_direct_send unchanged."""
        client, token = authed_client
        mock_send.return_value = Mock(
            txid="txid123",
            tx_hex="rawhex",
            hex="rawhex",
            inputs=[],
            outputs=[],
            locktime=0,
            version=2,
        )
        outpoint = f"{'aa' * 32}:0"

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/direct-send",
            json={
                "mixdepth": 0,
                "amount_sats": 1000,
                "destination": "bcrt1qdest",
                "input_utxos": [outpoint],
            },
            headers=_auth_headers(token),
        )

        assert resp.status_code == 200
        assert mock_send.call_args.kwargs["input_utxos"] == [outpoint]

    @patch("jmwalletd.send.do_direct_send")
    def test_direct_send_omitted_input_utxos_is_none(
        self,
        mock_send: AsyncMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        client, token = authed_client
        mock_send.return_value = Mock(
            txid="txid123",
            tx_hex="rawhex",
            hex="rawhex",
            inputs=[],
            outputs=[],
            locktime=0,
            version=2,
        )

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/direct-send",
            json={"mixdepth": 0, "amount_sats": 1000, "destination": "bcrt1qdest"},
            headers=_auth_headers(token),
        )

        assert resp.status_code == 200
        assert mock_send.call_args.kwargs["input_utxos"] is None

    @patch("jmwalletd.send.do_direct_send")
    def test_direct_send_rejects_unusable_input_utxo(
        self,
        mock_send: AsyncMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """A ValueError from the wallet layer (frozen/not-found/etc.) becomes a 400."""
        client, token = authed_client
        mock_send.side_effect = ValueError(f"Input UTXO {'aa' * 32}:0 not found in mixdepth 0")

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/direct-send",
            json={
                "mixdepth": 0,
                "amount_sats": 1000,
                "destination": "bcrt1qdest",
                "input_utxos": [f"{'aa' * 32}:0"],
            },
            headers=_auth_headers(token),
        )

        assert resp.status_code == 400
        assert "not found in mixdepth 0" in resp.json()["message"]


class TestDoCoinjoin:
    def test_start_coinjoin_requires_mnemonic(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.wallet_mnemonic = ""

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/coinjoin",
            json={
                "mixdepth": 0,
                "amount_sats": 100000,
                "destination": "bcrt1qdest",
                "counterparties": 3,
                "txfee": 500,
            },
            headers=_auth_headers(token),
        )

        assert resp.status_code == 404
        assert "Wallet mnemonic not available" in resp.json()["message"]

    @patch("jmwalletd._backend.get_backend", new_callable=AsyncMock)
    @patch("taker.taker.Taker")
    @patch("taker.config.TakerConfig")
    @patch("jmwalletd.routers.coinjoin.get_settings")
    @pytest.mark.parametrize(
        "input_utxos",
        [None, [f"{'aa' * 32}:0"]],
        ids=["omitted", "supplied"],
    )
    def test_start_coinjoin(
        self,
        mock_get_settings: Mock,
        mock_config: Mock,
        mock_taker_cls: Mock,
        mock_backend: AsyncMock,
        authed_client: tuple[TestClient, str],
        input_utxos: list[str] | None,
    ) -> None:
        client, token = authed_client
        state = get_daemon_state()
        mock_taker = AsyncMock()
        mock_taker.last_broadcast_policy = "random-peer"
        mock_taker.last_broadcast_method = "self-fallback"
        mock_taker.last_broadcast_fallback_reason = "peer_delivery_failed"
        mock_taker.state = TakerState.COMPLETE
        mock_taker.txid = "f" * 64
        mock_taker.last_failure_reason = None
        mock_taker_cls.return_value = mock_taker

        from pathlib import Path

        from jmcore.models import NetworkType
        from jmcore.settings import JoinMarketSettings

        expected_dirs = ["testdirectoryfakeaddress.onion:5222"]
        # A real settings object so the shared config builder exercises the
        # same attribute surface (backend, wallet, tor, taker) as production.
        mock_settings = JoinMarketSettings()
        mock_settings.data_dir = Path("/tmp/jm-test")
        mock_settings.network_config.network = NetworkType.SIGNET
        mock_settings.network_config.bitcoin_network = NetworkType.REGTEST
        mock_settings.network_config.directory_servers = expected_dirs
        mock_settings.bitcoin.backend_type = "descriptor_wallet"
        mock_settings.tor.socks_host = "127.0.0.1"
        mock_settings.tor.socks_port = 9050
        mock_settings.tor.stream_isolation = False
        mock_settings.taker.minimum_makers = 4
        mock_get_settings.return_value = mock_settings

        request_body: dict[str, Any] = {
            "mixdepth": 0,
            "amount_sats": 100000,
            "destination": "bcrt1qdest",
            "counterparties": 3,
            "txfee": 500,
        }
        if input_utxos is not None:
            request_body["input_utxos"] = input_utxos

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/coinjoin",
            json=request_body,
            headers=_auth_headers(token),
        )
        assert resp.status_code == 202
        run_id = resp.json()["run_id"]
        assert isinstance(run_id, str) and run_id

        _, kwargs = mock_config.call_args
        assert kwargs["mnemonic"].get_secret_value() == state.wallet_mnemonic
        assert kwargs["network"] == NetworkType.SIGNET
        assert kwargs["bitcoin_network"] == NetworkType.REGTEST
        assert kwargs["directory_servers"] == expected_dirs
        assert kwargs["data_dir"] == state.data_dir
        assert kwargs["socks_host"] == "127.0.0.1"
        assert kwargs["socks_port"] == 9050
        assert kwargs["stream_isolation"] is False
        # Policy settings must be forwarded (issue #530). minimum_makers is
        # capped to the 3 requested counterparties (from the policy default 4).
        assert kwargs["counterparty_count"] == 3
        assert kwargs["minimum_makers"] == 3
        assert kwargs["bondless_makers_allowance_require_zero_fee"] is True
        assert mock_backend.await_args is not None
        assert mock_backend.await_args.kwargs["network"] == "regtest"
        assert mock_taker.do_coinjoin.await_args.kwargs["input_utxos"] == input_utxos
        assert state.last_broadcast_policy == "random-peer"
        assert state.last_broadcast_method == "self-fallback"
        assert state.last_broadcast_fallback_reason == "peer_delivery_failed"
        assert state.last_taker_status == "complete"
        assert state.last_taker_txid == "f" * 64
        assert state.last_taker_error is None

        # The snapshot left after teardown is attributed to this request's run.
        status = client.get(
            "/api/v1/wallet/test_wallet.jmdat/taker/status",
            headers=_auth_headers(token),
        ).json()
        assert status["status"] == "complete"
        assert status["run_id"] == run_id

    @patch("jmwalletd._backend.get_backend", new_callable=AsyncMock)
    @patch("taker.taker.Taker")
    @patch("taker.config.TakerConfig")
    @patch("jmwalletd.routers.coinjoin.get_settings")
    def test_start_coinjoin_reports_failed_on_exception_before_any_phase(
        self,
        mock_get_settings: Mock,
        mock_config: Mock,
        mock_taker_cls: Mock,
        mock_backend: AsyncMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """A startup failure (e.g. no reachable directory server) must not
        report as "idle" -- that reads as "nothing happened" rather than "it
        failed" (issue #627 review)."""
        client, token = authed_client
        state = get_daemon_state()

        mock_taker = AsyncMock()
        mock_taker.state = TakerState.IDLE  # taker.start() raises before any transition
        mock_taker.txid = ""
        mock_taker.last_failure_reason = None
        mock_taker.last_broadcast_policy = None
        mock_taker.last_broadcast_method = None
        mock_taker.last_broadcast_fallback_reason = None
        mock_taker.start.side_effect = RuntimeError("Failed to connect to any directory server")
        mock_taker_cls.return_value = mock_taker

        from pathlib import Path

        from jmcore.models import NetworkType
        from jmcore.settings import JoinMarketSettings

        mock_settings = JoinMarketSettings()
        mock_settings.data_dir = Path("/tmp/jm-test")
        mock_settings.network_config.network = NetworkType.SIGNET
        mock_settings.network_config.bitcoin_network = NetworkType.REGTEST
        mock_settings.network_config.directory_servers = ["testdirectoryfakeaddress.onion:5222"]
        mock_settings.bitcoin.backend_type = "descriptor_wallet"
        mock_settings.tor.socks_host = "127.0.0.1"
        mock_settings.tor.socks_port = 9050
        mock_settings.tor.stream_isolation = False
        mock_settings.taker.minimum_makers = 4
        mock_get_settings.return_value = mock_settings

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/coinjoin",
            json={
                "mixdepth": 0,
                "amount_sats": 100000,
                "destination": "bcrt1qdest",
                "counterparties": 3,
                "txfee": 500,
            },
            headers=_auth_headers(token),
        )
        assert resp.status_code == 202

        assert state.last_taker_status == "failed"
        assert state.last_taker_txid is None
        assert "Failed to connect to any directory server" in (state.last_taker_error or "")
        status = client.get(
            "/api/v1/wallet/test_wallet.jmdat/taker/status",
            headers=_auth_headers(token),
        ).json()
        assert status["run_id"] == resp.json()["run_id"]

    @patch("jmwalletd._backend.get_backend", new_callable=AsyncMock)
    @patch("taker.taker.Taker")
    @patch("taker.config.TakerConfig")
    @patch("jmwalletd.routers.coinjoin.get_settings")
    @pytest.mark.parametrize(
        ("configset_tx_fees", "expected_fee_rate", "expected_target"),
        [(None, None, 3), ("2000", 2.0, None)],
        ids=["settings-default", "configset"],
    )
    def test_request_txfee_applies_to_that_coinjoin_only(
        self,
        mock_get_settings: Mock,
        mock_config: Mock,
        mock_taker_cls: Mock,
        mock_backend: AsyncMock,
        authed_client: tuple[TestClient, str],
        configset_tx_fees: str | None,
        expected_fee_rate: float | None,
        expected_target: int | None,
    ) -> None:
        """Regression (issue #636): ``txfee`` wins for the request it came with,
        and neither a later request nor the configset store sees it."""
        client, token = authed_client
        state = get_daemon_state()
        if configset_tx_fees is not None:
            state.config_overrides["POLICY"] = {"tx_fees": configset_tx_fees}
        overrides_before = {
            section: dict(fields) for section, fields in state.config_overrides.items()
        }

        mock_taker = AsyncMock()
        mock_taker.state = TakerState.COMPLETE
        mock_taker.txid = "f" * 64
        mock_taker.last_failure_reason = None
        mock_taker.last_broadcast_policy = None
        mock_taker.last_broadcast_method = None
        mock_taker.last_broadcast_fallback_reason = None
        mock_taker_cls.return_value = mock_taker

        from pathlib import Path

        from jmcore.models import NetworkType
        from jmcore.settings import JoinMarketSettings

        mock_settings = JoinMarketSettings()
        mock_settings.data_dir = Path("/tmp/jm-test")
        mock_settings.network_config.network = NetworkType.REGTEST
        mock_settings.network_config.directory_servers = ["testdirectoryfakeaddress.onion:5222"]
        mock_settings.bitcoin.backend_type = "descriptor_wallet"
        mock_settings.taker.fee_rate = None
        mock_settings.taker.fee_block_target = None
        mock_settings.wallet.default_fee_block_target = 3
        mock_get_settings.return_value = mock_settings

        body: dict[str, Any] = {
            "mixdepth": 0,
            "amount_sats": 100000,
            "destination": "bcrt1qdest",
            "counterparties": 3,
        }
        first = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/coinjoin",
            json={**body, "txfee": 40000},
            headers=_auth_headers(token),
        )
        assert first.status_code == 202
        second = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/coinjoin",
            json=body,
            headers=_auth_headers(token),
        )
        assert second.status_code == 202
        assert first.json()["run_id"] != second.json()["run_id"]

        assert len(mock_config.call_args_list) == 2
        first_kwargs, second_kwargs = (recorded.kwargs for recorded in mock_config.call_args_list)
        assert first_kwargs["fee_rate"] == 40.0
        assert first_kwargs["fee_block_target"] is None
        assert second_kwargs["fee_rate"] == expected_fee_rate
        assert second_kwargs["fee_block_target"] == expected_target
        assert state.config_overrides == overrides_before

    def test_failed_start_reports_no_run_id(self, authed_client: tuple[TestClient, str]) -> None:
        """A start that never scheduled a run returns no id to the caller, so
        taker/status must not report one either (issue #676)."""
        client, token = authed_client
        state = get_daemon_state()
        state.taker_run_id = "6" * 32  # from an earlier run

        def _fail(coro: Any) -> None:
            coro.close()
            raise RuntimeError("event loop unavailable")

        with patch("jmwalletd.routers.coinjoin.asyncio.create_task", side_effect=_fail):
            resp = client.post(
                "/api/v1/wallet/test_wallet.jmdat/taker/coinjoin",
                json={
                    "mixdepth": 0,
                    "amount_sats": 100000,
                    "destination": "bcrt1qdest",
                    "counterparties": 3,
                },
                headers=_auth_headers(token),
            )

        assert resp.status_code != 202
        assert state.taker_running is False
        status = client.get(
            "/api/v1/wallet/test_wallet.jmdat/taker/status",
            headers=_auth_headers(token),
        ).json()
        assert status["run_id"] is None
        assert status["status"] is None

    @patch("taker.taker.Taker")
    def test_coinjoin_rejects_unusable_request_txfee(
        self,
        mock_taker_cls: Mock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """Same rejection as on direct-send: no CoinJoin starts with a fee the
        caller did not ask for."""
        client, token = authed_client
        state = get_daemon_state()
        state.config_overrides["POLICY"] = {"tx_fees": "5000"}

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/taker/coinjoin",
            json={
                "mixdepth": 0,
                "amount_sats": 100000,
                "destination": "bcrt1qdest",
                "counterparties": 3,
                "txfee": 10**309,
            },
            headers=_auth_headers(token),
        )

        assert resp.status_code == 422
        mock_taker_cls.assert_not_called()
        assert state.taker_running is False


class TestStopCoinjoin:
    @patch("jmwalletd._backend.get_backend", new_callable=AsyncMock)
    @patch("taker.taker.Taker")
    @patch("taker.config.TakerConfig")
    @patch("jmwalletd.routers.coinjoin.get_settings")
    def test_stop_mid_run_reports_cancelled_not_the_leftover_phase(
        self,
        mock_get_settings: Mock,
        mock_config: Mock,
        mock_taker_cls: Mock,
        mock_backend: AsyncMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """/taker/stop cancels the background task rather than raising into
        it, so without explicit handling the snapshot is left holding
        whatever in-progress phase the taker happened to be in -- that is
        not the final status (issue #627 review)."""
        client, token = authed_client
        state = get_daemon_state()

        started = threading.Event()

        mock_taker = AsyncMock()
        mock_taker.state = TakerState.FETCHING_ORDERBOOK
        mock_taker.txid = ""
        mock_taker.last_failure_reason = None
        mock_taker.last_broadcast_policy = None
        mock_taker.last_broadcast_method = None
        mock_taker.last_broadcast_fallback_reason = None

        async def _blocks_until_cancelled(*_args: Any, **_kwargs: Any) -> None:
            started.set()
            await asyncio.sleep(10)  # cancelled by /taker/stop well before this elapses

        mock_taker.do_coinjoin.side_effect = _blocks_until_cancelled
        mock_taker_cls.return_value = mock_taker

        from pathlib import Path

        from jmcore.models import NetworkType
        from jmcore.settings import JoinMarketSettings

        mock_settings = JoinMarketSettings()
        mock_settings.data_dir = Path("/tmp/jm-test")
        mock_settings.network_config.network = NetworkType.SIGNET
        mock_settings.network_config.bitcoin_network = NetworkType.REGTEST
        mock_settings.network_config.directory_servers = ["testdirectoryfakeaddress.onion:5222"]
        mock_settings.bitcoin.backend_type = "descriptor_wallet"
        mock_settings.tor.socks_host = "127.0.0.1"
        mock_settings.tor.socks_port = 9050
        mock_settings.tor.stream_isolation = False
        mock_settings.taker.minimum_makers = 4
        mock_get_settings.return_value = mock_settings

        # A bare (non-context-managed) TestClient tears its portal down and
        # cancels any leftover background asyncio task after every single
        # call, which would kill our still-"running" task before the second
        # request even lands. Entering it as a context manager keeps one
        # portal (and therefore the scheduled task) alive across both calls,
        # matching a real client's two separate HTTP requests.
        with client:
            resp = client.post(
                "/api/v1/wallet/test_wallet.jmdat/taker/coinjoin",
                json={
                    "mixdepth": 0,
                    "amount_sats": 100000,
                    "destination": "bcrt1qdest",
                    "counterparties": 3,
                    "txfee": 500,
                },
                headers=_auth_headers(token),
            )
            assert resp.status_code == 202
            run_id = resp.json()["run_id"]
            assert started.wait(timeout=5), "background taker task never started"
            assert state.taker_running is True, "task must still be running when stop is called"

            live = client.get(
                "/api/v1/wallet/test_wallet.jmdat/taker/status",
                headers=_auth_headers(token),
            ).json()
            assert live["running"] is True
            assert live["run_id"] == run_id

            resp = client.get(
                "/api/v1/wallet/test_wallet.jmdat/taker/stop",
                headers=_auth_headers(token),
            )
            assert resp.status_code == 202

            final = client.get(
                "/api/v1/wallet/test_wallet.jmdat/taker/status",
                headers=_auth_headers(token),
            ).json()
            assert final["status"] == "cancelled"
            assert final["run_id"] == run_id

        # The taker shares the open wallet, which must survive a stop.
        assert mock_taker.stop.await_args_list
        for stop_call in mock_taker.stop.await_args_list:
            assert stop_call.kwargs == {"close_wallet": False}

        assert state.last_taker_status == "cancelled"
        assert state.last_taker_txid is None

    @patch("jmwalletd._backend.get_backend", new_callable=AsyncMock)
    @patch("taker.taker.Taker")
    @patch("taker.config.TakerConfig")
    @patch("jmwalletd.routers.coinjoin.get_settings")
    def test_stop_after_broadcast_keeps_complete_status_and_txid(
        self,
        mock_get_settings: Mock,
        mock_config: Mock,
        mock_taker_cls: Mock,
        mock_backend: AsyncMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """A stop racing a just-completed broadcast must not overwrite the
        good outcome: the txid is only ever set once the broadcast already
        succeeded, so cancellation past that point has nothing left to
        cancel (issue #627 review)."""
        client, token = authed_client
        state = get_daemon_state()

        started = threading.Event()

        mock_taker = AsyncMock()
        mock_taker.state = TakerState.COMPLETE
        mock_taker.txid = "e" * 64
        mock_taker.last_failure_reason = None
        mock_taker.last_broadcast_policy = None
        mock_taker.last_broadcast_method = None
        mock_taker.last_broadcast_fallback_reason = None

        async def _completes_then_blocks(*_args: Any, **_kwargs: Any) -> None:
            # The broadcast already happened by the time cancellation lands
            # (e.g. it raced a client-initiated /taker/stop).
            started.set()
            await asyncio.sleep(10)

        mock_taker.do_coinjoin.side_effect = _completes_then_blocks
        mock_taker_cls.return_value = mock_taker

        from pathlib import Path

        from jmcore.models import NetworkType
        from jmcore.settings import JoinMarketSettings

        mock_settings = JoinMarketSettings()
        mock_settings.data_dir = Path("/tmp/jm-test")
        mock_settings.network_config.network = NetworkType.SIGNET
        mock_settings.network_config.bitcoin_network = NetworkType.REGTEST
        mock_settings.network_config.directory_servers = ["testdirectoryfakeaddress.onion:5222"]
        mock_settings.bitcoin.backend_type = "descriptor_wallet"
        mock_settings.tor.socks_host = "127.0.0.1"
        mock_settings.tor.socks_port = 9050
        mock_settings.tor.stream_isolation = False
        mock_settings.taker.minimum_makers = 4
        mock_get_settings.return_value = mock_settings

        # See the comment in TestStopCoinjoin's other test: a persistent
        # portal is required to keep the background task alive across the
        # two separate calls below.
        with client:
            resp = client.post(
                "/api/v1/wallet/test_wallet.jmdat/taker/coinjoin",
                json={
                    "mixdepth": 0,
                    "amount_sats": 100000,
                    "destination": "bcrt1qdest",
                    "counterparties": 3,
                    "txfee": 500,
                },
                headers=_auth_headers(token),
            )
            assert resp.status_code == 202
            assert started.wait(timeout=5), "background taker task never started"

            resp = client.get(
                "/api/v1/wallet/test_wallet.jmdat/taker/stop",
                headers=_auth_headers(token),
            )
            assert resp.status_code == 202

        assert state.last_taker_status == "complete"
        assert state.last_taker_txid == "e" * 64


class TestBuildCoinjoinTakerConfig:
    """``build_coinjoin_taker_config`` must forward ``[taker]`` policy settings.

    Regression (issue #530): the one-shot coinjoin endpoint built a
    ``TakerConfig`` with only network/Tor/directory fields, so policy settings
    like ``minimum_makers`` and ``bondless_require_zero_fee`` fell back to
    defaults. A request for fewer makers than the policy minimum then failed
    with ``Not enough makers selected``.
    """

    def _settings(
        self,
        *,
        minimum_makers: int = 4,
        bondless_require_zero_fee: bool = True,
        fee_rate: float | None = None,
        fee_block_target: int | None = None,
        tx_broadcast: str = "random-peer",
    ) -> object:
        from pathlib import Path

        from jmcore.models import NetworkType
        from jmcore.settings import JoinMarketSettings

        # A real settings object (not a hand-maintained stub) so the shared
        # kwargs builder exercises the same attribute surface as production.
        settings = JoinMarketSettings()
        settings.data_dir = Path("/tmp/jm-test")
        settings.network_config.network = NetworkType.REGTEST
        settings.network_config.directory_servers = []
        settings.bitcoin.backend_type = "descriptor_wallet"
        settings.tor.socks_host = "127.0.0.1"
        settings.tor.socks_port = 9050
        settings.tor.stream_isolation = True
        settings.tor.connection_timeout = 120.0
        settings.taker.minimum_makers = minimum_makers
        settings.taker.max_cj_fee_abs = 500
        settings.taker.max_cj_fee_rel = "0.001"
        settings.taker.tx_fee_factor = 0.2
        settings.taker.fee_rate = fee_rate
        settings.taker.fee_block_target = fee_block_target
        settings.taker.bondless_makers_allowance = 0.2
        settings.taker.bond_value_exponent = 1.3
        settings.taker.bondless_require_zero_fee = bondless_require_zero_fee
        settings.taker.maker_timeout_sec = 60
        settings.taker.order_wait_time = 120.0
        settings.taker.orderbook_min_wait = 45.0
        settings.taker.orderbook_quiet_period = 20.0
        settings.taker.tx_broadcast = tx_broadcast
        settings.taker.broadcast_peer_count = 3
        settings.taker.rescan_interval_sec = 600
        settings.taker.pending_tx_abandon_hours = 24
        settings.taker.taker_utxo_age = 5
        settings.taker.taker_utxo_retries = 3
        settings.taker.taker_utxo_amtpercent = 20
        settings.wallet.mixdepth_count = 5
        settings.wallet.gap_limit = 20
        settings.wallet.scan_range = 1000
        settings.wallet.dust_threshold = 27300
        settings.wallet.max_sats_freeze_reuse = -1
        settings.wallet.max_fee_rate_sat_vb = 1000.0
        settings.wallet.default_fee_block_target = 3
        return settings

    def _body(
        self,
        *,
        counterparties: int = 3,
        mixdepth: int = 0,
        amount_sats: int = 100_000,
        destination: str = "bcrt1qdest",
        txfee: int | None = None,
    ) -> object:
        from types import SimpleNamespace

        return SimpleNamespace(
            counterparties=counterparties,
            mixdepth=mixdepth,
            amount_sats=amount_sats,
            destination=destination,
            txfee=txfee,
        )

    def _build(
        self,
        *,
        body: object,
        jm_settings: object,
        config_overrides: dict[str, dict[str, str]] | None = None,
    ) -> dict[str, object]:
        from jmwalletd.routers.coinjoin import build_coinjoin_taker_config

        captured: dict[str, object] = {}

        def fake_taker_config_cls(**kwargs: object) -> object:
            captured.update(kwargs)
            return Mock()

        build_coinjoin_taker_config(
            body=body,
            mnemonic="dummy",
            jm_settings=jm_settings,
            taker_config_cls=fake_taker_config_cls,
            config_overrides=config_overrides,
        )
        return captured

    def test_caps_minimum_makers_at_requested_counterparties(self) -> None:
        captured = self._build(
            body=self._body(counterparties=2),
            jm_settings=self._settings(minimum_makers=4),
        )
        assert captured["counterparty_count"] == 2
        assert captured["minimum_makers"] == 2

    def test_keeps_policy_minimum_when_request_count_is_higher(self) -> None:
        captured = self._build(
            body=self._body(counterparties=6),
            jm_settings=self._settings(minimum_makers=4),
        )
        assert captured["counterparty_count"] == 6
        assert captured["minimum_makers"] == 4

    def test_forwards_bondless_require_zero_fee(self) -> None:
        captured = self._build(
            body=self._body(),
            jm_settings=self._settings(bondless_require_zero_fee=False),
        )
        assert captured["bondless_makers_allowance_require_zero_fee"] is False

    def test_forwards_core_taker_policy_fields(self) -> None:
        from taker.config import MaxCjFee

        captured = self._build(body=self._body(), jm_settings=self._settings())
        max_cj_fee = captured["max_cj_fee"]
        assert isinstance(max_cj_fee, MaxCjFee)
        assert max_cj_fee.abs_fee == 500
        assert captured["tx_fee_factor"] == 0.2
        assert captured["maker_timeout_sec"] == 60
        assert captured["order_wait_time"] == 120.0
        # Regression: the adaptive orderbook-wait knobs must be forwarded too,
        # not fall back to the TakerConfig defaults (30.0 / 15.0).
        assert captured["orderbook_min_wait"] == 45.0
        assert captured["orderbook_quiet_period"] == 20.0
        assert captured["broadcast_peer_count"] == 3
        assert captured["taker_utxo_age"] == 5

    def test_fee_rate_takes_precedence_over_block_target(self) -> None:
        captured = self._build(
            body=self._body(),
            jm_settings=self._settings(fee_rate=12.5, fee_block_target=6),
        )
        assert captured["fee_rate"] == 12.5
        assert captured["fee_block_target"] is None

    def test_falls_back_to_wallet_default_block_target(self) -> None:
        captured = self._build(
            body=self._body(),
            jm_settings=self._settings(fee_rate=None, fee_block_target=None),
        )
        assert captured["fee_rate"] is None
        # Wallet default block target (3) is used when no fee policy is set.
        assert captured["fee_block_target"] == 3

    def test_invalid_tx_broadcast_falls_back_to_multiple_peers(self) -> None:
        from taker.config import BroadcastPolicy

        captured = self._build(
            body=self._body(),
            jm_settings=self._settings(tx_broadcast="not-a-policy"),
        )
        assert captured["tx_broadcast"] == BroadcastPolicy.MULTIPLE_PEERS

    # Regression (issue #566): fee policy set via configset (JAM's fee modal)
    # must reach the taker config; it used to be stored but never applied, so
    # neutrino users hit "Cannot use --block-target with neutrino backend"
    # even after choosing a sat/vB rate in the UI.

    def test_configset_tx_fees_rate_overrides_default_block_target(self) -> None:
        captured = self._build(
            body=self._body(),
            jm_settings=self._settings(fee_rate=None, fee_block_target=None),
            config_overrides={"POLICY": {"tx_fees": "5000"}},
        )
        assert captured["fee_rate"] == 5.0
        assert captured["fee_block_target"] is None

    def test_configset_tx_fees_rate_overrides_settings_fee_rate(self) -> None:
        captured = self._build(
            body=self._body(),
            jm_settings=self._settings(fee_rate=12.5),
            config_overrides={"POLICY": {"tx_fees": "2000"}},
        )
        assert captured["fee_rate"] == 2.0
        assert captured["fee_block_target"] is None

    def test_configset_tx_fees_block_target(self) -> None:
        captured = self._build(
            body=self._body(),
            jm_settings=self._settings(fee_rate=None, fee_block_target=None),
            config_overrides={"POLICY": {"tx_fees": "6"}},
        )
        assert captured["fee_rate"] is None
        assert captured["fee_block_target"] == 6

    def test_configset_max_cj_fee_and_factor_overrides(self) -> None:
        captured = self._build(
            body=self._body(),
            jm_settings=self._settings(),
            config_overrides={
                "POLICY": {
                    "max_cj_fee_abs": "30000",
                    "max_cj_fee_rel": "0.0003",
                    "max_sweep_fee_change": "1.25",
                    "tx_fees_factor": "0.5",
                }
            },
        )
        max_cj_fee: Any = captured["max_cj_fee"]
        assert max_cj_fee.abs_fee == 30000
        assert max_cj_fee.rel_fee == "0.0003"
        assert captured["max_sweep_fee_change"] == 1.25
        assert captured["tx_fee_factor"] == 0.5

    def test_invalid_configset_values_fall_back_to_settings(self) -> None:
        captured = self._build(
            body=self._body(),
            jm_settings=self._settings(fee_rate=None, fee_block_target=None),
            config_overrides={"POLICY": {"tx_fees": "garbage"}},
        )
        assert captured["fee_rate"] is None
        assert captured["fee_block_target"] == 3

    # Regression (issue #636): the fee picked on JAM's Send page arrives only as
    # ``txfee`` in the request body and must win over configset for this
    # CoinJoin, including switching between a rate and a block target.

    def test_request_txfee_rate_clears_configset_block_target(self) -> None:
        captured = self._build(
            body=self._body(txfee=25000),
            jm_settings=self._settings(fee_rate=None, fee_block_target=None),
            config_overrides={"POLICY": {"tx_fees": "6"}},
        )
        assert captured["fee_rate"] == 25.0
        assert captured["fee_block_target"] is None

    def test_request_txfee_block_target_clears_configset_rate(self) -> None:
        captured = self._build(
            body=self._body(txfee=2),
            jm_settings=self._settings(fee_rate=None, fee_block_target=None),
            config_overrides={"POLICY": {"tx_fees": "5000"}},
        )
        assert captured["fee_rate"] is None
        assert captured["fee_block_target"] == 2

    def test_request_txfee_block_target_wins_over_settings_fee_rate(self) -> None:
        captured = self._build(
            body=self._body(txfee=4),
            jm_settings=self._settings(fee_rate=12.5),
        )
        assert captured["fee_rate"] is None
        assert captured["fee_block_target"] == 4

    @pytest.mark.parametrize("txfee", [None, 0], ids=["omitted", "zero"])
    def test_omitted_or_zero_request_txfee_keeps_configset(self, txfee: int | None) -> None:
        rate = self._build(
            body=self._body(txfee=txfee),
            jm_settings=self._settings(fee_rate=None, fee_block_target=None),
            config_overrides={"POLICY": {"tx_fees": "5000"}},
        )
        assert rate["fee_rate"] == 5.0
        assert rate["fee_block_target"] is None

        target = self._build(
            body=self._body(txfee=txfee),
            jm_settings=self._settings(fee_rate=None, fee_block_target=None),
            config_overrides={"POLICY": {"tx_fees": "6"}},
        )
        assert target["fee_rate"] is None
        assert target["fee_block_target"] == 6

        default = self._build(
            body=self._body(txfee=txfee),
            jm_settings=self._settings(fee_rate=None, fee_block_target=None),
        )
        assert default["fee_rate"] is None
        assert default["fee_block_target"] == 3


class TestStartMaker:
    def test_start_maker_requires_mnemonic(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.wallet_mnemonic = ""

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/maker/start",
            json={
                "txfee": "1000",
                "cjfee_a": "500",
                "cjfee_r": "0.002",
                "ordertype": "sw0reloffer",
                "minsize": "100000",
            },
            headers=_auth_headers(token),
        )

        assert resp.status_code == 404
        assert "Wallet mnemonic not available" in resp.json()["message"]

    @patch("jmwalletd._backend.get_backend", new_callable=AsyncMock)
    @patch("maker.bot.MakerBot")
    @patch("maker.config.MakerConfig")
    def test_start_maker(
        self,
        mock_config: Mock,
        mock_maker_cls: Mock,
        mock_backend: AsyncMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        client, token = authed_client
        mock_maker = AsyncMock()
        mock_maker.nick = "JmMaker"
        mock_maker.current_offers = []
        mock_maker_cls.return_value = mock_maker

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/maker/start",
            json={
                "txfee": "1000",
                "cjfee_a": "500",
                "cjfee_r": "0.002",
                "ordertype": "sw0reloffer",
                "minsize": "100000",
            },
            headers=_auth_headers(token),
        )
        if resp.status_code != 202:
            print(f"Error response: {resp.text}")
        assert resp.status_code == 202

    @patch("jmwalletd._backend.get_backend", new_callable=AsyncMock)
    @patch("maker.bot.MakerBot")
    @patch("jmwalletd.routers.coinjoin.get_settings")
    @pytest.mark.parametrize("allow_clearnet_connections", [False, True])
    @pytest.mark.parametrize("merge_algorithm", ["gradual", "greediest"])
    def test_start_maker_uses_runtime_settings(
        self,
        mock_get_settings: Mock,
        mock_maker_cls: Mock,
        mock_backend: AsyncMock,
        authed_client: tuple[TestClient, str],
        allow_clearnet_connections: bool,
        merge_algorithm: str,
    ) -> None:
        """REST makers retain request offers and configured runtime policy."""
        client, token = authed_client
        state = get_daemon_state()
        mock_maker = AsyncMock()
        mock_maker.nick = "JmMaker"
        mock_maker.current_offers = []
        mock_maker_cls.return_value = mock_maker

        from pathlib import Path

        from jmcore.models import NetworkType, OfferType
        from jmcore.settings import JoinMarketSettings
        from maker.config import MakerConfig

        expected_dirs = ["testdirectoryfakeaddress.onion:5222"]
        mock_settings = JoinMarketSettings()
        mock_settings.network_config.network = NetworkType.SIGNET
        mock_settings.network_config.bitcoin_network = NetworkType.REGTEST
        mock_settings.network_config.directory_servers = expected_dirs
        mock_settings.network_config.allow_clearnet_connections = allow_clearnet_connections
        mock_settings.network_config.nick_auth_mode = "require_verified"
        expected_ids = {expected_dirs[0]: "test:walletd-directory"}
        mock_settings.network_config.nick_auth_directory_ids = expected_ids
        mock_settings.tor.socks_host = "127.0.0.1"
        mock_settings.tor.socks_port = 9050
        mock_settings.tor.stream_isolation = False
        mock_settings.tor.connection_timeout = 45.0
        mock_settings.tor.control_host = "127.0.0.2"
        mock_settings.tor.control_port = 9052
        mock_settings.tor.cookie_path = "/tmp/walletd-control.cookie"
        mock_settings.tor.target_host = "maker-service"
        # Offer values are deliberately different from the request below: the
        # REST body remains the source of truth for its single offer.
        mock_settings.maker.offer_type = "sw0absoffer"
        mock_settings.maker.min_size = 200_000
        mock_settings.maker.cj_fee_relative = "0.003"
        mock_settings.maker.cj_fee_absolute = 700
        mock_settings.maker.tx_fee_contribution = 800
        mock_settings.maker.dual_offers = True
        mock_settings.maker.cjfee_factor = 0.15
        mock_settings.maker.txfee_contribution_factor = 0.45
        mock_settings.maker.size_factor = 0.25
        mock_settings.maker.min_confirmations = 7
        mock_settings.maker.allow_mixdepth_zero_merge = True
        mock_settings.maker.merge_algorithm = merge_algorithm
        mock_settings.maker.mixdepth_selection_policy = "concentrated"
        mock_settings.maker.min_fee_rate_sat_vb = 2.5
        mock_settings.maker.min_fee_block_target = 12
        mock_settings.wallet.max_fee_rate_sat_vb = 777.0
        mock_settings.maker.session_timeout_sec = 600
        mock_settings.maker.pre_sign_timeout_sec = 120
        mock_settings.maker.identity_renewal_min_sec = 61
        mock_settings.maker.identity_renewal_max_sec = 121
        mock_settings.maker.identity_grace_sec = 90
        mock_settings.maker.identity_rotation_quiet_min_sec = 17
        mock_settings.maker.identity_rotation_quiet_max_sec = 29
        mock_settings.maker.pending_tx_timeout_min = 15
        mock_settings.maker.pending_tx_abandon_hours = 96
        mock_settings.maker.rescan_interval_sec = 780
        mock_settings.maker.onion_host = "rest-maker.example.onion"
        mock_settings.maker.onion_serving_host = "0.0.0.0"
        mock_settings.maker.onion_serving_port = 5223
        mock_settings.maker.message_rate_limit = 11
        mock_settings.maker.message_burst_limit = 111
        mock_settings.maker.offer_reannounce_delay_max = 432
        mock_settings.maker.directory_reconnect_interval = 75
        mock_settings.maker.directory_reconnect_max_retries = 8
        mock_settings.maker.directory_startup_timeout = 180
        mock_settings.maker.orderbook_rate_limit = 2
        mock_settings.maker.orderbook_rate_interval = 15.0
        mock_settings.maker.orderbook_violation_ban_threshold = 101
        mock_settings.maker.orderbook_violation_warning_threshold = 11
        mock_settings.maker.orderbook_violation_severe_threshold = 51
        mock_settings.maker.orderbook_ban_duration = 7200.0
        mock_settings.maker.directory_orderbook_response_burst = 400
        mock_settings.maker.directory_orderbook_response_refill_per_second = 40.5
        mock_settings.maker.direct_orderbook_response_burst = 50
        mock_settings.maker.direct_orderbook_response_refill_per_second = 5.5
        mock_get_settings.return_value = mock_settings

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/maker/start",
            json={
                "txfee": "1000",
                "cjfee_a": "500",
                "cjfee_r": "0.002",
                "ordertype": "sw0reloffer",
                "minsize": "100000",
            },
            headers=_auth_headers(token),
        )
        assert resp.status_code == 202

        maker_config = mock_maker_cls.call_args.kwargs["config"]
        assert isinstance(maker_config, MakerConfig)
        assert maker_config.mnemonic.get_secret_value() == state.wallet_mnemonic
        assert maker_config.network == NetworkType.SIGNET
        assert maker_config.bitcoin_network == NetworkType.REGTEST
        assert maker_config.data_dir == state.data_dir
        assert maker_config.directory_servers == expected_dirs
        assert maker_config.allow_clearnet_connections is allow_clearnet_connections
        assert maker_config.nick_auth_mode == "require_verified"
        assert maker_config.nick_auth_directory_ids == expected_ids
        assert maker_config.socks_host == "127.0.0.1"
        assert maker_config.socks_port == 9050
        assert maker_config.stream_isolation is False
        assert maker_config.connection_timeout == 45.0
        assert maker_config.tor_control.host == "127.0.0.2"
        assert maker_config.tor_control.port == 9052
        assert maker_config.tor_control.cookie_path == Path("/tmp/walletd-control.cookie")
        assert maker_config.tor_target_host == "maker-service"
        assert maker_config.onion_host == "rest-maker.example.onion"
        assert maker_config.onion_serving_host == "0.0.0.0"
        assert maker_config.onion_serving_port == 5223
        assert maker_config.offer_type is OfferType.SW0_RELATIVE
        assert maker_config.min_size == 100_000
        assert maker_config.cj_fee_relative == "0.002"
        assert maker_config.cj_fee_absolute == 500
        assert maker_config.tx_fee_contribution == 1000
        assert maker_config.offer_configs == []
        assert maker_config.cjfee_factor == 0.15
        assert maker_config.txfee_contribution_factor == 0.45
        assert maker_config.size_factor == 0.25
        assert maker_config.min_confirmations == 7
        assert maker_config.allow_mixdepth_zero_merge is True
        assert maker_config.merge_algorithm.value == merge_algorithm
        assert str(maker_config.mixdepth_selection_policy) == "concentrated"
        assert maker_config.min_fee_rate_sat_vb == 2.5
        assert maker_config.min_fee_block_target == 12
        assert maker_config.max_fee_rate_sat_vb == 777.0
        assert maker_config.session_timeout_sec == 600
        assert maker_config.pre_sign_timeout_sec == 120
        assert maker_config.identity_renewal_min_sec == 61
        assert maker_config.identity_renewal_max_sec == 121
        assert maker_config.identity_grace_sec == 90
        assert maker_config.identity_rotation_quiet_min_sec == 17
        assert maker_config.identity_rotation_quiet_max_sec == 29
        assert maker_config.pending_tx_timeout_min == 15
        assert maker_config.pending_tx_abandon_hours == 96
        assert maker_config.rescan_interval_sec == 780
        assert maker_config.message_rate_limit == 11
        assert maker_config.message_burst_limit == 111
        assert maker_config.offer_reannounce_delay_max == 432
        assert maker_config.directory_reconnect_interval == 75
        assert maker_config.directory_reconnect_max_retries == 8
        assert maker_config.directory_startup_timeout == 180
        assert maker_config.orderbook_rate_limit == 2
        assert maker_config.orderbook_rate_interval == 15.0
        assert maker_config.orderbook_violation_ban_threshold == 101
        assert maker_config.orderbook_violation_warning_threshold == 11
        assert maker_config.orderbook_violation_severe_threshold == 51
        assert maker_config.orderbook_ban_duration == 7200.0
        assert maker_config.directory_orderbook_response_burst == 400
        assert maker_config.directory_orderbook_response_refill_per_second == 40.5
        assert maker_config.direct_orderbook_response_burst == 50
        assert maker_config.direct_orderbook_response_refill_per_second == 5.5

    @patch("jmwalletd.routers.coinjoin.remove_nick_state")
    @patch("jmwalletd.routers.coinjoin.write_nick_state")
    @patch("jmwalletd._backend.get_backend", new_callable=AsyncMock)
    @patch("maker.bot.MakerBot")
    @patch("maker.config.MakerConfig")
    def test_start_maker_writes_nick_state(
        self,
        mock_config: Mock,
        mock_maker_cls: Mock,
        mock_backend: AsyncMock,
        mock_write_nick: Mock,
        mock_remove_nick: Mock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        """Starting the maker via jmwalletd must write the nick state file."""
        client, token = authed_client
        state = get_daemon_state()
        mock_maker = AsyncMock()
        mock_maker.nick = "J5TestNickWalletd"
        mock_maker.current_offers = []

        async def rotate_then_stop() -> None:
            callback = mock_maker_cls.call_args.kwargs["nick_change_callback"]
            callback("J5TestNickWalletd", "J5RotatedNickWalletd")
            assert state.nickname == "J5RotatedNickWalletd"

        mock_maker.start.side_effect = rotate_then_stop
        mock_maker_cls.return_value = mock_maker

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/maker/start",
            json={
                "txfee": "1000",
                "cjfee_a": "500",
                "cjfee_r": "0.002",
                "ordertype": "sw0reloffer",
                "minsize": "100000",
            },
            headers=_auth_headers(token),
        )
        assert resp.status_code == 202

        # Allow the background asyncio task to run to completion.
        time.sleep(0.1)

        assert mock_write_nick.call_args_list == [
            call(state.data_dir, "maker", "J5TestNickWalletd"),
            call(state.data_dir, "maker", "J5RotatedNickWalletd"),
        ]
        mock_remove_nick.assert_called_once_with(state.data_dir, "maker")

    @patch("jmwalletd._backend.get_backend", new_callable=AsyncMock)
    @patch("maker.bot.MakerBot")
    @patch("maker.config.MakerConfig")
    def test_failed_maker_is_stopped_before_state_is_cleared(
        self,
        mock_config: Mock,
        mock_maker_cls: Mock,
        mock_backend: AsyncMock,
        authed_client: tuple[TestClient, str],
    ) -> None:
        client, token = authed_client
        state = get_daemon_state()
        mock_maker = AsyncMock()
        mock_maker.nick = "J5ExpiredMaker"
        mock_maker.start.side_effect = RuntimeError("certificate expired")
        mock_maker_cls.return_value = mock_maker

        resp = client.post(
            "/api/v1/wallet/test_wallet.jmdat/maker/start",
            json={
                "txfee": "1000",
                "cjfee_a": "500",
                "cjfee_r": "0.002",
                "ordertype": "sw0reloffer",
                "minsize": "100000",
            },
            headers=_auth_headers(token),
        )
        assert resp.status_code == 202

        time.sleep(0.1)

        mock_maker.stop.assert_awaited_once()
        mock_backend.return_value.close.assert_awaited_once()
        assert state._maker_ref is None
        assert state.coinjoin_state == CoinjoinState.NOT_RUNNING


class TestStopMaker:
    def test_stop_maker(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.activate_coinjoin_state(CoinjoinState.MAKER_RUNNING)
        state.maker_running = True

        mock_maker = AsyncMock()
        state._maker_ref = mock_maker

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/maker/stop",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 202
        assert state.maker_running is False
        assert state.coinjoin_state == CoinjoinState.NOT_RUNNING
        assert state._maker_ref is None

    def test_stop_maker_not_running(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.maker_running = False
        # Ensure wallet is loaded so we don't get 401
        if state.wallet_service is None:
            state.wallet_service = Mock()

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/maker/stop",
            headers=_auth_headers(token),
        )
        # ServiceNotStarted is a 401 in jmwalletd/errors.py
        assert resp.status_code == 401


class TestTakerStatus:
    """GET /taker/status (issue #627): status/txid/error, live or snapshotted."""

    def test_no_run_yet(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/taker/status",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body == {
            "running": False,
            "status": None,
            "txid": None,
            "error": None,
            "broadcast_method": None,
            "run_id": None,
        }

    def test_reads_live_off_a_running_taker(self, authed_client: tuple[TestClient, str]) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state.activate_coinjoin_state(CoinjoinState.TAKER_RUNNING)

        mock_taker = Mock()
        mock_taker.state = TakerState.BROADCASTING
        mock_taker.txid = ""
        mock_taker.last_failure_reason = None
        mock_taker.last_broadcast_method = None
        state._taker_ref = mock_taker
        state.taker_run_id = "1" * 32
        # A stale snapshot from a previous run must not leak through while
        # a new one is live.
        state.last_taker_status = "failed"
        state.last_taker_txid = None
        state.last_taker_error = "previous run: no counterparties found"

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/taker/status",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        assert resp.json() == {
            "running": True,
            "status": "broadcasting",
            "txid": None,
            "error": None,
            "broadcast_method": None,
            "run_id": "1" * 32,
        }

    def test_running_is_false_during_a_tumble_even_though_taker_running_is_true(
        self, authed_client: tuple[TestClient, str]
    ) -> None:
        """``taker_running`` is also set while a tumbler plan is driving its
        own takers (see ``activate_coinjoin_state``), and ``_taker_ref`` stays
        ``None`` throughout since the tumbler manages its takers internally.
        Without deriving ``running`` from ``coinjoin_state`` specifically, a
        tumble in progress would surface a stale single-shot snapshot
        underneath a misleading ``running: true`` (issue #627 review)."""
        client, token = authed_client
        state = get_daemon_state()
        state.activate_coinjoin_state(CoinjoinState.TUMBLER_RUNNING)
        assert state.taker_running is True  # the pre-existing, broader flag
        assert state._taker_ref is None

        # Leftover from an earlier single-shot call, before the tumble started.
        state.last_taker_status = "complete"
        state.last_taker_txid = "b" * 64
        state.last_taker_error = None
        state.taker_run_id = "2" * 32

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/taker/status",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        assert resp.json()["running"] is False
        # The leftover snapshot keeps its own run's id, so a caller waiting on
        # a different run cannot mistake it for its outcome.
        assert resp.json()["run_id"] == "2" * 32

    def test_completed_status_includes_broadcast_method(
        self, authed_client: tuple[TestClient, str]
    ) -> None:
        """``status == "complete"`` alone does not mean a verified broadcast:
        a peer policy without mempool access reports completion once a maker
        accepted delivery. Callers need ``broadcast_method`` to tell that
        apart from a self-broadcast (issue #627 review)."""
        client, token = authed_client
        state = get_daemon_state()
        state._taker_ref = None
        state.taker_running = False
        state.last_taker_status = "complete"
        state.last_taker_txid = "c" * 64
        state.last_taker_error = None
        state.last_broadcast_method = "makers-unverified:2"

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/taker/status",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        assert resp.json()["broadcast_method"] == "makers-unverified:2"

    def test_reports_completed_snapshot_after_teardown(
        self, authed_client: tuple[TestClient, str]
    ) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state._taker_ref = None
        state.taker_running = False
        state.last_taker_status = "complete"
        state.last_taker_txid = "a" * 64
        state.last_taker_error = None
        state.taker_run_id = "3" * 32

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/taker/status",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        assert resp.json() == {
            "running": False,
            "status": "complete",
            "txid": "a" * 64,
            "error": None,
            "broadcast_method": None,
            "run_id": "3" * 32,
        }

    def test_reports_failed_snapshot_with_error_after_teardown(
        self, authed_client: tuple[TestClient, str]
    ) -> None:
        client, token = authed_client
        state = get_daemon_state()
        state._taker_ref = None
        state.taker_running = False
        state.last_taker_status = "failed"
        state.last_taker_txid = None
        state.last_taker_error = "No suitable counterparties found."
        state.taker_run_id = "4" * 32

        resp = client.get(
            "/api/v1/wallet/test_wallet.jmdat/taker/status",
            headers=_auth_headers(token),
        )
        assert resp.status_code == 200
        assert resp.json() == {
            "running": False,
            "status": "failed",
            "txid": None,
            "error": "No suitable counterparties found.",
            "broadcast_method": None,
            "run_id": "4" * 32,
        }
