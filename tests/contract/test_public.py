"""The SDK against a public gateway: the fake by default, the real binary when decdn's contract run
runs this file with `DECDN_CONTRACT`:
https://github.com/decdn/decdn/blob/main/crates/e2e/src/sdk_contract.rs
"""

import re
from collections.abc import Iterator

import httpx
import pytest

from decdn.base32 import hash_to_base32
from decdn.client import ByteRange, HeadInfo
from decdn.hashing import blake3_hex
from decdn.response import ContentRange
from tests.contract.fixture import Contract, contract, shipped_after
from tests.support.flavour import Driver, rejects

pytestmark = pytest.mark.anyio


@pytest.fixture(scope="module", name="contract")
def contract_fixture() -> Iterator[Contract]:
    c = contract("public")
    yield c
    c.close()


@pytest.fixture
async def client(contract: Contract, flavour: Driver) -> Driver:
    return await contract.open(flavour)


async def test_streams_a_blob_from_the_bare_host_verified_readable_by_any_origin(
    contract: Contract, client: Driver
) -> None:
    c = contract
    r = await client.get(f"decdn:{c.blob}")
    assert r.status == 200
    assert r.verified is True
    assert r.headers.get("access-control-allow-origin") == "*"
    assert r.headers.get("x-content-type-options") == "nosniff"
    assert blake3_hex(await client.read(r)) == c.blob


if shipped_after("0.3.1"):  # decdn/decdn#2817

    async def test_lets_any_origin_see_a_response_content_encoding(
        contract: Contract, flavour: Driver
    ) -> None:
        c = contract
        r = await c.fetch(flavour, f"{c.gateway_url}/{c.blob}", headers={"origin": "https://app.example"})
        assert r.status_code == 200
        listed = r.headers.get("access-control-expose-headers") or ""
        exposed = [h.strip().lower() for h in listed.split(",")]
        assert "content-encoding" in exposed
        assert "content-length" in exposed


async def test_verifies_an_entry_fetched_through_its_site(contract: Contract, client: Driver) -> None:
    c = contract
    r = await client.get(f"decdn:{c.bundle}/a.txt")
    assert r.verified is True
    assert r.content_type == "text/plain; charset=utf-8"
    assert r.content_length == len(c.files["a.txt"])
    assert await client.read(r) == c.files["a.txt"]


async def test_verifies_a_page_by_its_entry_hash_unrewritten(contract: Contract, client: Driver) -> None:
    c = contract
    r = await client.get(f"decdn:{c.bundle}/index.html")
    assert r.verified is True
    assert await client.read(r) == c.files["index.html"]


async def test_rewrites_the_page_on_its_site(contract: Contract, client: Driver) -> None:
    c = contract
    r = await client.get(f"decdn:{c.bundle}/index.html", verify=False)
    # A site is served as a web host serves one: no gateway policy.
    assert r.headers.get("content-security-policy") is None
    assert f"/_decdn/{c.blob}" in await client.text(r)


async def test_serves_a_window_of_a_sized_entry_as_206(contract: Contract, client: Driver) -> None:
    c = contract
    r = await client.get(f"decdn:{c.bundle}/data.bin", range=ByteRange(offset=1000, length=5000))
    assert r.status == 206
    assert r.verified == "skipped"
    size = len(c.files["data.bin"])
    assert r.content_range == ContentRange(offset=1000, length=5000, size=size)
    assert r.headers.get("accept-ranges") == "bytes"
    assert await client.read(r) == c.files["data.bin"][1000:6000]


async def test_refuses_a_window_past_the_end_with_the_size(contract: Contract, client: Driver) -> None:
    c = contract
    size = len(c.files["a.txt"])
    e = await rejects(
        client.get(f"decdn:{c.bundle}/a.txt", range=ByteRange(offset=size)), "RANGE_NOT_SATISFIABLE"
    )
    assert e.size == size


async def test_answers_head_on_an_entry_from_the_manifest(contract: Contract, client: Driver) -> None:
    c = contract
    m = await client.manifest(c.bundle)
    entry = m.entry("data.bin")
    assert entry is not None
    assert await client.head(f"decdn:{c.bundle}/data.bin") == HeadInfo(
        size=entry.size, hash=entry.hash, content_type="application/octet-stream"
    )


