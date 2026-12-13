"""Tests for MempoolAPI transport selection and proxy safety."""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from jmcore.mempool_api import MAX_JSON_RESPONSE_BYTES, MempoolAPI, MempoolAPIError

BASE_URL = "https://mempool.example/api"
TXID = "ab" * 32


def mock_api(
    handler: Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]],
    timeout: float = 5.0,
) -> MempoolAPI:
    """Build an API whose client only talks to an in-process handler.

    Fully buffered handler responses are re-streamed in chunks so the client
    sees an unread body, as it would from a real transport.
    """

    async def streaming_handler(request: httpx.Request) -> httpx.Response:
        response = handler(request)
        if inspect.isawaitable(response):
            response = await response
        if not response.is_stream_consumed:
            return response
        data = response.content

        async def chunks() -> AsyncIterator[bytes]:
            for i in range(0, len(data), 64 * 1024):
                yield data[i : i + 64 * 1024]

        return httpx.Response(response.status_code, headers=response.headers, content=chunks())

    api = MempoolAPI(BASE_URL, timeout=timeout, trust_env=False)
    api.client = httpx.AsyncClient(
        transport=httpx.MockTransport(streaming_handler), follow_redirects=False
    )
    return api


def tx_json(vin_count: int = 1) -> dict[str, object]:
    return {
        "txid": TXID,
        "version": 2,
        "locktime": 0,
        "size": 100,
        "weight": 400,
        "fee": 10,
        "vin": [{"txid": "cd" * 32, "vout": i} for i in range(vin_count)],
        "vout": [
            {
                "scriptpubkey": "0014" + "00" * 20,
                "scriptpubkey_asm": "OP_0",
                "scriptpubkey_type": "v0_p2wpkh",
                "value": 1234,
            }
        ],
        "status": {"confirmed": True, "block_height": 100},
    }


def test_direct_client_ignores_proxy_environment() -> None:
    """Explicit direct clients must not inherit process proxy variables."""
    with patch("jmcore.mempool_api.httpx.AsyncClient") as client_cls:
        MempoolAPI("http://127.0.0.1:8999", trust_env=False)

    assert client_cls.call_args.kwargs["trust_env"] is False
    assert "transport" not in client_cls.call_args.kwargs


def test_tor_client_uses_socks_transport_and_ignores_proxy_environment() -> None:
    """SOCKS mode keeps remote DNS and has an explicit transport."""
    transport = MagicMock()
    with (
        patch("jmcore.mempool_api.httpx.AsyncClient") as client_cls,
        patch("httpx_socks.AsyncProxyTransport.from_url", return_value=transport) as from_url,
    ):
        MempoolAPI(
            "https://mempool.example/api",
            socks_proxy="socks5h://127.0.0.1:9050",
            trust_env=False,
        )

    from_url.assert_called_once_with("socks5://127.0.0.1:9050", rdns=True)
    assert client_cls.call_args.kwargs["transport"] is transport
    assert client_cls.call_args.kwargs["trust_env"] is False


def test_tor_transport_setup_fails_closed() -> None:
    """A requested Tor route must never silently construct a direct client."""
    with (
        patch("jmcore.mempool_api.httpx.AsyncClient") as client_cls,
        patch.dict(sys.modules, {"httpx_socks": None}),
        pytest.raises(MempoolAPIError, match="httpx-socks"),
    ):
        MempoolAPI("https://mempool.example/api", socks_proxy="socks5h://127.0.0.1:9050")

    client_cls.assert_not_called()


def test_tor_transport_construction_failure_prevents_direct_client() -> None:
    """Transport factory errors fail before an HTTP client can issue requests."""
    with (
        patch("jmcore.mempool_api.httpx.AsyncClient") as client_cls,
        patch(
            "httpx_socks.AsyncProxyTransport.from_url",
            side_effect=RuntimeError("proxy unavailable"),
        ),
        pytest.raises(MempoolAPIError, match="Tor transport"),
    ):
        MempoolAPI("https://mempool.example/api", socks_proxy="socks5h://127.0.0.1:9050")

    client_cls.assert_not_called()


