import base64
from typing import Any

import coincurve
import pytest
from Crypto.Hash import keccak

from decdn.capability import Capability, encode_capability, parse_capability
from decdn.errors import DecdnError
from tests.conftest import fixture_json

fixture = fixture_json("capability")
PREFIX = "dcap1:"
TOKEN: str = fixture["token"]
BODY = TOKEN[len(PREFIX) :]
# Vector 1 (v = 27) and vector 2 (v = 28): the shared terms with each vector's own values.
V1: dict[str, Any] = fixture
V2: dict[str, Any] = {**fixture, **fixture["v28"]}
VECTORS = [V1, V2]
# The order of secp256k1.
N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141
CAPABILITY_TYPE = b"Capability(address signer,uint256 spendingCap,bytes32 poolId,uint64 expiry)"


def _keccak(data: bytes) -> bytes:
    return keccak.new(digest_bits=256, data=data).digest()


def _word(n: int) -> bytes:
    return n.to_bytes(32, "big")


def _address(text: str) -> bytes:
    return bytes(12) + bytes.fromhex(text[2:])


def _domain_separator() -> bytes:
    domain = fixture["domain"]
    return _keccak(
        _keccak(b"EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)")
        + _keccak(domain["name"].encode())
        + _keccak(domain["version"].encode())
        + _word(int(domain["chainId"]))
        + _address(domain["verifyingContract"])
    )


def _struct_hash(vector: dict[str, Any]) -> bytes:
    return _keccak(
        _keccak(CAPABILITY_TYPE)
        + _address(vector["signer"])
        + _word(int(vector["spendingCap"]))
        + bytes.fromhex(vector["poolId"][2:])
        + _word(int(vector["expiry"]))
    )


def _digest(vector: dict[str, Any]) -> bytes:
    return _keccak(b"\x19\x01" + _domain_separator() + _struct_hash(vector))


def _owner_of(vector: dict[str, Any], signature: str) -> str:
    """The address `signature` recovers to over the vector's digest, `0x` + lowercase hex."""
    raw = bytes.fromhex(signature[2:])
    public = coincurve.PublicKey.from_signature_and_message(
        raw[:64] + bytes([raw[64] - 27]), _digest(vector), hasher=None
    )
    return f"0x{_keccak(public.format(compressed=False)[1:])[12:].hex()}"


def _encoded(vector: dict[str, Any], signature: Any) -> str:
    return encode_capability(
        vector["poolId"], vector["signer"], int(vector["spendingCap"]), int(vector["expiry"]), signature
    )


def _signature(vector: dict[str, Any]) -> bytes:
    return bytes.fromhex(vector["ownerSignature"][2:])


def _with_v(vector: dict[str, Any], v: int) -> bytes:
    return _signature(vector)[:64] + bytes([v])


def _high_s(vector: dict[str, Any], v: int) -> bytes:
    """The vector's signature with `s` replaced by `n − s` and `v` as given."""
    raw = _signature(vector)
    return raw[:32] + (N - int.from_bytes(raw[32:64], "big")).to_bytes(32, "big") + bytes([v])


def _decoded(token: str) -> bytearray:
    body = token[len(PREFIX) :]
    return bytearray(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))


def _token_of(raw: bytes) -> str:
    return PREFIX + base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _with_bytes(at: int, value: bytes) -> str:
    raw = _decoded(TOKEN)
    raw[at : at + len(value)] = value
    return _token_of(bytes(raw))


def _swap_one(old: str, new: str) -> str:
    at = BODY.index(old)
    return PREFIX + BODY[:at] + new + BODY[at + 1 :]


def _insert(text: str) -> str:
    return PREFIX + BODY[:89] + text + BODY[89:]


def _released() -> memoryview:
    view = memoryview(_signature(V1))
    view.release()
    return view


def _rejected(token: Any) -> DecdnError:
    with pytest.raises(DecdnError) as info:
        parse_capability(token)
    assert info.value.code == "BAD_CAPABILITY"
    return info.value


