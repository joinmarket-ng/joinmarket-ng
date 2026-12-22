"""Replies must belong to the current session, not merely be signed by the maker.

A message signature covers neither the recipient, the command, nor the request
being answered, so whoever relays messages can present any earlier line a maker
signed as its current reply.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from _taker_test_helpers import OneShotDirectory, make_directory_client
from jmcore.crypto import NickIdentity, compute_pubkey_binding
from jmcore.encryption import CryptoSession
from jmcore.models import Offer, OfferType
from jmcore.network import ONION_HOSTID

from taker.coinjoin_session import CoinJoinSession
from taker.models import MakerSession
from taker.multi_directory import MultiDirectoryClient

COMMITMENT = "aa" * 32


class _Round:
    def __init__(self) -> None:
        self.client: MultiDirectoryClient = make_directory_client()
        self.maker = NickIdentity(5)
        self.maker_crypto = CryptoSession()
        self.session = CoinJoinSession()
        self.session.attach(SimpleNamespace(directory_client=self.client))  # type: ignore[arg-type]
        self.session.crypto_session = CryptoSession()
        offer = Offer(
            counterparty=self.maker.nick,
            oid=0,
            ordertype=OfferType.SW0_RELATIVE,
            minsize=100_000,
            maxsize=10_000_000,
            txfee=0,
            cjfee="0.001",
        )
        self.session.maker_sessions = {
            self.maker.nick: MakerSession(nick=self.maker.nick, offer=offer)
        }

        taker_key = self.session.crypto_session.get_pubkey_hex()
        self.request = {
            "oid": "0",
            "amount": "1000000",
            "taker_pubkey": taker_key,
            "commitment": f"P{COMMITMENT}",
        }
        self.session.maker_sessions[self.maker.nick].fill_request = " ".join(self.request.values())

    def pubkey_body(
        self, crypto: CryptoSession | None = None, taker_nick: str = "", **changes: str
    ) -> str:
        key = (crypto or self.maker_crypto).get_pubkey_hex()
        request = " ".join((self.request | changes).values())
        binding = compute_pubkey_binding(taker_nick or self.client.nick, request, key)
        return f"{key} features=neutrino_compat bind={binding}"

    def line(self, command: str, body: str) -> str:
        signed = self.maker.sign_message(body, ONION_HOSTID)
        return f"{self.maker.nick}!{self.client.nick}!{command} {signed}"

    def establish(self) -> None:
        taker_crypto = self.session.crypto_session
        assert taker_crypto is not None
        self.maker_crypto.setup_encryption(taker_crypto.get_pubkey_hex())
        taker_crypto.setup_encryption(self.maker_crypto.get_pubkey_hex())
        self.session.maker_sessions[self.maker.nick].crypto = taker_crypto

    async def wait(
        self,
        command: str,
        bodies: list[str],
        accept: Any,
        expected_counts: dict[str, int] | None = None,
    ) -> dict[str, dict[str, Any]]:
        lines = [self.line(command, body) for body in bodies]
        self.client.clients = {"dir1": OneShotDirectory(lines)}  # type: ignore[dict-item]
        return await self.client.wait_for_responses(
            [self.maker.nick], f"!{command}", 0.3, expected_counts, accept_response=accept
        )


def _first_field(responses: dict[str, dict[str, Any]], nick: str) -> str:
    return str(responses[nick]["data"]).split(" ")[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"taker_nick": "J5anotherTakerOO"},
        {"taker_pubkey": "bb" * 32},
        {"commitment": "P" + "cc" * 32},
        {"oid": "1"},
        {"amount": "2000000"},
    ],
)
async def test_reply_to_another_request_does_not_displace_the_current_one(
    changes: dict[str, str],
) -> None:
    r = _Round()
    replayed = r.pubkey_body(CryptoSession(), **changes)

    responses = await r.wait("pubkey", [replayed, r.pubkey_body()], r.session.accepts_pubkey)

    assert _first_field(responses, r.maker.nick) == r.maker_crypto.get_pubkey_hex()


@pytest.mark.asyncio
async def test_other_signed_message_does_not_displace_the_reply() -> None:
    r = _Round()
    bodies = ["0 100000 10000000 0 0.001", "encrypted-blob", r.pubkey_body()]

    responses = await r.wait("pubkey", bodies, r.session.accepts_pubkey)

    assert _first_field(responses, r.maker.nick) == r.maker_crypto.get_pubkey_hex()


@pytest.mark.asyncio
async def test_only_stale_replies_leave_the_maker_silent() -> None:
    r = _Round()
    replayed = r.pubkey_body(CryptoSession(), commitment="P" + "cc" * 32)
    assert await r.wait("pubkey", [replayed], r.session.accepts_pubkey) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("extension", ["", " features=neutrino_compat"])
async def test_makers_without_the_binding_are_still_accepted(extension: str) -> None:
    r = _Round()
    key = r.maker_crypto.get_pubkey_hex()

    responses = await r.wait("pubkey", [f"{key}{extension}"], r.session.accepts_pubkey)

    assert _first_field(responses, r.maker.nick) == key


def test_binding_covers_the_key_and_must_be_unique() -> None:
    r = _Round()
    body = r.pubkey_body()
    other_key = CryptoSession().get_pubkey_hex()

    assert r.session.accepts_pubkey(r.maker.nick, body)
    assert not r.session.accepts_pubkey(r.maker.nick, other_key + body[64:])
    assert not r.session.accepts_pubkey(r.maker.nick, f"{body} bind={'00' * 32}")
    assert not r.session.accepts_pubkey(r.maker.nick, f"{r.maker_crypto.get_pubkey_hex()} bind=")


def test_binding_vector() -> None:
    request = f"3 1000000 {'ab' * 32} P{'cd' * 32}"
    assert compute_pubkey_binding("J5takerOOOOOOOOO", request, "ef" * 32) == (
        "ee4af61a83f7b351493f87d887ffc9682f074434017d84484c29726d39befe4d"
    )


@pytest.mark.asyncio
async def test_sending_fill_records_the_request_to_answer() -> None:
    r = _Round()
    r.client.send_privmsg = AsyncMock(return_value="dir")  # type: ignore[method-assign]
    r.session.maker_sessions[r.maker.nick].comm_channel = "dir"
    old_reply = r.pubkey_body()

    await r.session.send_fill(r.maker.nick, " ".join((r.request | {"oid": "7"}).values()))

    assert r.session.accepts_pubkey(r.maker.nick, r.pubkey_body(oid="7"))
    assert not r.session.accepts_pubkey(r.maker.nick, old_reply)


@pytest.mark.asyncio
async def test_relabelled_message_does_not_displace_ioauth() -> None:
    r = _Round()
    r.establish()
    ioauth = r.maker_crypto.encrypt("txid:0 authpub cjaddr changeaddr btcsig")

    responses = await r.wait("ioauth", [r.pubkey_body(), ioauth], r.session.accepts_ioauth)

    assert _first_field(responses, r.maker.nick) == ioauth


@pytest.mark.asyncio
async def test_relabelled_messages_do_not_count_as_signatures() -> None:
    r = _Round()
    r.establish()
    ioauth = r.maker_crypto.encrypt("txid:0 authpub cjaddr changeaddr btcsig")
    signatures = [r.maker_crypto.encrypt(s) for s in ("c2lnMQ==", "c2lnMg==")]

    responses = await r.wait(
        "sig",
        [r.pubkey_body(), ioauth, *signatures],
        r.session.accepts_sig,
        {r.maker.nick: 2},
    )

    assert [data.split(" ")[0] for data in responses[r.maker.nick]["data"]] == signatures
