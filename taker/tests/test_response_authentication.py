"""Authentication of relayed maker responses in wait_for_responses.

A malicious peer must not be able to have its response attributed to another
maker by embedding that maker's nick in its payload, nor to impersonate a maker
without its signing key.
"""

from __future__ import annotations

import asyncio
import json

import pytest
from _taker_test_helpers import (
    OneShotDirectory,
    make_directory_client,
    register_direct_peer,
)
from jmcore.crypto import NickIdentity
from jmcore.network import ONION_HOSTID
from jmcore.protocol import MessageType


def signed_line(identity: NickIdentity, recipient: str, command: str, data: str) -> str:
    """Build a directory-relayed, signed JM privmsg line."""
    return f"{identity.nick}!{recipient}!{command} {identity.sign_message(data, ONION_HOSTID)}"


async def run(client, expected_nicks, command, lines, counts=None):
    # A directory relays lines from any nick; attribution must rest on signatures.
    client.clients = {"dir1": OneShotDirectory(lines)}
    return await client.wait_for_responses(
        expected_nicks=expected_nicks,
        expected_command=command,
        timeout=1.0,
        expected_counts=counts,
    )


@pytest.mark.asyncio
async def test_legit_signed_response_accepted():
    client = make_directory_client()
    maker = NickIdentity(5)
    line = signed_line(maker, client.nick_identity.nick, "pubkey", "MAKER_NACL features=ping")
    responses = await run(client, [maker.nick], "!pubkey", [line])
    assert maker.nick in responses
    assert responses[maker.nick]["data"].split()[0] == "MAKER_NACL"


@pytest.mark.asyncio
async def test_embedded_victim_nick_not_attributed_to_victim():
    client = make_directory_client()
    victim = NickIdentity(5)
    attacker = NickIdentity(5)
    # Attacker sends its own validly-signed !pubkey but embeds the victim nick.
    data = f"ATTACKER_NACL {victim.nick}"
    line = signed_line(attacker, client.nick_identity.nick, "pubkey", data)
    responses = await run(client, [victim.nick, attacker.nick], "!pubkey", [line])
    assert responses[attacker.nick]["data"].split()[0] == "ATTACKER_NACL"
    # The honest maker's session must remain unset, never keyed to the attacker.
    assert victim.nick not in responses


@pytest.mark.asyncio
async def test_forged_from_nick_rejected():
    client = make_directory_client()
    victim = NickIdentity(5)
    attacker = NickIdentity(5)
    # Attacker claims the victim's nick in the envelope but signs with its own key.
    signed = attacker.sign_message("ATTACKER_NACL", ONION_HOSTID)
    line = f"{victim.nick}!{client.nick_identity.nick}!pubkey {signed}"
    responses = await run(client, [victim.nick], "!pubkey", [line])
    assert victim.nick not in responses


@pytest.mark.asyncio
async def test_spoofed_error_does_not_abort_victim():
    client = make_directory_client()
    victim = NickIdentity(5)
    attacker = NickIdentity(5)
    # Valid message from attacker whose payload contains "!error" and victim nick.
    data = f"x !error blacklist {victim.nick}"
    line = signed_line(attacker, client.nick_identity.nick, "pubkey", data)
    responses = await run(client, [victim.nick, attacker.nick], "!pubkey", [line])
    assert not responses.get(victim.nick, {}).get("error")
    assert victim.nick not in responses


@pytest.mark.asyncio
async def test_tampered_payload_dropped():
    client = make_directory_client()
    maker = NickIdentity(5)
    signed = maker.sign_message("MAKER_NACL", ONION_HOSTID)
    tampered = "pubkey TAMPERED " + signed.split(" ", 1)[1]
    line = f"{maker.nick}!{client.nick_identity.nick}!{tampered}"
    responses = await run(client, [maker.nick], "!pubkey", [line])
    assert maker.nick not in responses


@pytest.mark.asyncio
async def test_public_message_from_expected_maker_ignored():
    client = make_directory_client()
    maker = NickIdentity(5)
    line = f"{maker.nick}!PUBLIC!sw0reloffer 0 100000 1000000 0 0.001"
    register_direct_peer(client, maker.nick)
    await client._on_peer_message(
        maker.nick,
        json.dumps({"type": MessageType.PUBMSG.value, "line": line, "source": "dir1"}).encode(),
    )
    client.clients = {}

    responses = await client.wait_for_responses(
        expected_nicks=[maker.nick], expected_command="!pubkey", timeout=0.01
    )

    assert maker.nick not in responses


@pytest.mark.asyncio
async def test_response_addressed_to_another_taker_ignored():
    client = make_directory_client()
    maker = NickIdentity(5)
    other_taker = NickIdentity(5)
    line = signed_line(maker, other_taker.nick, "pubkey", "MAKER_NACL")

    responses = await run(client, [maker.nick], "!pubkey", [line])

    assert maker.nick not in responses


@pytest.mark.asyncio
async def test_genuine_error_from_maker_recorded():
    client = make_directory_client()
    maker = NickIdentity(5)
    line = signed_line(maker, client.nick_identity.nick, "error", "commitment-blacklisted")
    responses = await run(client, [maker.nick], "!pubkey", [line])
    assert responses[maker.nick]["error"] is True
    assert "commitment-blacklisted" in responses[maker.nick]["data"]


@pytest.mark.asyncio
async def test_signature_then_error_keeps_signature_response():
    client = make_directory_client()
    maker = NickIdentity(5)
    sig = signed_line(maker, client.nick_identity.nick, "sig", "invalid-signature")
    error = signed_line(maker, client.nick_identity.nick, "error", "declined")

    responses = await run(client, [maker.nick], "!sig", [sig, error], {maker.nick: 2})

    assert responses[maker.nick] == {"data": [sig.split("!sig ", 1)[1]]}


@pytest.mark.asyncio
async def test_error_then_signature_keeps_signature():
    client = make_directory_client()
    maker = NickIdentity(5)
    error = signed_line(maker, client.nick_identity.nick, "error", "declined")
    sig = signed_line(maker, client.nick_identity.nick, "sig", "late-signature")

    responses = await run(client, [maker.nick], "!sig", [error, sig], {maker.nick: 2})

    assert responses[maker.nick] == {"data": [sig.split("!sig ", 1)[1]]}


@pytest.mark.asyncio
async def test_signature_error_waits_for_deadline():
    client = make_directory_client()
    maker = NickIdentity(5)
    error = signed_line(maker, client.nick_identity.nick, "error", "x")

    client.clients = {"dir1": OneShotDirectory([error])}
    started = asyncio.get_running_loop().time()
    responses = await client.wait_for_responses(
        [maker.nick], "!sig", timeout=0.1, expected_counts={maker.nick: 100}
    )
    assert asyncio.get_running_loop().time() - started >= 0.09
    assert responses[maker.nick]["error"] is True


@pytest.mark.asyncio
async def test_expected_response_supersedes_provisional_error():
    client = make_directory_client()
    maker = NickIdentity(5)
    error = signed_line(maker, client.nick, "error", "declined")
    reply = signed_line(maker, client.nick, "pubkey", "MAKER_NACL features=ping")
    responses = await run(client, [maker.nick], "!pubkey", [error, reply])
    assert responses[maker.nick]["data"] == reply.split("!pubkey ", 1)[1]