def test_the_typehash_and_domain_separator_match_the_vectors() -> None:
    assert f"0x{_keccak(CAPABILITY_TYPE).hex()}" == fixture["typehash"]
    assert f"0x{_domain_separator().hex()}" == fixture["domainSeparator"]


@pytest.mark.parametrize("vector", VECTORS, ids=["v27", "v28"])
def test_each_vector_signs_byte_for_byte(vector: dict[str, Any]) -> None:
    assert f"0x{_struct_hash(vector).hex()}" == vector["structHash"]
    assert f"0x{_digest(vector).hex()}" == vector["digest"]
    # libsecp256k1 signs with an RFC 6979 nonce, as cast and alloy do, so the signature is pinned.
    key = coincurve.PrivateKey(bytes.fromhex(fixture["privateKey"][2:]))
    raw = key.sign_recoverable(_digest(vector), hasher=None)
    assert f"0x{(raw[:64] + bytes([raw[64] + 27])).hex()}" == vector["ownerSignature"]


@pytest.mark.parametrize("vector", VECTORS, ids=["v27", "v28"])
def test_each_vector_encodes_to_its_token_and_decodes_back(vector: dict[str, Any]) -> None:
    assert _encoded(vector, _signature(vector)) == vector["token"]
    assert _encoded(vector, vector["ownerSignature"]) == vector["token"]
    cap = parse_capability(vector["token"])
    assert cap == Capability(
        pool_id=vector["poolId"],
        signer=vector["signer"],
        spending_cap=int(vector["spendingCap"]),
        expiry=int(vector["expiry"]),
        owner_signature=vector["ownerSignature"],
    )
    assert _owner_of(vector, cap.owner_signature) == fixture["owner"].lower()


def test_the_tokens_end_in_the_pinned_characters() -> None:
    assert len(BODY) == 178
    assert (TOKEN[-1], V2["token"][-1]) == ("w", "A")


def test_the_high_s_twin_is_vector_1_with_s_negated_and_v_flipped() -> None:
    low, high = _decoded(TOKEN), _decoded(fixture["highS"]["token"])
    assert high[:100] == low[:100]
    assert int.from_bytes(high[100:132], "big") == N - int.from_bytes(low[100:132], "big")
    assert (low[132], high[132]) == (27, 28)
    assert f"0x{bytes(high[68:]).hex()}" == fixture["highS"]["ownerSignature"]
    assert _high_s(V1, 28) == bytes(high[68:])


@pytest.mark.parametrize(
    ("vector", "signature"),
    [
        (V1, _with_v(V1, 0)),
        (V2, _with_v(V2, 1)),
        (V1, fixture["highS"]["ownerSignature"]),
        (V1, _high_s(V1, 1)),
        (V2, _high_s(V2, 27)),
        (V2, _high_s(V2, 0)),
        (V1, bytearray(_signature(V1))),
        (V1, memoryview(_signature(V1))),
    ],
    ids=[
        "v1-v0",
        "v2-v1",
        "v1-high-s-v28",
        "v1-high-s-v1",
        "v2-high-s-v27",
        "v2-high-s-v0",
        "bytearray",
        "memoryview",
    ],
)
def test_the_encoder_writes_the_canonical_token(vector: dict[str, Any], signature: Any) -> None:
    assert _encoded(vector, signature) == vector["token"]


def test_the_encoder_takes_hex_without_0x() -> None:
    token = encode_capability(
        V1["poolId"][2:].upper(),
        V1["signer"][2:],
        int(V1["spendingCap"]),
        int(V1["expiry"]),
        V1["ownerSignature"][2:],
    )
    assert token == TOKEN


