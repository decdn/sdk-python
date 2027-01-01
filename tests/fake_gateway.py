"""An in-process fake of `decdn gateway`'s HTTP contract.

See https://github.com/decdn/decdn/blob/main/crates/cli/src/commands/gateway.rs and
https://github.com/decdn/decdn/blob/main/adr/appendix-gateway.md: the same hosts, statuses,
headers and JSON bodies, over content held in memory. `handle` answers an `httpx.Request`;
`transport` is an `httpx` transport that answers from the fake, for the SDK's clients. The contract
suite runs the same tests against this fake and against a real gateway, so a drift between the two
fails CI.
"""

import dataclasses
import json
import re
import secrets
import socket
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Literal

import httpx
from Crypto.Hash import keccak

from decdn.base32 import base32_to_hash, hash_to_base32
from decdn.capability import parse_capability
from decdn.errors import DecdnError
from decdn.hashing import blake3_hex
from decdn.manifest import BundleManifest, parse_manifest
from decdn.pointer import Pointer, PointerDomain, recover_pointer_signer
from decdn.uri import DecdnUri, format_uri, parse_uri

FakeMode = Literal["public", "loopback"]


@dataclass
class Seen:
    """One request the fake answered."""

    method: str
    url: str
    headers: httpx.Headers
    content: bytes


EXPOSED = (
    "Content-Length, Content-Encoding, Content-Range, Accept-Ranges, Content-Type, Content-Disposition, "
    "ETag, Retry-After, Link"
)
REWRITTEN = re.compile(r"\.(html?|hxt|shtml|css)\Z", re.IGNORECASE | re.ASCII)
TYPES: dict[str, str] = {
    "html": "text/html",
    "htm": "text/html",
    "css": "text/css",
    "txt": "text/plain",
    "json": "application/json",
    "js": "text/javascript",
    "bin": "application/octet-stream",
    "png": "image/png",
}
ACTIVE = (
    "application/xhtml+xml",
    "image/svg+xml",
    "application/xml",
    "application/javascript",
)
"""Types a browser runs or renders as a document; the bare host serves them as text."""

_EXT = re.compile(r"\.([^./]+)\Z")
_RANGE = re.compile(r"bytes=([0-9]*)-([0-9]*)")
_NAMESPACE = re.compile(r"[1-9][0-9]*")
_SITE_LABEL = re.compile(r"(?:([1-9][0-9]{0,9})-)?([a-z2-7]{52})")
_MAX_HINT = 9_999_999_999


def _parse_site_label(label: str) -> tuple[str, int | None] | None:
    """The bundle and namespace hint a canonical `[<ns>-]<hash32>` site label names."""
    m = _SITE_LABEL.fullmatch(label)
    hash_ = None if m is None else base32_to_hash(m[2])
    if m is None or hash_ is None:
        return None
    return hash_, None if m[1] is None else int(m[1])


_POINTER_BODY = re.compile(
    r'\s*\{\s*"namespace"\s*:\s*([0-9]+)\s*,\s*"root"\s*:\s*"0x([0-9a-fA-F]{64})"\s*,'
    r'\s*"seq"\s*:\s*([0-9]+)\s*,\s*"signature"\s*:\s*"(0x[0-9a-fA-F]*)"\s*\}\s*'
)
_DECDN_REF = re.compile(r"decdn:([0-9a-fA-F]{64})")
_HEX_BYTES = re.compile(r"(?:0x)?(?:[0-9a-fA-F]{2})*")
_HOST_NAME = re.compile(
    r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?![0-9]+\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
)
_MAX_HOSTS = 16
_SIGNATURE_BYTES = 65
_U64_MAX = 2**64 - 1


def _ext_type(name: str) -> str:
    m = _EXT.search(name)
    ext = m.group(1).lower() if m is not None else ""
    return TYPES.get(ext, "application/octet-stream")


def _site_type(name: str) -> str:
    """Return the type a site serves `name` as: its own, text in UTF-8."""
    t = _ext_type(name)
    return f"{t}; charset=utf-8" if t.startswith("text/") else t


def _bare_type(name: str) -> str:
    """Return the type the bare host serves `name` as: every text or active type as plain text."""
    t = _ext_type(name)
    return "text/plain; charset=utf-8" if t.startswith("text/") or t in ACTIVE else t


class _Body(httpx.SyncByteStream, httpx.AsyncByteStream):
    """A response body of `chunks`; with `cut`, it fails after them, as a body whose pull aborts does."""

    def __init__(self, chunks: Sequence[bytes], cut: bool = False) -> None:
        self._chunks = tuple(chunks)
        self._cut = cut

    def __iter__(self) -> Iterator[bytes]:
        yield from self._chunks
        if self._cut:
            raise httpx.ReadError("the pull failed")

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self._chunks:
            yield chunk
        if self._cut:
            raise httpx.ReadError("the pull failed")


def _response(status: int, body: bytes | None, headers: Mapping[str, str]) -> httpx.Response:
    """A response with exactly `headers`: `httpx` adds no length for a streamed body."""
    if body is None:
        return httpx.Response(status, headers=dict(headers))
    return httpx.Response(status, headers=dict(headers), stream=_Body((body,)))


def _text(status: int, body: str, headers: Mapping[str, str] | None = None) -> httpx.Response:
    return _response(
        status,
        None if status in (204, 304) else body.encode(),
        {"content-type": "text/plain; charset=utf-8", **(headers or {})},
    )


