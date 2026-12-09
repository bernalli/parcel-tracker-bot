from __future__ import annotations

import asyncio
import gzip
import zlib
from collections.abc import AsyncIterator

import httpx
import pytest
import respx

from parcel_tracker.core.http_client import HttpClient, ResponseTooLargeError


@pytest.mark.asyncio
async def test_oversized_body_is_rejected() -> None:
    client = HttpClient(timeout=5.0, max_response_bytes=1024)
    async with respx.mock(base_url="https://example.test") as mock:
        mock.get("/big").respond(200, content=b"A" * 10_000)
        with pytest.raises(httpx.HTTPError):
            await client.get("https://example.test/big")
    await client.close()


@pytest.mark.asyncio
async def test_normal_body_round_trips() -> None:
    client = HttpClient(timeout=5.0, max_response_bytes=1024)
    async with respx.mock(base_url="https://example.test") as mock:
        mock.get("/ok").respond(200, json={"a": 1})
        mock.post("/p").respond(201, text="created")
        r = await client.get("https://example.test/ok", params={"id": "RR123456789DE"})
        assert r.status_code == 200 and r.json() == {"a": 1}
        assert mock.calls[0].request.url.params["id"] == "RR123456789DE"
        r2 = await client.post("https://example.test/p", json={"x": 1})
        assert r2.status_code == 201 and r2.text == "created"
    await client.close()


@pytest.mark.asyncio
async def test_gzip_body_is_decoded_once() -> None:
    client = HttpClient(timeout=5.0, max_response_bytes=1024)
    async with respx.mock(base_url="https://example.test") as mock:
        mock.post("/gz").respond(
            200,
            content=gzip.compress(b'{"ok": true}'),
            headers={"Content-Encoding": "gzip", "Content-Type": "application/json"},
        )
        r = await client.post("https://example.test/gz", json=[{"number": "X"}])
        assert r.json() == {"ok": True}
    await client.close()


@pytest.mark.asyncio
async def test_deflate_body_is_decoded_once() -> None:
    client = HttpClient(timeout=5.0, max_response_bytes=1024)
    async with respx.mock(base_url="https://example.test") as mock:
        mock.get("/df").respond(
            200,
            content=zlib.compress(b'{"ok": "deflate"}'),
            headers={"Content-Encoding": "deflate", "Content-Type": "application/json"},
        )
        r = await client.get("https://example.test/df")
        assert r.json() == {"ok": "deflate"}
    await client.close()


@pytest.mark.asyncio
async def test_gzip_zip_bomb_is_rejected_without_full_allocation() -> None:
    # 500 KB of zeros compresses well under 2 KB on the wire, but exceeds the 4 KB cap.
    bomb = gzip.compress(b"\x00" * (500 * 1024))
    assert len(bomb) < 4096
    client = HttpClient(timeout=5.0, max_response_bytes=4096, retry_profile=None)
    async with respx.mock(base_url="https://example.test") as mock:
        mock.get("/bomb").respond(
            200,
            content=bomb,
            headers={"Content-Encoding": "gzip", "Content-Length": str(len(bomb))},
        )
        with pytest.raises(ResponseTooLargeError):
            await client.get("https://example.test/bomb")
    await client.close()


class _SlowStream(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"part1"
        await asyncio.sleep(0.5)
        yield b"part2"


@pytest.mark.asyncio
async def test_slow_drip_response_hits_total_timeout() -> None:
    client = HttpClient(timeout=0.05, max_response_bytes=1024, retry_profile=None)
    async with respx.mock(base_url="https://example.test") as mock:
        mock.get("/slow").respond(200, stream=_SlowStream())
        with pytest.raises(httpx.ReadTimeout):
            await client.get("https://example.test/slow")
    await client.close()


@pytest.mark.asyncio
async def test_stacked_gzip_bomb_and_truncated_gzip_raise_decoding_error() -> None:
    stacked = gzip.compress(gzip.compress(b"A" * 4096))
    truncated = gzip.compress(b"hello world")[:-4]
    client = HttpClient(timeout=5.0, max_response_bytes=1024, retry_profile=None)
    async with respx.mock(base_url="https://example.test") as mock:
        mock.get("/stacked").respond(
            200,
            content=stacked,
            headers={"Content-Encoding": "gzip, gzip"},
        )
        mock.get("/trunc").respond(
            200,
            content=truncated,
            headers={"Content-Encoding": "gzip"},
        )
        with pytest.raises(httpx.DecodingError):
            await client.get("https://example.test/stacked")
        with pytest.raises(httpx.DecodingError):
            await client.get("https://example.test/trunc")
    await client.close()


def test_nat64_and_transition_ipv6_addresses_are_blocked() -> None:
    import ipaddress

    from parcel_tracker.core.http_client import _is_public_ip

    assert not _is_public_ip(ipaddress.ip_address("64:ff9b::a9fe:a9fe"))
    assert not _is_public_ip(ipaddress.ip_address("2002:7f00:1::"))
    assert not _is_public_ip(ipaddress.ip_address("2001::1"))