@pytest.mark.asyncio
async def test_get_outspend_parses_spent_state() -> None:
    api = MempoolAPI("https://mempool.example/api", trust_env=False)
    outspends = [{"spent": False}, {"spent": False}, {"spent": False}, {"spent": True}]
    with patch.object(api, "_get_list", new=AsyncMock(return_value=outspends)) as get_list:
        outspend = await api.get_outspend("ab" * 32, 3)
    await api.close()

    assert outspend.spent is True
    get_list.assert_awaited_once_with(f"tx/{'ab' * 32}/outspends")


@pytest.mark.asyncio
async def test_get_outspend_rejects_missing_output() -> None:
    api = MempoolAPI("https://mempool.example/api", trust_env=False)
    with (
        patch.object(api, "_get_list", new=AsyncMock(return_value=[{"spent": False}])),
        pytest.raises(MempoolAPIError, match="Output index 3"),
    ):
        await api.get_outspend("ab" * 32, 3)
    await api.close()


@pytest.mark.asyncio
async def test_direct_client_reaches_loopback_without_inherited_proxy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Direct mode reaches a local mempool-compatible endpoint without a proxy."""

    received_requests: list[bytes] = []

    async def handle_request(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received_requests.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\nConnection: close\r\n\r\n123")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle_request, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("ALL_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")

    try:
        async with MempoolAPI(f"http://127.0.0.1:{port}", trust_env=False) as api:
            assert await api.test_connection() is True
    finally:
        server.close()
        await server.wait_closed()

    assert received_requests


@pytest.mark.asyncio
async def test_requests_ask_for_identity_encoding_and_use_expected_url() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text="840000")

    async with mock_api(handler) as api:
        assert await api.get_block_height() == 840000

    assert str(seen[0].url) == f"{BASE_URL}/blocks/tip/height"
    assert seen[0].headers["accept-encoding"] == "identity"


@pytest.mark.asyncio
async def test_routing_of_each_endpoint() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/outspends"):
            return httpx.Response(200, json=[{"spent": False}, {"spent": True}])
        if "/block-height/" in request.url.path:
            return httpx.Response(200, text="00" * 32)
        return httpx.Response(200, json=tx_json())

    async with mock_api(handler) as api:
        assert (await api.get_transaction(TXID)).txid == TXID
        assert (await api.get_outspend(TXID, 1)).spent is True
        assert await api.get_block_hash(5) == "00" * 32

    assert paths == [
        f"/api/tx/{TXID}",
        f"/api/tx/{TXID}/outspends",
        "/api/block-height/5",
    ]


@pytest.mark.asyncio
async def test_large_valid_transaction_is_accepted() -> None:
    body = json.dumps(tx_json(vin_count=40_000)).encode()
    assert 1024 * 1024 < len(body) < MAX_JSON_RESPONSE_BYTES

    async with mock_api(lambda request: httpx.Response(200, content=body)) as api:
        tx = await api.get_transaction(TXID)

    assert len(tx.vin) == 40_000


@pytest.mark.asyncio
async def test_large_outspends_response_is_accepted() -> None:
    outspends = [{"spent": i == 29_999} for i in range(30_000)]

    async with mock_api(lambda request: httpx.Response(200, json=outspends)) as api:
        assert (await api.get_outspend(TXID, 29_999)).spent is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_redirects_are_refused_and_not_followed(status: int) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(status, headers={"Location": "http://127.0.0.1:1/evil"})

    async with mock_api(handler) as api:
        with pytest.raises(MempoolAPIError, match="redirect"):
            await api.get_transaction(TXID)
        assert await api.test_connection() is False

    assert all(url.startswith(BASE_URL) for url in seen)


def test_client_does_not_follow_redirects() -> None:
    with patch("jmcore.mempool_api.httpx.AsyncClient") as client_cls:
        MempoolAPI(BASE_URL, trust_env=False)

    assert client_cls.call_args.kwargs["follow_redirects"] is False


@pytest.mark.asyncio
async def test_http_error_status_maps_to_mempool_error() -> None:
    async with mock_api(lambda request: httpx.Response(404, text="not found")) as api:
        with pytest.raises(MempoolAPIError, match="API request failed"):
            await api.get_block_hash(1)
        assert await api.get_utxo_confirmations(TXID, 0) is None


@pytest.mark.asyncio
async def test_transport_error_maps_to_mempool_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async with mock_api(handler) as api:
        with pytest.raises(MempoolAPIError, match="API request failed"):
            await api.get_block_height()
        assert await api.test_connection() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["gzip", "br", "deflate", "zstd", "identity, gzip"])
async def test_compressed_responses_are_rejected_before_decoding(encoding: str) -> None:
    async def body() -> AsyncIterator[bytes]:
        yield b"not really compressed"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Encoding": encoding}, content=body())

    async with mock_api(handler) as api:
        with pytest.raises(MempoolAPIError, match="content encoding"):
            await api.get_block_height()


@pytest.mark.asyncio
async def test_declared_oversize_text_is_rejected_without_reading_body() -> None:
    consumed = False

    async def body() -> AsyncIterator[bytes]:
        nonlocal consumed
        consumed = True
        yield b"1"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Length": str(10 * 1024 * 1024)}, content=body()
        )

    async with mock_api(handler) as api:
        with pytest.raises(MempoolAPIError, match="too large"):
            await api.get_block_height()

    assert consumed is False


@pytest.mark.asyncio
async def test_text_endpoints_use_small_limit_while_json_allows_more() -> None:
    big = b"1" * (128 * 1024)
    async with mock_api(lambda request: httpx.Response(200, content=big)) as api:
        with pytest.raises(MempoolAPIError, match="too large"):
            await api.get_block_hash(1)
        assert await api.test_connection() is False


@pytest.mark.asyncio
async def test_declared_oversize_json_is_rejected() -> None:
    headers = {"Content-Length": str(MAX_JSON_RESPONSE_BYTES + 1)}
    async with mock_api(lambda request: httpx.Response(200, headers=headers, content=b"{}")) as api:
        with pytest.raises(MempoolAPIError, match="too large"):
            await api.get_transaction(TXID)


@pytest.mark.asyncio
async def test_actual_streamed_bytes_are_bounded_without_content_length() -> None:
    sent = 0

    async def body() -> AsyncIterator[bytes]:
        nonlocal sent
        for _ in range(1000):
            sent += 1
            yield b"1" * 1024

    async with mock_api(lambda request: httpx.Response(200, content=body())) as api:
        with pytest.raises(MempoolAPIError, match="exceeded"):
            await api.get_block_height()

    assert sent < 1000


@pytest.mark.asyncio
async def test_understated_content_length_cannot_bypass_streamed_limit() -> None:
    async def body() -> AsyncIterator[bytes]:
        yield b"1" * (70 * 1024)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Length": "3"}, content=body())

    async with mock_api(handler) as api:
        with pytest.raises(MempoolAPIError):
            await api.get_block_height()


@pytest.mark.asyncio
async def test_invalid_content_length_is_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"Content-Length": "abc"}, content=b"1")

    async with mock_api(handler) as api:
        with pytest.raises(MempoolAPIError):
            await api.get_block_height()


@pytest.mark.asyncio
async def test_slow_response_headers_hit_total_deadline() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, text="1")

    async with mock_api(handler, timeout=0.05) as api:
        with pytest.raises(MempoolAPIError, match="timed out"):
            await api.get_block_height()
        assert await api.test_connection() is False


@pytest.mark.asyncio
async def test_slow_drip_body_hits_total_deadline() -> None:
    async def body() -> AsyncIterator[bytes]:
        for _ in range(100):
            await asyncio.sleep(0.02)
            yield b"1"

    async with mock_api(lambda request: httpx.Response(200, content=body()), timeout=0.1) as api:
        with pytest.raises(MempoolAPIError, match="timed out"):
            await api.get_block_height()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("text", "call"),
    [
        ("not json", "get_transaction"),
        ("[1]", "get_transaction"),
    ],
)
async def test_invalid_json_shapes_map_to_mempool_error(text: str, call: str) -> None:
    async with mock_api(lambda request: httpx.Response(200, text=text)) as api:
        with pytest.raises(MempoolAPIError):
            await getattr(api, call)(TXID)


@pytest.mark.asyncio
async def test_invalid_block_height_text_maps_to_mempool_error() -> None:
    async with mock_api(lambda request: httpx.Response(200, text="<html>")) as api:
        with pytest.raises(MempoolAPIError, match="block height"):
            await api.get_block_height()
        assert await api.test_connection() is False


@pytest.mark.asyncio
async def test_unconfigured_url_keeps_probe_false() -> None:
    api = MempoolAPI("", trust_env=False)
    assert await api.test_connection() is False
    with pytest.raises(MempoolAPIError, match="not configured"):
        await api.get_block_height()
    await api.close()
