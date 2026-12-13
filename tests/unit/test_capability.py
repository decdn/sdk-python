import base64
from typing import Any

import pytest
from Crypto.Hash import keccak
from eth_account import Account
from eth_account.messages import SignableMessage, encode_typed_data

from decdn import encode_capability as exported_encoder
from decdn.capability import Capability, encode_capability, parse_capability
from decdn.errors import DecdnError
from tests.conftest import fixture_json

fixture = fixture_json("capability")
PREFIX = "dcap1:"
TOKEN: str = fixture["token"]
BODY = TOKEN[len(PREFIX) :]
# Vector 1 (v = 27) and vector 2 (v = 28): the shared terms with each vector's own values.
VECTORS: list[dict[str, Any]] = [fixture, {**fixture, **fixture["v28"]}]


def _keccak(data: bytes) -> bytes:
    return keccak.new(digest_bits=256, data=data).digest()


def typed_data(vector: dict[str, Any]) -> SignableMessage:
    domain = fixture["domain"]
    return encode_typed_data(
        full_message={
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                "Capability": [
                    {"name": "signer", "type": "address"},
                    {"name": "spendingCap", "type": "uint256"},
                    {"name": "poolId", "type": "bytes32"},
                    {"name": "expiry", "type": "uint64"},
                ],
            },
            "primaryType": "Capability",
            "domain": {**domain, "chainId": int(domain["chainId"])},
            "message": {
                "signer": vector["signer"],
                "spendingCap": int(vector["spendingCap"]),
                "poolId": bytes.fromhex(vector["poolId"][2:]),
                "expiry": int(vector["expiry"]),
            },
        }
    )


def encoded(vector: dict[str, Any], signature: bytes | str) -> str:
    return encode_capability(
        vector["poolId"], vector["signer"], int(vector["spendingCap"]), int(vector["expiry"]), signature
    )


def with_v(signature: str, v: int) -> bytes:
    return bytes.fromhex(signature[2:])[:64] + bytes([v])


def bad(token: str) -> DecdnError:
    with pytest.raises(DecdnError) as info:
        parse_capability(token)
    assert info.value.code == "BAD_CAPABILITY"
    return info.value


def test_the_typehash_and_domain_separator_match_the_vectors() -> None:
    capability_type = b"Capability(address signer,uint256 spendingCap,bytes32 poolId,uint64 expiry)"
    assert f"0x{_keccak(capability_type).hex()}" == fixture["typehash"]
    assert f"0x{typed_data(fixture).header.hex()}" == fixture["domainSeparator"]


@pytest.mark.parametrize("vector", VECTORS, ids=["v27", "v28"])
def test_eth_account_signs_each_vector_byte_for_byte(vector: dict[str, Any]) -> None:
    message = typed_data(vector)
    assert f"0x{message.body.hex()}" == vector["structHash"]
    signed = Account.sign_message(message, fixture["privateKey"])
    assert f"0x{bytes(signed.message_hash).hex()}" == vector["digest"]
    assert f"0x{bytes(signed.signature).hex()}" == vector["ownerSignature"]


@pytest.mark.parametrize("vector", VECTORS, ids=["v27", "v28"])
def test_each_vector_encodes_to_its_token_and_decodes_back(vector: dict[str, Any]) -> None:
    signature = bytes.fromhex(vector["ownerSignature"][2:])
    assert encoded(vector, signature) == vector["token"]
    assert encoded(vector, vector["ownerSignature"]) == vector["token"]
    assert exported_encoder is encode_capability
    cap = parse_capability(vector["token"])
    assert cap == Capability(
        pool_id=vector["poolId"],
        signer=vector["signer"],
        spending_cap=int(vector["spendingCap"]),
        expiry=int(vector["expiry"]),
        owner_signature=vector["ownerSignature"],
    )
    owner = Account.recover_message(typed_data(vector), signature=bytes.fromhex(cap.owner_signature[2:]))
    assert owner == fixture["owner"]


def test_the_tokens_end_in_the_pinned_characters() -> None:
    assert len(BODY) == 178
    assert (TOKEN[-1], fixture["v28"]["token"][-1]) == ("w", "A")


@pytest.mark.parametrize(
    ("vector", "signature"),
    [
        (fixture, with_v(fixture["ownerSignature"], 0)),
        (VECTORS[1], with_v(fixture["v28"]["ownerSignature"], 1)),
        (fixture, fixture["highS"]["ownerSignature"]),
        (fixture, bytes.fromhex(fixture["highS"]["ownerSignature"][2:])),
    ],
    ids=["v0", "v1", "high-s", "high-s-bytes"],
)
def test_the_encoder_writes_the_canonical_token(vector: dict[str, Any], signature: bytes | str) -> None:
    assert encoded(vector, signature) == vector["token"]