def test_the_parser_takes_s_up_to_half_the_order() -> None:
    half = (N // 2).to_bytes(32, "big")
    assert int(parse_capability(_with_bytes(100, half)).owner_signature[66:130], 16) == N // 2
    assert "high s" in str(_rejected(_with_bytes(100, (N // 2 + 1).to_bytes(32, "big"))))


@pytest.mark.parametrize(
    ("token", "reason"),
    [
        # base64
        (TOKEN + "=", "outside base64url"),
        (TOKEN + "==", "outside base64url"),
        (_swap_one("_", "/"), "outside base64url"),
        (_swap_one("-", "+"), "outside base64url"),
        (_insert(" "), "outside base64url"),
        (_insert("\n"), "outside base64url"),
        (_insert("."), "outside base64url"),
        (TOKEN[:-1] + "x", "non-canonical base64url ending"),
        # length
        (PREFIX + BODY[:176], "132 bytes"),
        (PREFIX + BODY[:177], "non-canonical base64url ending"),
        (TOKEN + "A", "134 bytes"),
        (PREFIX, "0 bytes"),
        # prefix
        ("DCAP1:" + BODY, "prefix"),
        (" " + TOKEN, "prefix"),
        (BODY, "prefix"),
        # signature
        (_with_bytes(132, b"\x00"), "v = 0"),
        (_with_bytes(132, b"\x01"), "v = 1"),
        (_with_bytes(132, b"\x1d"), "v = 29"),
        (_with_bytes(132, b"\x25"), "v = 37"),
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
    assert reason in str(_rejected(token))


def test_rejects_a_trailing_newline() -> None:
    assert "outside base64url" in str(_rejected(TOKEN + "\n"))


def test_u64_max_round_trips() -> None:
    top = (1 << 64) - 1
    cap = parse_capability(encode_capability(V1["poolId"], V1["signer"], top, top, _signature(V1)))
    assert (cap.spending_cap, cap.expiry) == (top, top)


@pytest.mark.parametrize("token", [TOKEN.encode("ascii"), None, 5], ids=["bytes", "none", "int"])
def test_rejects_a_token_that_is_not_a_str(token: Any) -> None:
    assert "not a str" in str(_rejected(token))


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"pool_id": "0x11"}, "pool_id is not 32 bytes"),
        ({"pool_id": "0x" + "zz" * 32}, "pool_id is not 32 bytes"),
        ({"pool_id": None}, "pool_id is not a hex string"),
        ({"pool_id": b"\x11" * 32}, "pool_id is not a hex string"),
        ({"signer": "0x" + "a1" * 21}, "signer is not 20 bytes"),
        ({"signer": 123}, "signer is not a hex string"),
        ({"spending_cap": -1}, "spending_cap is outside the u64 range"),
        ({"spending_cap": 10**5000}, "spending_cap is outside the u64 range"),
        ({"expiry": 1 << 64}, "expiry is outside the u64 range"),
        ({"expiry": True}, "expiry is not a u64 (bool)"),
        ({"expiry": 1.0}, "expiry is not a u64 (float)"),
        ({"owner_signature": None}, "owner_signature is not bytes or hex"),
        ({"owner_signature": b"\x00" * 64}, "64 bytes, not 65"),
        ({"owner_signature": "0x1b"}, "owner_signature is not 65 bytes"),
        ({"owner_signature": _with_v(V1, 2)}, "v = 2"),
        ({"owner_signature": _with_v(V1, 37)}, "v = 37"),
        ({"owner_signature": bytes(64) + b"\x1b"}, "an s outside"),
        ({"owner_signature": bytes(32) + b"\xff" * 32 + b"\x1b"}, "an s outside"),
        ({"owner_signature": bytes(32) + N.to_bytes(32, "big") + b"\x1b"}, "an s outside"),
        ({"owner_signature": _released()}, "not readable bytes"),
    ],
)
def test_the_encoder_rejects_terms_outside_the_layout(change: dict[str, Any], reason: str) -> None:
    args: dict[str, Any] = {
        "pool_id": V1["poolId"],
        "signer": V1["signer"],
        "spending_cap": int(V1["spendingCap"]),
        "expiry": int(V1["expiry"]),
        "owner_signature": V1["ownerSignature"],
        **change,
    }
    with pytest.raises(DecdnError) as info:
        encode_capability(**args)
    assert info.value.code == "BAD_CAPABILITY"
    assert reason in str(info.value)