def _stringify(value: Any) -> str:
    """`JSON.stringify`: compact, non-ASCII as is."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _json(status: int, body: Any, headers: Mapping[str, str] | None = None) -> httpx.Response:
    return _response(
        status, _stringify(body).encode(), {"content-type": "application/json", **(headers or {})}
    )


def _window(range_: str | None, size: int) -> tuple[int, int] | Literal["unsatisfiable"] | None:
    """A `Range` header naming one window: `(offset, length)`, `"unsatisfiable"`, or `None` to ignore it."""
    m = None if range_ is None else _RANGE.fullmatch(range_.strip())
    if m is None:
        return None
    a, b = m.group(1), m.group(2)
    if a == "" and b == "":
        return None
    if a == "":
        n = min(int(b), size)
        return "unsatisfiable" if n == 0 else (size - n, n)
    start = int(a)
    if start >= size:
        return "unsatisfiable"
    end = size - 1 if b == "" else min(int(b), size - 1)
    if end < start:
        return None
    return (start, end - start + 1)


def _js_length(s: str) -> int:
    """The length of `s` in UTF-16 code units, as JavaScript counts a string."""
    return len(s.encode("utf-16-le", errors="surrogatepass")) // 2


MAX_BODY = 64 * 1024
"""The largest API body the gateway reads (64 KiB)."""
EXPIRY_MARGIN_SECS = 420
"""How long before its expiry nodes stop taking a capability: one redeem interval and 120 s."""
NO_CAPABILITY = "the gateway holds no capability that can pay: register one with PUT /_capability"
"""The loopback 402's text, less its newline, for a pull no held capability can pay."""
CANNOT_PAY = "the gateway cannot pay right now"
"""The public 503's `error`, for a pull no held capability can pay."""
API = ("/_delegate", "/_capability", "/_status")
"""The capability API paths, on the bare host of either kind of gateway."""
_EXPECTED = 'expected {"capability", "terms"}'


@dataclass(eq=False)
class Registered:
    """A capability a delegate key holds; `signer` and `pool` lowercase."""

    signer: str
    pool: str
    cap: int
    expiry: int
    # The terms: the hosts they name (`None` for `"any"`), and the size limits they set.
    hosts: list[str] | None = None
    max_blob_mb: int | None = None
    challenge_above_mb: int | None = None

    def registration(self) -> dict[str, Any]:
        """The fields both answers of `/_capability` carry; a term not set is absent."""
        fields = {
            "challenge_above_mb": self.challenge_above_mb,
            "expiry": self.expiry,
            "hosts": self.hosts,
            "max_blob_mb": self.max_blob_mb,
            "pool": self.pool,
            "signer": checksum(self.signer),
        }
        return {k: v for k, v in fields.items() if v is not None}


def _terms_shape(terms: Any) -> str | None:
    """What keeps `terms` from being the JSON shape of signed terms, or `None`.

    The signature is hex bytes, `0x` optional. The register handler checks its length after the key
    and pool checks, as the gateway checks the signature itself there; the fake never checks who
    signed it.
    """
    if not isinstance(terms, dict):
        return "the terms are no object"
    if unknown := set(terms) - {"hosts", "max_blob_mb", "challenge_above_mb", "signature"}:
        return f"unknown field {min(unknown)}"
    hosts = terms.get("hosts")
    if hosts != "any" and not (isinstance(hosts, list) and all(isinstance(h, str) for h in hosts)):
        return '"hosts" is "any" or a list of host names'
    for name in ("max_blob_mb", "challenge_above_mb"):
        limit = terms.get(name)
        if limit is not None and (type(limit) is not int or not 0 <= limit <= _U64_MAX):
            return f"{name} is no u64"
    signature = terms.get("signature")
    if not isinstance(signature, str) or _HEX_BYTES.fullmatch(signature) is None:
        return "the signature is no hex"
    return None


def _terms_refusal(terms: dict[str, Any]) -> str | None:
    """Why the gateway refuses well-shaped `terms`, their signature aside, or `None`."""
    if terms.get("max_blob_mb") == 0:
        return "max_blob_mb is 1 or more"
    hosts = terms["hosts"]
    if hosts == "any":
        return None
    if len(hosts) == 0:
        return 'the terms name at least one host, or "any"'
    if len(hosts) > _MAX_HOSTS:
        return (
            f"the terms name at most {_MAX_HOSTS} hosts, not {len(hosts)}: "
            "sign another capability for the others"
        )
    bad = next((h for h in hosts if _HOST_NAME.fullmatch(h) is None), None)
    return None if bad is None else f"a host is a lowercase DNS name with no port, not {_stringify(bad)}"


def checksum(address: str) -> str:
    """Return the EIP-55 spelling of a lowercase `0x` address, as the gateway writes addresses."""
    hex_ = address[2:].lower()
    digest = keccak.new(digest_bits=256, data=hex_.encode()).digest()
    out = "0x"
    for i, c in enumerate(hex_):
        byte = digest[i >> 1] if i >> 1 < len(digest) else 0
        nibble = (byte >> (4 if i % 2 == 0 else 0)) & 0xF
        out += c.upper() if nibble >= 8 else c
    return out


@dataclass(frozen=True)
class Listener:
    """A fake served over HTTP: `address` is `127.0.0.1:<port>`; `close` stops the server."""

    address: str
    close: Callable[[], None]