def _decoded(token: str) -> bytearray:
    body = token[len(PREFIX) :]
    return bytearray(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


def test_the_high_s_twin_is_vector_1_with_s_negated_and_v_flipped() -> None:
    n = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
    low, high = _decoded(TOKEN), _decoded(fixture["highS"]["token"])
    assert high[:100] == low[:100]
    assert int.from_bytes(high[100:132], "big") == n - int.from_bytes(low[100:132], "big")
    assert (low[132], high[132]) == (27, 28)
    assert f"0x{bytes(high[68:]).hex()}" == fixture["highS"]["ownerSignature"]


def _with_byte(index: int, value: int) -> str:
    raw = _decoded(TOKEN)
    raw[index] = value
    return PREFIX + base64.urlsafe_b64encode(bytes(raw)).rstrip(b"=").decode("ascii")


def _swap_one(old: str, new: str) -> str:
    at = BODY.index(old)
    return PREFIX + BODY[:at] + new + BODY[at + 1 :]


def _insert(text: str) -> str:
    return PREFIX + BODY[:89] + text + BODY[89:]


@pytest.mark.parametrize(
    ("token", "reason"),
    [
        # base64
        (TOKEN + "=", "base64url"),
        (TOKEN + "==", "base64url"),
        (_swap_one("_", "/"), "base64url"),
        (_swap_one("-", "+"), "base64url"),
        (_insert(" "), "base64url"),
        (_insert("\n"), "base64url"),
        (_insert("."), "base64url"),
        (TOKEN[:-1] + "x", "base64url"),
        # length
        (PREFIX + BODY[:176], "132 bytes"),
        (PREFIX + BODY[:177], "base64url"),
        (TOKEN + "A", "134 bytes"),
        (PREFIX, "0 bytes"),
        # prefix
        ("DCAP1:" + BODY, "prefix"),
        (" " + TOKEN, "prefix"),
        (BODY, "prefix"),
        # signature
        (_with_byte(132, 0), "v = 0"),
        (_with_byte(132, 1), "v = 1"),
        (_with_byte(132, 29), "v = 29"),
        (_with_byte(132, 37), "v = 37"),
        (fixture["highS"]["token"], "high s"),
    ],
    ids=[
        "pad-1",
        "pad-2",
        "slash",
        "plus",
        "space",
        "newline",
        "dot",
        "trailing-bits",
        "176-chars",
        "177-chars",
        "179-chars",
        "empty-body",
        "uppercase-prefix",
        "leading-space",
        "no-prefix",
        "v0",
        "v1",
        "v29",
        "v37",
        "high-s-twin",
    ],
)
def test_rejects(token: str, reason: str) -> None:
    assert reason in str(bad(token))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"pool_id": "0x11"}, "pool_id is not 32 bytes"),
        ({"pool_id": "0x" + "zz" * 32}, "pool_id is not 32 bytes"),
        ({"signer": "0x" + "a1" * 21}, "signer is not 20 bytes"),
        ({"spending_cap": -1}, "spending_cap is not a u64"),
        ({"expiry": 1 << 64}, "expiry is not a u64"),
        ({"expiry": True}, "expiry is not a u64"),
        ({"owner_signature": b"\x00" * 64}, "64 bytes, not 65"),
        ({"owner_signature": "0x1b"}, "owner_signature is not 65 bytes"),
        ({"owner_signature": with_v(fixture["ownerSignature"], 2)}, "v = 2"),
        ({"owner_signature": with_v(fixture["ownerSignature"], 37)}, "v = 37"),
        ({"owner_signature": bytes(64) + b"\x1b"}, "an s outside"),
        ({"owner_signature": bytes(32) + b"\xff" * 32 + b"\x1b"}, "an s outside"),
    ],
)
def test_the_encoder_rejects_terms_outside_the_layout(change: dict[str, Any], reason: str) -> None:
    args: dict[str, Any] = {
        "pool_id": fixture["poolId"],
        "signer": fixture["signer"],
        "spending_cap": int(fixture["spendingCap"]),
        "expiry": int(fixture["expiry"]),
        "owner_signature": fixture["ownerSignature"],
        **change,
    }
    with pytest.raises(DecdnError) as info:
        encode_capability(**args)
    assert info.value.code == "BAD_CAPABILITY"
    assert reason in str(info.value)
