"""
Mempool API client for Bitcoin blockchain queries.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
from loguru import logger
from pydantic import BaseModel

MAX_TEXT_RESPONSE_BYTES = 64 * 1024
MAX_JSON_RESPONSE_BYTES = 16 * 1024 * 1024


class AddressStats(BaseModel):
    funded_txo_count: int
    funded_txo_sum: int
    spent_txo_count: int
    spent_txo_sum: int
    tx_count: int


class AddressInfo(BaseModel):
    address: str
    chain_stats: AddressStats
    mempool_stats: AddressStats

    def total_received(self) -> int:
        return self.chain_stats.funded_txo_sum + self.mempool_stats.funded_txo_sum

    def total_sent(self) -> int:
        return self.chain_stats.spent_txo_sum + self.mempool_stats.spent_txo_sum

    def balance(self) -> int:
        return self.total_received() - self.total_sent()


class TxOut(BaseModel):
    scriptpubkey: str
    scriptpubkey_asm: str
    scriptpubkey_type: str
    scriptpubkey_address: str | None = None
    value: int


class TxStatus(BaseModel):
    confirmed: bool
    block_height: int | None = None
    block_hash: str | None = None
    block_time: int | None = None


class Transaction(BaseModel):
    txid: str
    version: int
    locktime: int
    size: int
    weight: int
    fee: int
    vin: list[dict[str, Any]]
    vout: list[TxOut]
    status: TxStatus


class Outspend(BaseModel):
    spent: bool


class MempoolAPIError(Exception):
    pass


class MempoolAPI:
    def __init__(
        self,
        base_url: str,
        timeout: float = 30.0,
        socks_proxy: str | None = None,
        trust_env: bool = True,
    ) -> None:
        self.base_url = base_url.rstrip("/") if base_url else ""
        self.timeout = timeout
        self.socks_proxy = socks_proxy
        self.trust_env = trust_env

        client_kwargs: dict[str, Any] = {"trust_env": trust_env}
        if socks_proxy:
            try:
                from httpx_socks import AsyncProxyTransport

                from jmcore.tor_isolation import normalize_proxy_url

                # python-socks does not support the socks5h:// scheme directly.
                # normalize_proxy_url converts socks5h:// -> socks5:// + rdns=True
                # so that .onion addresses are resolved by Tor.
                normalized = normalize_proxy_url(socks_proxy)

                transport = AsyncProxyTransport.from_url(normalized.url, rdns=normalized.rdns)
                client_kwargs["transport"] = transport
            except ImportError as e:
                raise MempoolAPIError(
                    "Tor-routed mempool access requires httpx-socks; install httpx-socks and retry"
                ) from e
            except Exception as e:
                raise MempoolAPIError("Failed to configure Tor transport for mempool access") from e

        self.client = httpx.AsyncClient(timeout=timeout, follow_redirects=False, **client_kwargs)

    async def __aenter__(self) -> MempoolAPI:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()

    async def close(self) -> None:
        await self.client.aclose()

    async def _fetch(self, endpoint: str, max_bytes: int) -> bytes:
        """GET one endpoint with bounded size and a total deadline.

        Redirects, compressed bodies, oversized declared or streamed bodies and
        slow responses are rejected. All failures surface as MempoolAPIError.
        """
        if not self.base_url:
            raise MempoolAPIError("Mempool API URL is not configured")

        url = f"{self.base_url}/{endpoint}"
        logger.debug(f"MempoolAPI request: GET {url}")
        transport = "Tor" if self.socks_proxy else "direct"
        logger.debug(f"MempoolAPI request transport configured: {transport}")
        try:
            async with asyncio.timeout(self.timeout):
                async with self.client.stream(
                    "GET", url, headers={"Accept-Encoding": "identity"}
                ) as response:
                    if response.is_redirect:
                        raise MempoolAPIError("API redirected the request; redirects are refused")
                    response.raise_for_status()
                    return await self._read_body(response, max_bytes)
        except TimeoutError as e:
            raise MempoolAPIError(f"API request timed out after {self.timeout}s") from e
        except (httpx.HTTPError, httpx.InvalidURL, OSError) as e:
            logger.error(f"MempoolAPI error: {e}")
            raise MempoolAPIError(f"API request failed: {e}") from e

    @staticmethod
    async def _read_body(response: httpx.Response, max_bytes: int) -> bytes:
        encoding = response.headers.get("content-encoding", "identity").strip().lower()
        if encoding not in ("", "identity"):
            raise MempoolAPIError(f"API response uses unsupported content encoding: {encoding}")

        declared = response.headers.get("content-length")
        if declared is not None:
            try:
                declared_size = int(declared)
            except ValueError as e:
                raise MempoolAPIError("API response has an invalid Content-Length") from e
            if declared_size < 0:
                raise MempoolAPIError("API response has an invalid Content-Length")
            if declared_size > max_bytes:
                raise MempoolAPIError(f"API response too large ({declared_size} > {max_bytes})")

        body = bytearray()
        async for chunk in response.aiter_raw():
            if len(body) + len(chunk) > max_bytes:
                raise MempoolAPIError(f"API response exceeded {max_bytes} bytes")
            body.extend(chunk)
        return bytes(body)

    async def _get_text(self, endpoint: str) -> str:
        body = await self._fetch(endpoint, MAX_TEXT_RESPONSE_BYTES)
        try:
            return body.decode("utf-8")
        except UnicodeDecodeError as e:
            raise MempoolAPIError(f"API returned invalid text for {endpoint}") from e

    async def _get_json(self, endpoint: str) -> Any:
        body = await self._fetch(endpoint, MAX_JSON_RESPONSE_BYTES)
        try:
            return json.loads(body)
        except (ValueError, RecursionError) as e:
            raise MempoolAPIError(f"API returned invalid JSON for {endpoint}") from e

    async def test_connection(self) -> bool:
        """Test if the API connection works by making a simple request."""
        if not self.base_url:
            logger.debug("Mempool API connection test skipped (no base_url configured)")
            return False

        try:
            # Test with a lightweight endpoint - get current block tip height
            logger.debug(f"Testing connection to: {self.base_url}/blocks/tip/height")
            height = await self.get_block_height()
            logger.info(f"Connection test successful - current block height: {height}")
            return True
        except Exception as e:
            logger.error(f"MempoolAPI connection test failed: {e}")
            return False

    async def _get(self, endpoint: str) -> dict[str, Any]:
        data = await self._get_json(endpoint)
        if not isinstance(data, dict):
            raise MempoolAPIError(f"API returned invalid object data for {endpoint}")
        return data

    async def _get_list(self, endpoint: str) -> list[dict[str, Any]]:
        data = await self._get_json(endpoint)
        if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
            raise MempoolAPIError(f"API returned invalid list data for {endpoint}")
        return data

    async def get_address_info(self, address: str) -> AddressInfo:
        data = await self._get(f"address/{address}")
        return AddressInfo(**data)

    async def get_transaction(self, txid: str) -> Transaction:
        data = await self._get(f"tx/{txid}")
        return Transaction(**data)

    async def get_outspend(self, txid: str, vout: int) -> Outspend:
        outspends = await self._get_list(f"tx/{txid}/outspends")
        if vout < 0 or vout >= len(outspends):
            raise MempoolAPIError(f"Output index {vout} is missing from outspend response")
        return Outspend(**outspends[vout])

    async def get_block_height(self) -> int:
        text = await self._get_text("blocks/tip/height")
        try:
            return int(text)
        except ValueError as e:
            raise MempoolAPIError("API returned an invalid block height") from e

    async def get_block_hash(self, height: int) -> str:
        return await self._get_text(f"block-height/{height}")

    async def get_utxo_confirmations(self, txid: str, vout: int) -> int | None:
        try:
            tx = await self.get_transaction(txid)
            if not tx.status.confirmed or tx.status.block_height is None:
                return None

            current_height = await self.get_block_height()
            confirmations = current_height - tx.status.block_height + 1
            return max(0, confirmations)
        except MempoolAPIError:
            return None

    async def get_utxo_value(self, txid: str, vout: int) -> int | None:
        try:
            tx = await self.get_transaction(txid)
            if vout >= len(tx.vout):
                return None
            return tx.vout[vout].value
        except MempoolAPIError:
            return None
