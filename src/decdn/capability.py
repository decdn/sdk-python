"""`dcap1:` capability tokens: a pool owner's signed spending grant, in its fixed layout.

ADR 003 (https://github.com/decdn/decdn/blob/main/adr/003-payments.md) specifies the token.
It is the 6 ASCII bytes `dcap1:`, then exactly 178 base64url characters (RFC 4648 §5, no
padding) that decode to exactly 133 bytes:

    offset  len  field
         0   32  poolId       raw bytes32
        32   20  signer       raw address
        52    8  spendingCap  u64 big-endian, micro-USDC
        60    8  expiry       u64 big-endian, Unix seconds
        68   65  signature    r (32) ‖ s (32) ‖ v (1)

The signature is the owner's EIP-712 signature over
`Capability(address signer,uint256 spendingCap,bytes32 poolId,uint64 expiry)` under the
domain `{name: "PaymentPool", version: "1", chainId, verifyingContract: PaymentPool}`.

`parse_capability` is strict, so a grant has exactly one token: it takes no padding,
whitespace or other character, no non-zero trailing bits, no other length, a `v` of 27 or
28 only and a low `s` only, and it trims nothing.
`encode_capability` is lenient: it accepts `v` as 0, 1, 27 or 28 and either `s`, and writes
the one token the parser accepts.
"""

from dataclasses import dataclass

from decdn._hex import from_hex, to_hex
from decdn.errors import DecdnError

_PREFIX = "dcap1:"
_B64URL = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
_TOKEN_BYTES = 133
_U64_MAX = (1 << 64) - 1
# The order of secp256k1.
_N = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141


@dataclass(frozen=True)
class Capability:
    """A pool owner's spending grant to a delegate signer."""

    pool_id: str
    """The on-chain pool, `0x` + 64 hex."""
    signer: str
    """The delegate voucher-signing address, `0x` + 40 hex."""
    spending_cap: int
    """Cumulative spend ceiling in micro-USDC."""
    expiry: int
    """Unix-seconds expiry."""
    owner_signature: str
    """The owner's EIP-712 signature, `0x` + 130 hex: `r‖s‖v` with a low `s` and `v` 27 or 28."""


def _bad(message: str) -> DecdnError:
    return DecdnError("BAD_CAPABILITY", message)


def _from_base64url(body: str) -> bytes:
    out = bytearray()
    buffer = 0
    bits = 0
    for c in body:
        v = _B64URL.find(c)
        if v < 0:
            raise _bad("capability token body has a character outside base64url")
        buffer = ((buffer << 6) | v) & 0xFFFF
        bits += 6
        if bits >= 8:
            bits -= 8
            out.append((buffer >> bits) & 0xFF)
    if len(body) % 4 == 1 or (buffer & ((1 << bits) - 1)) != 0:
        raise _bad("capability token body has a non-canonical base64url ending")
    return bytes(out)


def _to_base64url(data: bytes) -> str:
    out: list[str] = []
    for i in range(0, len(data), 3):
        chunk = data[i : i + 3]
        n = int.from_bytes(chunk + bytes(3 - len(chunk)), "big")
        out.extend(_B64URL[(n >> shift) & 0x3F] for shift in (18, 12, 6, 0)[: len(chunk) + 1])
    return "".join(out)


def parse_capability(token: str) -> Capability:
    """Decode a `dcap1:` token without checking its signature.

    Raises `BAD_CAPABILITY` for a token that is not a `str`, a wrong prefix, a body that is not
    canonical base64url, a body that is not 133 bytes, a `v` other than 27 or 28, or a high `s`.
    """
    if not isinstance(token, str):
        raise _bad("capability token is not a str")
    if not token.startswith(_PREFIX):
        raise _bad("not a dcap1 capability token (missing the `dcap1:` prefix)")
    data = _from_base64url(token[len(_PREFIX) :])
    if len(data) != _TOKEN_BYTES:
        raise _bad(f"capability token payload is {len(data)} bytes, not {_TOKEN_BYTES}")
    v = data[132]
    if v not in (27, 28):
        raise _bad(f"capability token signature has v = {v}, not 27 or 28")
    if int.from_bytes(data[100:132], "big") > _N // 2:
        raise _bad("capability token signature has a high s")
    return Capability(
        pool_id=f"0x{to_hex(data[0:32])}",
        signer=f"0x{to_hex(data[32:52])}",
        spending_cap=int.from_bytes(data[52:60], "big"),
        expiry=int.from_bytes(data[60:68], "big"),
        owner_signature=f"0x{to_hex(data[68:133])}",
    )


def _fixed(text: object, length: int, what: str) -> bytes:
    if not isinstance(text, str):
        raise _bad(f"{what} is not a hex string")
    data = from_hex(text.removeprefix("0x"))
    if data is None or len(data) != length:
        raise _bad(f"{what} is not {length} bytes of hex ({len(text)} characters)")
    return data


def _u64(value: int, what: str) -> bytes:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _bad(f"{what} is not a u64 ({type(value).__name__})")
    if not 0 <= value <= _U64_MAX:
        raise _bad(f"{what} is outside the u64 range")
    return value.to_bytes(8, "big")


_Signature = bytes | bytearray | memoryview | str


def _canonical(signature: _Signature) -> bytes:
    if isinstance(signature, (bytes, bytearray, memoryview)):
        try:
            raw = bytes(signature)
        except ValueError as e:
            raise _bad("owner_signature is not readable bytes") from e
    elif isinstance(signature, str):
        raw = _fixed(signature, 65, "owner_signature")
    else:
        raise _bad("owner_signature is not bytes or hex")
    if len(raw) != 65:
        raise _bad(f"owner_signature is {len(raw)} bytes, not 65")
    v = raw[64]
    if v not in (0, 1, 27, 28):
        raise _bad(f"owner_signature has v = {v}, not 0, 1, 27 or 28")
    parity = v % 27
    s = int.from_bytes(raw[32:64], "big")
    if not 0 < s < _N:
        raise _bad("owner_signature has an s outside 1..n-1")
    if s > _N // 2:
        s = _N - s
        parity ^= 1
    return raw[:32] + s.to_bytes(32, "big") + bytes([27 + parity])


def encode_capability(
    pool_id: str, signer: str, spending_cap: int, expiry: int, owner_signature: _Signature
) -> str:
    """Return the `dcap1:` token of a grant.

    `pool_id` (32 bytes) and `signer` (20 bytes) are hex, with or without `0x`.
    `owner_signature` is the owner's 65-byte `r‖s‖v` EIP-712 signature over the grant, as
    bytes (`bytes`, `bytearray` or `memoryview`) or hex. `v` may be 0, 1, 27 or 28; the token
    carries 27 or 28. A high `s` is written as `n − s` with `v` flipped. The signature is not
    checked against the terms. Raises `BAD_CAPABILITY` for a value of the wrong type, a value that
    does not fit the layout, a `v` other than 0, 1, 27 or 28, or an `s` outside 1..n−1.
    """
    data = (
        _fixed(pool_id, 32, "pool_id")
        + _fixed(signer, 20, "signer")
        + _u64(spending_cap, "spending_cap")
        + _u64(expiry, "expiry")
        + _canonical(owner_signature)
    )
    return _PREFIX + _to_base64url(data)