async def test_reads_the_manifest_the_bundle_hash_names(contract: Contract, client: Driver) -> None:
    c = contract
    m = await client.manifest(f"decdn:{c.bundle}/")
    assert m.hash == c.bundle
    assert sorted(e.path for e in m.entries) == sorted(c.files)


async def test_answers_a_ranged_preflight_from_any_origin(
    contract: Contract, flavour: Driver, client: Driver
) -> None:
    c = contract
    site = await client.site_url(f"decdn:{c.bundle}/data.bin")
    r = await c.fetch(
        flavour,
        site,
        method="OPTIONS",
        headers={
            "origin": "https://app.example",
            "access-control-request-method": "GET",
            "access-control-request-headers": "range",
        },
    )
    assert r.status_code == 204
    assert r.headers.get("access-control-allow-origin") == "*"
    assert r.headers.get("access-control-allow-methods") == "GET, HEAD"
    assert r.headers.get("access-control-allow-headers") == "range"
    assert "Content-Range" in (r.headers.get("access-control-expose-headers") or "")


async def test_answers_a_pointer_preflight_on_the_bare_host_only(
    contract: Contract, flavour: Driver, client: Driver
) -> None:
    c = contract
    preflight = {
        "origin": "https://app.example",
        "access-control-request-method": "PUT",
        "access-control-request-headers": "content-type",
    }
    bare = await c.fetch(flavour, f"{c.gateway_url}/_pointer", method="OPTIONS", headers=preflight)
    assert bare.status_code == 204
    assert bare.headers.get("access-control-allow-methods") == "PUT"
    assert bare.headers.get("access-control-allow-headers") == "content-type"
    site = httpx.URL(await client.site_url(f"decdn:{c.bundle}/"))
    origin = f"{site.scheme}://{site.netloc.decode('ascii')}"
    off = await c.fetch(flavour, f"{origin}/_pointer", method="OPTIONS", headers=preflight)
    assert off.status_code == 404


async def test_lets_any_origin_read_a_refusal(contract: Contract, flavour: Driver, client: Driver) -> None:
    c = contract
    size = len(c.files["a.txt"])
    r = await c.fetch(
        flavour,
        await client.site_url(f"decdn:{c.bundle}/a.txt"),
        headers={"origin": "https://app.example", "range": f"bytes={size}-"},
    )
    assert r.status_code == 416
    assert r.headers.get("access-control-allow-origin") == "*"
    assert "Content-Range" in (r.headers.get("access-control-expose-headers") or "")


if shipped_after("0.3.1"):  # decdn/decdn#2818

    async def test_redirects_a_directory_and_serves_its_index_on_its_site_and_under_decdn(
        contract: Contract, flavour: Driver
    ) -> None:
        c = contract
        index = c.files["docs/index.html"]
        gateway = httpx.URL(c.gateway_url)
        origin = f"{gateway.scheme}://{hash_to_base32(c.bundle)}.{gateway.netloc.decode('ascii')}"
        # The gateway treats a request without `Sec-Fetch-Mode` as a navigation and redirects it
        # from `/_decdn/` to the bundle's site; these headers make it a page's own request.
        page_request = {"sec-fetch-mode": "cors", "sec-fetch-site": "same-origin"}
        decdn = f"{origin}/_decdn/{c.bundle}"
        for base, query in ((origin, "?tab=2"), (decdn, "?ns=7")):
            for q in ("", query):
                r = await c.fetch(flavour, f"{base}/docs{q}", headers=page_request)
                assert r.status_code == 302, f"{base}/docs{q}"
                assert r.headers.get("location") == f"docs/{q}"
            # Under `/_decdn/`, `?ns=` routes the pull by a namespace the network need not
            # serve, so the directory's index is fetched without it there.
            for q in ("", query) if base == origin else ("",):
                page = await c.fetch(flavour, f"{base}/docs/{q}", headers=page_request)
                assert page.status_code == 200, f"{base}/docs/{q}"
                assert page.content == index
        site_head = await c.fetch(flavour, f"{origin}/docs?tab=2", method="HEAD", headers=page_request)
        assert site_head.status_code == 302
        assert site_head.headers.get("location") == "docs/?tab=2"
        head = await c.fetch(
            flavour, f"{origin}/_decdn/{c.bundle}/docs/", method="HEAD", headers=page_request
        )
        assert head.status_code == 302
        assert head.headers.get("location") == f"{origin}/docs/"


async def test_refuses_an_unknown_host(contract: Contract, flavour: Driver) -> None:
    r = await contract.fetch(flavour, "http://evil.example/")
    assert r.status_code == 403


