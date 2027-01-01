"""The loopback gateway's API
(https://github.com/decdn/decdn/blob/main/crates/cli/src/commands/gateway.rs):

`GET /_delegate` returns the gateway's pending delegate key, `PUT /_capability` registers a `dcap1:`
capability issued to a key the gateway holds, with the signed terms it pays under,
`GET /_capability` lists the registered ones in registration order. Keys and
capabilities live in the gateway's memory: a restart drops every one.
"""

import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, NotRequired, TypedDict

from decdn._http import bool_field, read_json, text_field, u64_field
from decdn.errors import DecdnError

if TYPE_CHECKING:
    from decdn.client import AsyncClient, Client


class CapabilityTerms(TypedDict):
    """The signed terms of a capability: the requests it pays for.

    `decdn pool assign` prints them as the `terms` of the body `PUT /_capability` takes
    (https://github.com/decdn/decdn/blob/main/adr/appendix-gateway.md#capabilities). The SDK sends
    them as given; the gateway checks `signature`. An absent limit is a different term from any
    value, 0 included.
    """

    # `"any"`, or 1 to 16 lowercase DNS names of two labels or more, with no port.
    hosts: Literal["any"] | list[str]
    # The MiB of the largest object the capability pays for, at least 1.
    max_blob_mb: NotRequired[int]
    # The MiB above which it pays only for a client that passed the gateway's challenge.
    challenge_above_mb: NotRequired[int]
    # The 65-byte EIP-712 signature by the key that signed the capability, `0x` hex.
    signature: str


@dataclass(frozen=True)
class Delegate:
    """A delegate key the gateway holds."""

    address: str


@dataclass(frozen=True)
class Registration:
    """A capability the gateway took."""

    signer: str
    pool: str
    # Unix-seconds expiry.
    expiry: int
    # The hosts its terms name; `None` when they name `"any"`.
    hosts: tuple[str, ...] | None = None
    # The size limits its terms set, in MiB; `None` for one they do not set.
    max_blob_mb: int | None = None
    challenge_above_mb: int | None = None


@dataclass(frozen=True)
class RegisteredCapability:
    """A capability the gateway holds."""

    signer: str
    pool: str
    # The spending cap, in USDC base units.
    cap: int
    # Unix-seconds expiry.
    expiry: int
    # False in each entry: the gateway drops a capability that the chain shows cannot pay. One
    # whose pull stopped for funding can stay listed.
    spent: bool
    # The hosts its terms name; `None` when they name `"any"`.
    hosts: tuple[str, ...] | None = None
    # The size limits its terms set, in MiB; `None` for one they do not set.
    max_blob_mb: int | None = None
    challenge_above_mb: int | None = None


def _check(context: str) -> None:
    if context != "loopback":
        raise DecdnError(
            "CONFIG",
            "the SDK offers the delegate and capability API on a loopback client alone: open one on "
            "a localhost or loopback-address URL",
        )


def _headers(has_body: bool) -> dict[str, str]:
    return {"content-type": "application/json"} if has_body else {}


def _registration_body(capability: str, terms: CapabilityTerms) -> bytes:
    return json.dumps({"capability": capability, "terms": terms}).encode()


def _terms(answer: Any) -> dict[str, Any]:
    """The `hosts` and the limits an answer carries: absent is `None`."""
    hosts = answer.get("hosts")
    if hosts is not None and not isinstance(hosts, list):
        raise TypeError(f"hosts is not a list: {hosts!r}")
    limits = {k: answer.get(k) for k in ("max_blob_mb", "challenge_above_mb")}
    return {
        "hosts": None if hosts is None else tuple(text_field(h, "a host") for h in hosts),
        **{k: None if v is None else u64_field(v, k) for k, v in limits.items()},
    }


def _delegate(data: bytes) -> Delegate:
    return read_json("/_delegate", data, lambda p: Delegate(address=text_field(p["address"], "address")))


def _registration(data: bytes) -> Registration:
    return read_json(
        "/_capability",
        data,
        lambda p: Registration(
            signer=text_field(p["signer"], "signer"),
            pool=text_field(p["pool"], "pool"),
            expiry=u64_field(p["expiry"], "expiry"),
            **_terms(p),
        ),
    )


def _capabilities(data: bytes) -> list[RegisteredCapability]:
    def read(items: Any) -> list[RegisteredCapability]:
        if not isinstance(items, list):
            raise TypeError(f"expected a list, not {type(items).__name__}")
        return [
            RegisteredCapability(
                signer=text_field(i["signer"], "signer"),
                pool=text_field(i["pool"], "pool"),
                cap=u64_field(i["cap"], "cap"),
                expiry=u64_field(i["expiry"], "expiry"),
                spent=bool_field(i["spent"], "spent"),
                **_terms(i),
            )
            for i in items
        ]

    return read_json("/_capability", data, read)


class LoopbackApi:
    """The delegate and capability API of a loopback gateway."""

    def __init__(self, client: "Client") -> None:
        self._client = client

    def _call(self, method: str, path: str, body: bytes | None = None) -> bytes:
        c = self._client
        _check(c.context)
        response = c._send(f"{c._origin}{path}", method, _headers(body is not None), content=body)
        try:
            return response.read()
        finally:
            response.close()

    def delegate(self) -> Delegate:
        """Return the gateway's pending delegate key, the one to issue the next capability to.

        The gateway holds one pending key: every call returns the same address until a capability
        claims it, and the next call after that returns a fresh key.
        """
        return _delegate(self._call("GET", "/_delegate"))

    def register_capability(self, capability: str, terms: CapabilityTerms) -> Registration:
        """Register `capability`, a `dcap1:` issued to a key the gateway holds, under its signed `terms`.

        A key holds one capability per pool: a key the gateway does not hold, or a second capability
        from the same pool on one key, raises `CONFLICT`. Malformed terms, or terms that the key that
        signed the capability did not sign, raise `UNPROCESSABLE`.
        """
        return _registration(self._call("PUT", "/_capability", _registration_body(capability, terms)))

    def capabilities(self) -> list[RegisteredCapability]:
        """Return the capabilities the gateway holds, in registration order.

        A request is paid by the first one that can pay, whatever hosts its terms name. One
        whose pull stopped for funding pays last, until a pull it pays for ends whole.
        """
        return _capabilities(self._call("GET", "/_capability"))


class AsyncLoopbackApi:
    """The delegate and capability API of a loopback gateway: `LoopbackApi`, with coroutines."""

    def __init__(self, client: "AsyncClient") -> None:
        self._client = client

    async def _call(self, method: str, path: str, body: bytes | None = None) -> bytes:
        c = self._client
        _check(c.context)
        response = await c._send(f"{c._origin}{path}", method, _headers(body is not None), content=body)
        try:
            return await response.aread()
        finally:
            await response.aclose()

    async def delegate(self) -> Delegate:
        """Return the gateway's pending delegate key: `LoopbackApi`'s."""
        return _delegate(await self._call("GET", "/_delegate"))

    async def register_capability(self, capability: str, terms: CapabilityTerms) -> Registration:
        """Register `capability` under its signed `terms`: `LoopbackApi`'s."""
        return _registration(await self._call("PUT", "/_capability", _registration_body(capability, terms)))

    async def capabilities(self) -> list[RegisteredCapability]:
        """Return the capabilities the gateway holds, in registration order: `LoopbackApi`'s."""
        return _capabilities(await self._call("GET", "/_capability"))