@dataclass(frozen=True)
class _SiteRef:
    """The bundle a site host names, with the namespace it names and the pointer it resolved through."""

    hash: str
    namespace: int | None = None
    pointer: int | None = None


class FakeGateway:
    """An in-memory `decdn gateway`, public or loopback."""

    def __init__(
        self,
        mode: FakeMode,
        *,
        host: str | None = None,
    ) -> None:
        """Make a fake, holding no capability.

        `host` is `host[:port]` of the bare host, by default `decdn.test` (public) or
        `127.0.0.1:8484` (loopback).
        """
        self.mode: FakeMode = mode
        # `host[:port]` of the bare host; settable so a listener can name the port it got.
        self.host: str = (
            host if host is not None else ("decdn.test" if mode == "public" else "127.0.0.1:8484")
        )
        self.blobs: dict[str, bytes] = {}
        # The raw blobs whose size a proof here proved.
        self._proven: set[str] = set()
        # Hashes whose pull no held capability can pay, which leaves the capabilities usable.
        self.unfunded: set[str] = set()
        # Raw blobs the gateway's cache holds whole: served with no capability.
        self.cached: set[str] = set()
        # Hashes served with one byte flipped.
        self.tampered: set[str] = set()
        # Hashes whose body aborts after its first half.
        self.truncated: set[str] = set()
        # Hashes answered 206 with their first byte, whatever the request asked: a lying gateway.
        self.partial: set[str] = set()
        # Sized hashes answered whole with 200, whatever Range the request carried.
        self.whole: set[str] = set()
        # Namespace pointers: namespace id → bundle hash.
        self.pointers: dict[int, str] = {}
        self.seen: list[Seen] = []
        # Delegate keys the gateway holds, lowercase.
        self.keys: set[str] = set()
        # The held key no capability claims yet, which `GET /_delegate` returns.
        self.pending: str | None = None
        # Capabilities in registration order: within a rank, the order the gateway pays with them.
        self.capabilities: list[Registered] = []
        # Pools, lowercase, whose pulls stop for funding: the next capability takes the pull, and one
        # from such a pool pays last from then on.
        self.unfunded_pools: set[str] = set()
        # The capability that paid each pull, in order.
        self.paid: list[Registered] = []
        # The capabilities that pay last after a funding stop, in the order they stopped: by the
        # pointer's host the request was on, and under `None` for every other request. A gateway
        # makes one that stopped on more than 16 hosts pay last on all of them; the fake does not.
        self._stopped: dict[str | None, list[Registered]] = {}
        # The deployment pointers are verified on (public).
        self.pointer_domain: PointerDomain | None = None
        # Namespace owners on that deployment, lowercase.
        self.owners: dict[int, str] = {}
        # The highest stored `seq` per namespace and signer.
        self._high_water: dict[str, int] = {}

    @property
    def url(self) -> str:
        """The bare origin, `http://<host>`."""
        return f"http://{self.host}"

    @property
    def _suffix(self) -> str:
        """The suffix under which site hosts live."""
        if self.mode == "public":
            return self.host
        return f"localhost:{self.host.split(':')[-1]}"

    def add_blob(self, data: bytes | str) -> str:
        """Store `data`, returning its hash."""
        b = data.encode() if isinstance(data, str) else data
        hash_ = blake3_hex(b)
        self.blobs[hash_] = b
        return hash_

    def add_bundle(self, files: dict[str, bytes | str], unsized: Sequence[str] = ()) -> BundleManifest:
        """Store a bundle of `files`, returning its manifest. `unsized` paths carry no `size`."""
        entries: list[dict[str, Any]] = []
        for path, data in files.items():
            hash_ = self.add_blob(data)
            size = len(self.blobs[hash_])
            entries.append(
                {"path": path, "hash": f"b3:{hash_}"}
                if path in unsized
                else {"path": path, "hash": f"b3:{hash_}", "size": size}
            )
        hash_ = self.add_blob(_stringify({"version": 1, "entries": entries}))
        return parse_manifest(self.blobs[hash_])

    def pend(self, address: str) -> None:
        """Make `address` the pending key, as if `GET /_delegate` had created it."""
        self.pending = address.lower()
        self.keys.add(self.pending)

    def grant(
        self,
        pool: str = "0x" + "11" * 32,
        *,
        signer: str = "0x" + "22" * 20,
        cap: int = 10_000_000,
        expiry: int = 1_900_000_000,
        hosts: list[str] | None = None,
    ) -> Registered:
        """Hold a capability as if it were registered, after any the fake holds; return it.

        `hosts` are the hosts its terms name; `None` is `"any"`.
        """
        held = Registered(signer=signer.lower(), pool=pool.lower(), cap=cap, expiry=expiry, hosts=hosts)
        self.keys.add(held.signer)
        self.capabilities.append(held)
        return held

    def transport(self) -> httpx.MockTransport:
        """An `httpx` transport that answers from this fake in-process, for `Client` and `AsyncClient`.

        `httpx.MockTransport` reads the request body (`read`/`aread`) before it calls `handle`.
        """
        return httpx.MockTransport(self.handle)

    def listen(self) -> Listener:
        """Serve this fake over HTTP on `127.0.0.1` at a free port, from a daemon thread.

        A request's URL is `http://<Host header><path>`, so one listener answers the bare host and
        every site host. A body whose pull fails (a `truncated` hash) ends with the connection
        closed mid-way, as the gateway aborts it.
        """
        server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(self))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        def close() -> None:
            server.shutdown()
            server.server_close()

        return Listener(f"127.0.0.1:{server.server_address[1]}", close)

    def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer `request`, as the gateway would over HTTP."""
        self.seen.append(Seen(request.method, str(request.url), request.headers, request.content))
        response = self._route(request)
        if self.mode == "public":
            response.headers["access-control-allow-origin"] = "*"
            response.headers["access-control-expose-headers"] = EXPOSED
        return response

    def _route(self, req: httpx.Request) -> httpx.Response:
        url = req.url
        host = url.host if url.port is None else f"{url.host}:{url.port}"
        suffix = self._suffix
        labels = host[: -len(suffix) - 1] if host.endswith(f".{suffix}") else None
        bare = host == self.host or (self.mode == "loopback" and host == f"localhost:{suffix.split(':')[1]}")
        site: _SiteRef | None = None
        if labels is not None:
            parsed = _parse_site_label(labels)
            if parsed is not None:
                hash_, hint = parsed
                site = _SiteRef(hash_) if hint is None else _SiteRef(hash_, namespace=hint)
            elif self.mode == "public" and _NAMESPACE.fullmatch(labels) is not None:
                ns = int(labels)
                root = self.pointers.get(ns)
                if root is None:
                    return _text(404, f"namespace {ns} has no pointer on this gateway\n")
                site = _SiteRef(root, namespace=ns, pointer=ns)
        if site is None and not bare:
            return _text(403, "unknown Host\n")
        if self.mode == "loopback":
            refused = self._gate(req)
            if refused is not None:
                return refused
        path, search = _path_and_search(url)
        if self.mode == "public" and req.method == "OPTIONS":
            return self._preflight(path, site is None)
        if site is not None:
            return self._site(req, path, search, site)
        return self._bare(req, path, search)

    def _own_origin(self, origin: str) -> bool:
        """Whether `origin` is the loopback gateway's own: its bare host or one of its sites."""
        if not origin.startswith("http://"):
            return False
        host = origin[len("http://") :]
        port = self.host.split(":")[-1]
        if host in (self.host, f"localhost:{port}"):
            return True
        suffix = f".localhost:{port}"
        if not host.endswith(suffix):
            return False
        return _parse_site_label(host[: -len(suffix)]) is not None

    def _gate(self, req: httpx.Request) -> httpx.Response | None:
        """The loopback browser-header gate every request passes: `None` to go on, else the 403.

        A top-level `GET` navigation (`Sec-Fetch-Mode: navigate`, `Sec-Fetch-Dest: document`) goes on
        from anywhere. Otherwise a page on another site or origin, or a request that looks like a
        browser (an `Origin`, or a `Mozilla/` user agent) but sends no `Sec-Fetch-Site`, is refused;
        a client outside a browser goes on.
        """
        if (
            req.method == "GET"
            and req.headers.get("sec-fetch-mode") == "navigate"
            and req.headers.get("sec-fetch-dest") == "document"
        ):
            return None
        fetch_site = req.headers.get("sec-fetch-site")
        if fetch_site == "cross-site":
            return _text(403, f"{CROSS_SITE}\n")
        origin = req.headers.get("origin")
        if origin is not None and not self._own_origin(origin):
            return _text(403, f"{CROSS_ORIGIN}\n")
        browser = origin is not None or (req.headers.get("user-agent") or "").startswith("Mozilla/")
        if fetch_site is None and browser:
            return _text(403, f"{NO_FETCH_SITE}\n")
        return None

    def _preflight(self, path: str, bare: bool) -> httpx.Response:
        if (path in API or path == "/_pointer") and not bare:
            return _text(404, "the gateway API answers on the gateway origin only\n")
        if path == "/_pointer":
            methods, headers = "PUT", "content-type"
        elif path == "/_capability":
            methods, headers = "GET, PUT", "content-type"
        elif path in API:
            methods, headers = "GET", "content-type"
        else:
            methods, headers = "GET, HEAD", "range"
        return _text(
            204,
            "",
            {
                "access-control-allow-methods": methods,
                "access-control-allow-headers": headers,
                "access-control-max-age": "600",
            },
        )

    def _pay(
        self, uri: DecdnUri, pointer: int | None = None, *, lookup: bool = False
    ) -> httpx.Response | None:
        """Pay the pull of `uri`: `None` when the cache holds it or a held capability pays.

        `pointer` is the namespace whose pointer serves the request on a public gateway (`None`
        for any other request). When a pull stops for funding on a capability, the next one takes
        the request, and the stopped one pays last on that host until a pull it pays for there ends
        whole, which a size `lookup` does not. When none can pay, the refusal.
        """
        if uri.kind == "blob" and uri.hash in self.cached:
            return None
        if uri.hash in self.unfunded:
            return self._cannot_pay(uri)
        whole = not lookup and uri.hash in self.blobs and uri.hash not in self.truncated
        # Terms name a host with no port.
        host = None if pointer is None else f"{pointer}.{self.host.split(':')[0]}"
        unfunded = {p.lower() for p in self.unfunded_pools}
        stopped = self._stopped.setdefault(host, [])
        for held in self._paying(host):
            stops = held.pool in unfunded
            if held in stopped and (stops or whole):
                stopped.remove(held)
            if stops:
                stopped.append(held)
                continue
            self.paid.append(held)
            return None
        return self._cannot_pay(uri)

    def _paying(self, host: str | None) -> list[Registered]:
        """The capabilities that may pay for a request, outside the expiry margin, in order of payment.

        On a loopback gateway, every one as registered. On a public one, those whose terms name
        `host`, then those for any host. After them, those that stopped for funding on `host`.
        """
        deadline = int(time.time()) + EXPIRY_MARGIN_SECS
        usable = [r for r in self.capabilities if r.expiry > deadline]
        if self.mode == "public":
            named = [r for r in usable if r.hosts is not None and host in r.hosts]
            usable = named + [r for r in usable if r.hosts is None]
        stopped = self._stopped.get(host, [])
        return [r for r in usable if r not in stopped] + [r for r in stopped if r in usable]

    def _cannot_pay(self, uri: DecdnUri) -> httpx.Response:
        """The answer when nothing can pay for `uri`: 402 text (loopback) or 503 JSON (public)."""
        if self.mode == "loopback":
            return _text(402, f"{NO_CAPABILITY}\n")
        canonical = format_uri(uri)
        return _json(
            503,
            {"error": CANNOT_PAY, "retry_after_secs": 60, "uri": canonical},
            {"retry-after": "60", "link": f'<{canonical}>; rel="alternate"'},
        )

    def _bare(self, req: httpx.Request, path: str, search: str) -> httpx.Response:
        api = self._api(req, path)
        if api is not None:
            return api
        if self.mode == "public" and req.method == "HEAD" and path in ("/", "/favicon.ico"):
            return _text(200, "")
        if req.method == "GET" and path == "/":
            return _response(200, b"<h1>decdn gateway</h1>", {"content-type": "text/html; charset=utf-8"})
        if req.method == "HEAD" and self.mode == "loopback":
            return _text(405, "", {"allow": "GET"})
        if req.method not in ("GET", "HEAD"):
            return _text(405, "method not allowed\n")
        try:
            uri = parse_uri(f"decdn:{path[1:]}{search}")
        except DecdnError as e:
            return _text(400, f"{e}\n")
        # A public gateway serves a bundle on its site; a loopback one redirects a navigation there
        # and serves anything else on the bare host.
        navigate = req.headers.get("sec-fetch-mode") == "navigate"
        if uri.kind != "blob" and (self.mode == "public" or navigate):
            return self._to_site(uri)
        if req.method == "HEAD":
            return self._head_blob(uri)
        return self._serve(uri, "bare", req.headers.get("range"))

    def _api(self, req: httpx.Request, path: str) -> httpx.Response | None:
        """The gateway API on the bare host, or `None` for a content path."""
        method = req.method
        if self.mode == "public" and path == "/_pointer" and method == "PUT":
            return self._put_pointer(req)
        # A loopback gateway answers nothing cross-origin; a public one answers its preflights in
        # `_preflight`.
        if method == "OPTIONS":
            return _text(403, "no cross-origin access\n")
        if path == "/_delegate" and method == "GET":
            address = self.pending
            if address is None:
                address = f"0x{secrets.token_hex(20)}"
                self.pend(address)
            return _json(200, {"address": checksum(address)})
        if path == "/_capability" and method == "PUT":
            return self._register(req)
        if path == "/_capability" and method == "GET":
            return _json(200, self._held())
        if path == "/_status" and method == "GET":
            return _json(200, {"capabilities": self._held()})
        if path == "/_pointer" and method == "PUT":
            return _text(404, "a loopback gateway holds no namespace pointers\n")
        return None

    def _held(self) -> list[dict[str, Any]]:
        """The capabilities `GET /_capability` lists: unexpired, in registration order."""
        now = int(time.time())
        return [
            {"cap": r.cap, **r.registration(), "spent": False} for r in self.capabilities if r.expiry > now
        ]

    def _register(self, req: httpx.Request) -> httpx.Response:
        """`PUT /_capability`: a key the gateway holds takes the capability, one per pool, under
        its signed terms."""
        body = _body_text(req)
        if _js_length(body) > MAX_BODY:
            return _text(413, "body too large\n")
        try:
            request = json.loads(body, parse_constant=_no_constant)
        except (ValueError, RecursionError) as e:
            return _text(422, f"{_EXPECTED}: {e}\n")
        # The body names the capability and its terms, and nothing else.
        if not isinstance(request, dict) or set(request) != {"capability", "terms"}:
            return _text(422, f"{_EXPECTED}: a field is missing or unknown\n")
        capability, terms = request["capability"], request["terms"]
        if not isinstance(capability, str):
            return _text(422, f"{_EXPECTED}: the capability is no string\n")
        if (wrong := _terms_shape(terms)) is not None:
            return _text(422, f"{_EXPECTED}: {wrong}\n")
        if (refusal := _terms_refusal(terms)) is not None:
            return _text(422, f"{refusal}\n")
        try:
            grant = parse_capability(capability.strip())
        except DecdnError as e:
            return _text(422, f"{e}\n")
        if grant.spending_cap == 0:
            return _text(422, "the capability's cap is zero\n")
        if grant.expiry <= int(time.time()) + EXPIRY_MARGIN_SECS:
            return _text(422, "the capability expires inside the expiry margin\n")
        signer = grant.signer.lower()
        pool = grant.pool_id.lower()
        if signer not in self.keys:
            return _text(409, "the capability names no key this gateway holds: get one from GET /_delegate\n")
        if any(r.signer == signer and r.pool == pool for r in self.capabilities):
            return _text(
                409,
                "that key already holds a capability from this pool: get a new key from GET /_delegate\n",
            )
        if len(terms["signature"].removeprefix("0x")) != 2 * _SIGNATURE_BYTES:
            return _text(422, "the terms signature is malformed\n")
        held = Registered(
            signer=signer,
            pool=pool,
            cap=grant.spending_cap,
            expiry=grant.expiry,
            hosts=None if terms["hosts"] == "any" else terms["hosts"],
            max_blob_mb=terms.get("max_blob_mb"),
            challenge_above_mb=terms.get("challenge_above_mb"),
        )
        self.capabilities.append(held)
        if self.pending == signer:
            self.pending = None
        return _json(201, held.registration())

    def _put_pointer(self, req: httpx.Request) -> httpx.Response:
        body = _body_text(req)
        if _js_length(body) > MAX_BODY:
            return _text(413, "body too large\n")
        m = _POINTER_BODY.fullmatch(body)
        if m is None:
            return _text(422, 'expected {"namespace","root","seq","signature"}\n')
        ns_text, root_hex, seq_text, signature = m.groups()
        namespace = int(ns_text)
        seq = int(seq_text)
        root = root_hex.lower()
        if self.pointer_domain is None:
            return _text(502, "no chain\n")
        try:
            signer = recover_pointer_signer(self.pointer_domain, Pointer(namespace, root, seq), signature)
        except Exception:
            return _text(422, "the pointer signature is malformed\n")
        key = f"{namespace}:{signer}"
        held = self._high_water.get(key)
        if held is not None and seq <= held:
            return _response(
                409,
                f'{{"error":"the gateway holds a pointer at or above this seq","seq":{held}}}'.encode(),
                {"content-type": "application/json"},
            )
        owner = self.owners.get(namespace)
        if owner is None:
            return _text(404, f"namespace {namespace} does not exist\n")
        if owner != signer:
            return _text(
                403,
                f"the pointer is signed by {signer}; namespace {namespace} is owned by {owner}\n",
            )
        self._high_water[key] = seq
        self.pointers[namespace] = root
        return _response(
            201,
            f'{{"namespace":{namespace},"root":"{root}","seq":{seq},'
            f'"url":"http://{namespace}.{self.host}/"}}'.encode(),
            {"content-type": "application/json"},
        )

    def _to_site(self, uri: DecdnUri, directory: bool = False) -> httpx.Response:
        """A redirect to bundle or entry `uri` on its site, at its entry path.

        With `directory`, `uri` names a directory's `index.html` (as `_directory_index` reads it),
        and the URL drops `index.html` to name the directory itself. A namespace hint that no site
        label holds gets 400.
        """
        if uri.namespace is not None and uri.namespace > _MAX_HINT:
            return _text(400, "a site host carries a namespace hint of at most 10 digits\n")
        label = hash_to_base32(uri.hash)
        suffix = self._suffix
        host = f"{label}.{suffix}" if uri.namespace is None else f"{uri.namespace}-{label}.{suffix}"
        path = format_uri(DecdnUri(hash=uri.hash, kind=uri.kind, path=uri.path))[len("decdn:") + 64 :]
        if directory and path.endswith("/index.html"):
            path = path.removesuffix("index.html")
        return _response(302, None, {"location": f"http://{host}{path}"})

    def _site(self, req: httpx.Request, path: str, search: str, site: _SiteRef) -> httpx.Response:
        if path in API or path == "/_pointer":
            return _text(404, "the gateway API answers on the gateway origin only\n")
        if req.method == "HEAD" and self.mode == "loopback":
            return _text(405, "", {"allow": "GET"})
        if req.method not in ("GET", "HEAD"):
            return _text(405, "method not allowed\n")
        # A site spends only for its own pages, the user and a top-level navigation: one that loads
        # a whole page (`Sec-Fetch-Dest: document`), not a frame. A request with no `Sec-Fetch-Mode`
        # is taken as a navigation.
        fetch_site = req.headers.get("sec-fetch-site")
        top_level = (
            req.headers.get("sec-fetch-mode", "navigate") == "navigate"
            and req.headers.get("sec-fetch-dest") == "document"
        )
        if (
            self.mode == "loopback"
            and fetch_site is not None
            and fetch_site not in ("same-origin", "none")
            and not top_level
        ):
            return _text(403, "a site answers only its own pages and top-level navigation\n")
        if path.startswith("/_decdn/"):
            rest, directory = _directory_index(path[len("/_decdn/") :])
            try:
                uri = parse_uri(f"decdn:{rest}{search}")
            except DecdnError as e:
                return _text(400, f"{e}\n")
            # A capability for the site's host pays for its pointer's own bundle alone.
            pointer = site.pointer if uri.hash == site.hash else None
            # A request with no `Sec-Fetch-Mode` is taken as a navigation.
            navigation = req.headers.get("sec-fetch-mode", "navigate") == "navigate"
            if uri.kind != "blob" and (req.method == "HEAD" or navigation):
                # A HEAD or a navigation of a bundle or an entry redirects to its site, without
                # reading the manifest or paying for anything.
                response = self._to_site(uri, directory)
            elif req.method == "HEAD":
                response = self._head_blob(uri, pointer)
            else:
                response = self._serve(uri, "site", req.headers.get("range"), search, pointer)
        else:
            # The query belongs to the page's scripts: the gateway interprets none of it, and a
            # directory's redirect keeps it. A path ending in `/` serves its `index.html`.
            entry = f"{path}index.html" if len(path) > 1 and path.endswith("/") else path
            try:
                uri = parse_uri(f"decdn:{site.hash}{entry}")
            except DecdnError as e:
                return _text(404, f"{e}\n")
            if site.namespace is not None:
                uri = dataclasses.replace(uri, namespace=site.namespace)
            response = (
                self._head_site(uri, search)
                if req.method == "HEAD"
                else self._serve(uri, "site", req.headers.get("range"), search, site.pointer)
            )
        return response

    def _manifest_of(self, hash_: str) -> BundleManifest | httpx.Response:
        data = self.blobs.get(hash_)
        if data is None:
            return _text(404, "not found\n")
        try:
            return parse_manifest(data)
        except DecdnError as e:
            return _text(404, f"{e}\n")

    def _head_site(self, uri: DecdnUri, search: str) -> httpx.Response:
        """`HEAD` of a site's own path; a path that names a directory redirects to it with `search` kept."""
        manifest = self._manifest_of(uri.hash)
        if isinstance(manifest, httpx.Response):
            return manifest
        path = "index.html" if uri.kind == "bundle" else (uri.path or "")
        entry = manifest.entry(path)
        if entry is None:
            if manifest.entry(f"{path}/index.html") is not None:
                return _to_directory(uri, search)
            return _text(404, f"no entry {path}\n")
        headers = {
            "content-type": _site_type(path),
            "etag": f'"{entry.hash}"',
            "x-content-type-options": "nosniff",
        }
        if entry.size is not None and not REWRITTEN.search(path):
            headers["content-length"] = str(entry.size)
            headers["accept-ranges"] = "bytes"
        return _response(200, None, headers)

    def _head_blob(self, uri: DecdnUri, pointer: int | None = None) -> httpx.Response:
        """`HEAD` of a raw blob on a public gateway.

        It is free for a blob whose size is proven, else refused or failed as its `GET` would be
        before it pays for the size proof. `pointer` is as `_pay` takes it.
        """
        headers = {
            "content-type": "application/octet-stream",
            "etag": f'"{uri.hash}"',
            "x-content-type-options": "nosniff",
        }
        data = self.blobs.get(uri.hash)
        # The empty root is empty, with no proof.
        if uri.hash not in self._proven and (data is None or len(data) != 0):
            refused = self._pay(uri, pointer, lookup=True)
            if refused is not None:
                return refused
            if data is None:
                return _text(404, "not found\n")
            self._proven.add(uri.hash)
        if data is not None:
            headers["content-length"] = str(len(data))
            headers["accept-ranges"] = "bytes"
        return _response(200, None, headers)

    def _serve(
        self,
        uri: DecdnUri,
        present: Literal["bare", "site"],
        range_: str | None,
        search: str = "",
        pointer: int | None = None,
    ) -> httpx.Response:
        """Serve `uri`; on a site, `search` is the request's query, which a directory's redirect keeps.

        `pointer` is as `_pay` takes it.
        """
        refused = self._pay(uri, pointer)
        if refused is not None:
            return refused
        if uri.kind == "blob":
            # The gateway proves a raw blob's size before it answers, so a raw blob answers as a
            # sized entry does.
            data = self.blobs.get(uri.hash)
            if data is None:
                return _text(404, "not found\n")
            self._proven.add(uri.hash)
            return self._sized(
                uri.hash,
                data,
                len(data),
                range_,
                {
                    "content-type": "application/octet-stream",
                    "content-disposition": f'inline; filename="{uri.hash}"',
                    "x-content-type-options": "nosniff",
                },
            )
        manifest = self._manifest_of(uri.hash)
        if isinstance(manifest, httpx.Response):
            return manifest
        if uri.kind == "bundle":
            if present == "site" and manifest.entry("index.html") is not None:
                return self._entry(
                    dataclasses.replace(uri, kind="entry", path="index.html"), manifest, present, None
                )
            links = "".join(f'<li><a href="{e.path}">{e.path}</a></li>' for e in manifest.entries)
            return _response(200, f"<ul>{links}</ul>".encode(), {"content-type": "text/html; charset=utf-8"})
        return self._entry(uri, manifest, present, range_, search)

    def _entry(
        self,
        uri: DecdnUri,
        manifest: BundleManifest,
        present: Literal["bare", "site"],
        range_: str | None,
        search: str = "",
    ) -> httpx.Response:
        """One entry, by its manifest path; on a site, a directory with an `index.html` redirects to it."""
        path = uri.path or ""
        entry = manifest.entry(path)
        if entry is None:
            if present == "site" and manifest.entry(f"{path}/index.html") is not None:
                return _to_directory(uri, search)
            return _text(404, f"no entry {path} in bundle\n")
        if entry.hash in self.unfunded:
            return self._cannot_pay(uri)
        data = self.blobs.get(entry.hash)
        if data is None:
            return _text(502, "the upstream pull failed\n")
        name = path.split("/")[-1]
        rewrite = present == "site" and REWRITTEN.search(path) is not None
        headers = {
            "content-type": _site_type(name) if present == "site" else _bare_type(name),
            "content-disposition": f'inline; filename="{name}"',
            "x-content-type-options": "nosniff",
        }
        if rewrite:
            out = _DECDN_REF.sub(r"/_decdn/\1", data.decode("utf-8-sig", errors="replace"))
            return self._body(entry.hash, out.encode(), 200, headers)
        if entry.size is None:
            return self._body(entry.hash, data, 200, headers)
        return self._sized(entry.hash, data, entry.size, range_, headers)

    def _sized(
        self,
        hash_: str,
        data: bytes,
        size: int,
        range_: str | None,
        headers: dict[str, str],
    ) -> httpx.Response:
        """The answer for `data` of known `size`.

        One `range_` answers 206, or 416 past the end; else the whole answers with its length.
        """
        headers["accept-ranges"] = "bytes"
        w = None if hash_ in self.whole else _window(range_, size)
        if w == "unsatisfiable":
            return _text(416, "range not satisfiable\n", {"content-range": f"bytes */{size}"})
        if w is None:
            headers["content-length"] = str(size)
            return self._body(hash_, data, 200, headers)
        offset, length = w
        headers["content-length"] = str(length)
        headers["content-range"] = f"bytes {offset}-{offset + length - 1}/{size}"
        return self._body(hash_, data[offset : offset + length], 206, headers)

    def _body(self, hash_: str, data: bytes, status: int, headers: dict[str, str]) -> httpx.Response:
        """A streamed body of `data`, in two chunks, honouring the fault sets for `hash_`."""
        if hash_ in self.partial and status == 200 and len(data) > 1:
            return _response(206, data[:1], {**headers, "content-range": f"bytes 0-0/{len(data)}"})
        out = data
        if hash_ in self.tampered and len(data) > 0:
            out = bytes([data[0] ^ 0xFF]) + data[1:]
        half = -(-len(out) // 2)
        if hash_ in self.truncated:
            chunks: tuple[bytes, ...] = (out[:half],)
        else:
            chunks = (out[:half], out[half:]) if half < len(out) else (out[:half],)
        return httpx.Response(status, headers=headers, stream=_Body(chunks, cut=hash_ in self.truncated))


def _handler(fake: FakeGateway) -> type[BaseHTTPRequestHandler]:
    """A request handler class that answers from `fake` over HTTP/1.1."""

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _serve(self) -> None:
            length = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(length) if length > 0 else None
            host = self.headers.get("host") or fake.host
            response = fake.handle(
                httpx.Request(
                    self.command, f"http://{host}{self.path}", headers=self.headers.items(), content=body
                )
            )
            self.send_response_only(response.status_code)
            for key, value in response.headers.multi_items():
                self.send_header(key, value)
            empty = self.command == "HEAD" or response.status_code in (204, 304)
            chunked = not empty and "content-length" not in response.headers
            if chunked:
                self.send_header("transfer-encoding", "chunked")
            self.end_headers()
            if empty:
                response.close()
                return
            stream = response.stream
            assert isinstance(stream, httpx.SyncByteStream)
            try:
                for chunk in stream:
                    if chunked and chunk:
                        self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    elif chunk:
                        self.wfile.write(chunk)
            except httpx.ReadError:
                # The gateway aborts a body whose pull fails after its first byte.
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            if chunked:
                self.wfile.write(b"0\r\n\r\n")

        do_GET = do_HEAD = do_PUT = do_POST = do_DELETE = do_OPTIONS = do_PATCH = _serve

    return Handler


def _path_and_search(url: httpx.URL) -> tuple[str, str]:
    """A URL's percent-encoded path and its `?query` (empty for none), as a web `URL` spells them."""
    path = url.raw_path.split(b"?", 1)[0].decode("ascii")
    query = url.query.decode("ascii")
    return path, f"?{query}" if query else ""


def _directory_index(rest: str) -> tuple[str, bool]:
    """A site's `/_decdn/<rest>` path as the rest of a `decdn:` URI, and whether it names a directory.

    `<hash>/<dir>/` reads as `<hash>/<dir>/index.html`, as a site's own directory paths do. It goes
    by the trailing `/` alone, without reading the manifest. The bundle root (`<hash>/`) stays as
    it is.
    """
    _, sep, entry = rest.partition("/")
    directory = sep != "" and entry != "" and entry.endswith("/")
    return (f"{rest}index.html" if directory else rest), directory


def _to_directory(uri: DecdnUri, search: str) -> httpx.Response:
    """A redirect from entry `uri` to the directory it names, with the request's `search` kept.

    The location is the entry's last path segment and a `/`, which resolves against the request
    URL, so it holds on a site's own path and under `/_decdn/` alike.
    """
    link = format_uri(DecdnUri(hash=uri.hash, kind=uri.kind, path=uri.path))
    return _response(302, None, {"location": f"{link.rsplit('/', 1)[-1]}/{search}"})


CROSS_SITE = "a page on another site may not use the gateway"
"""The loopback 403's text, less its newline, for `Sec-Fetch-Site: cross-site`."""
CROSS_ORIGIN = "a page on another origin may not use the gateway"
"""The loopback 403's text, less its newline, for an `Origin` that is not the gateway's own."""
NO_FETCH_SITE = "a browser that sends no Sec-Fetch-Site may not use the gateway"
"""The loopback 403's text, less its newline, for a browser that sends no `Sec-Fetch-Site`."""


def _body_text(req: httpx.Request) -> str:
    """The request body as `Request.text()` reads it: UTF-8, a leading BOM dropped, bad bytes replaced."""
    return req.content.decode("utf-8-sig", errors="replace")


def _no_constant(name: str) -> Any:
    """Refuse `NaN` and `Infinity`, which `JSON.parse` does not read."""
    raise ValueError(f"unexpected token {name}")