async def test_redirects_a_bundle_on_the_bare_host_to_its_site(contract: Contract, flavour: Driver) -> None:
    c = contract
    r = await c.fetch(flavour, f"{c.gateway_url}/{c.bundle}/a.txt")
    assert r.status_code == 302
    gateway = httpx.URL(c.gateway_url)
    assert r.headers.get("location") == (
        f"{gateway.scheme}://{hash_to_base32(c.bundle)}.{gateway.netloc.decode('ascii')}/a.txt"
    )


async def test_stores_a_pointer_the_namespaces_owner_signs_and_its_host_serves_the_bundle(
    contract: Contract, flavour: Driver, client: Driver
) -> None:
    c = contract
    p = c.pointer
    if p is None:
        raise RuntimeError("the fixture has no pointer")
    namespace = c.namespace(flavour)
    signer = p.private_key
    set_ = await client.pointer_set(namespace=namespace, root=f"decdn:{c.bundle}/", signer=signer)
    assert set_.root == c.bundle
    assert set_.url == await client.namespace_url(namespace)
    page = await c.fetch(flavour, f"{set_.url}a.txt")
    assert page.status_code == 200
    assert page.content == c.files["a.txt"]
    replay = await rejects(
        client.pointer_set(namespace=namespace, root=c.bundle, seq=set_.seq, signer=signer), "CONFLICT"
    )
    assert replay.seq == set_.seq
    await rejects(
        client.pointer_set(namespace=namespace, root=c.bundle, seq=set_.seq + 1, signer=f"0x{'33' * 32}"),
        "FORBIDDEN",
    )


# A public gateway paid by capabilities alone, registered through the capability API on its bare
# host: decdn/decdn's gateway after release 0.3.1. A released gateway up to 0.3.1 pays from its own
# pool and has no API there, so it never collects these tests. decdn's harness registers one
# capability before the suite runs.
if shipped_after("0.3.1"):
    _ANY_ORIGIN = {"origin": "https://app.example"}
    _ENTRY_KEYS = ["cap", "expiry", "pool", "signer", "spent"]

    async def test_answers_the_pending_key_on_the_bare_host_to_any_origin(
        contract: Contract, flavour: Driver
    ) -> None:
        c = contract
        r = await c.fetch(flavour, f"{c.gateway_url}/_delegate", headers=_ANY_ORIGIN)
        assert r.status_code == 200
        assert r.headers.get("access-control-allow-origin") == "*"
        address = r.json()["address"]
        assert re.fullmatch(r"0x[0-9a-fA-F]{40}", address)
        again = await c.fetch(flavour, f"{c.gateway_url}/_delegate", headers=_ANY_ORIGIN)
        assert again.json()["address"] == address

    async def test_lists_the_capabilities_it_pays_with_to_any_origin(
        contract: Contract, flavour: Driver
    ) -> None:
        c = contract
        r = await c.fetch(flavour, f"{c.gateway_url}/_capability", headers=_ANY_ORIGIN)
        assert r.status_code == 200
        assert r.headers.get("access-control-allow-origin") == "*"
        held = r.json()
        assert len(held) >= 1
        assert all(list(entry) == _ENTRY_KEYS for entry in held)
        status = await c.fetch(flavour, f"{c.gateway_url}/_status", headers=_ANY_ORIGIN)
        assert status.status_code == 200
        body = status.json()
        assert "allowance" not in body
        assert all(list(entry) == _ENTRY_KEYS for entry in body["capabilities"])

    async def test_answers_a_capability_preflight_on_the_bare_host_only(
        contract: Contract, flavour: Driver, client: Driver
    ) -> None:
        c = contract
        preflight = {
            **_ANY_ORIGIN,
            "access-control-request-method": "PUT",
            "access-control-request-headers": "content-type",
        }
        bare = await c.fetch(flavour, f"{c.gateway_url}/_capability", method="OPTIONS", headers=preflight)
        assert bare.status_code == 204
        assert bare.headers.get("access-control-allow-origin") == "*"
        site = httpx.URL(await client.site_url(f"decdn:{c.bundle}/"))
        origin = f"{site.scheme}://{site.netloc.decode('ascii')}"
        for path in ("/_delegate", "/_capability"):
            off = await c.fetch(flavour, f"{origin}{path}")
            assert off.status_code == 404, path
