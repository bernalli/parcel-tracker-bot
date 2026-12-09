from __future__ import annotations

import socket
from typing import Any

import httpcore
import httpx
import pytest
import respx

from parcel_tracker.core.http_client import (
    HttpClient,
    UnsafeRedirectError,
    _BlockedAddressError,
    _SafeAsyncNetworkBackend,
)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "location",
    [
        "http://127.0.0.1:8080/admin",
        "http://169.254.169.254/latest/meta-data/",
        "https://192.0.2.10/internal",
        "https://198.51.100.7/",
        "https://[::1]/",
        "https://[::ffff:127.0.0.1]/",
        "https://224.0.0.1/",
        "https://localhost/",
        "https://bot.localhost/",
        "http://example.test/downgraded",
        "file:///etc/passwd",
        "http://[::1",
    ],
)
async def test_unsafe_redirect_is_refused(location: str) -> None:
    client = HttpClient(timeout=5.0)
    async with respx.mock(assert_all_called=False) as mock:
        mock.get("https://example.test/track").respond(302, headers={"Location": location})
        internal = mock.route().respond(200, text="secret")
        with pytest.raises(UnsafeRedirectError):
            await client.get("https://example.test/track")
        assert not internal.called
    await client.close()


@pytest.mark.asyncio
async def test_public_https_redirect_is_followed_and_preserves_history() -> None:
    client = HttpClient(timeout=5.0)
    async with respx.mock() as mock:
        mock.get("https://example.test/track").respond(
            301, headers={"Location": "https://www.example.test/track?id=1"}
        )
        mock.get("https://www.example.test/track").respond(200, text="ok")
        r = await client.get("https://example.test/track")
        assert r.status_code == 200 and r.text == "ok"
        assert str(r.url) == "https://www.example.test/track?id=1"
        assert len(r.history) == 1
        assert str(r.history[0].url) == "https://example.test/track"
    await client.close()


@pytest.mark.asyncio
async def test_cross_origin_redirect_strips_api_key_headers() -> None:
    client = HttpClient(timeout=5.0)
    async with respx.mock() as mock:
        mock.get("https://api.example.test/v1").respond(
            302, headers={"Location": "https://other.example.test/landing"}
        )
        mock.get("https://other.example.test/landing").respond(200, text="ok")
        r = await client.get(
            "https://api.example.test/v1",
            headers={"DHL-API-Key": "secret-dhl", "17token": "secret-17"},
        )
        assert r.text == "ok"
        assert mock.calls[0].request.headers["DHL-API-Key"] == "secret-dhl"
        assert "dhl-api-key" not in mock.calls[1].request.headers
        assert "17token" not in mock.calls[1].request.headers
    await client.close()


@pytest.mark.asyncio
async def test_relative_redirect_is_followed() -> None:
    client = HttpClient(timeout=5.0)
    async with respx.mock() as mock:
        mock.get("https://example.test/a").respond(302, headers={"Location": "/b"})
        mock.get("https://example.test/b").respond(200, text="ok")
        r = await client.get("https://example.test/a")
        assert r.text == "ok"
    await client.close()


@pytest.mark.asyncio
async def test_unsafe_redirect_is_not_retried() -> None:
    client = HttpClient(timeout=5.0)
    async with respx.mock() as mock:
        route = mock.get("https://example.test/track").respond(
            302, headers={"Location": "http://127.0.0.1/"}
        )
        with pytest.raises(httpx.HTTPError):
            await client.get("https://example.test/track")
        assert route.call_count == 1
    await client.close()


class _RecordingBackend(httpcore.AsyncNetworkBackend):
    def __init__(self) -> None:
        self.connected: list[tuple[str, int]] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        self.connected.append((host, port))
        return httpcore.AsyncNetworkStream()

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        raise AssertionError("unix socket should not be called")

    async def sleep(self, seconds: float) -> None:
        return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resolved_ip",
    ["127.0.0.1", "169.254.169.254", "192.0.2.10", "224.0.0.1", "::1", "::ffff:127.0.0.1"],
)
async def test_dns_resolution_to_non_public_ip_is_blocked(
    monkeypatch: pytest.MonkeyPatch, resolved_ip: str
) -> None:
    inner = _RecordingBackend()
    backend = _SafeAsyncNetworkBackend(inner=inner)

    def fake_getaddrinfo(
        host: str, port: int, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (resolved_ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    with pytest.raises(_BlockedAddressError):
        await backend.connect_tcp("evil.nip.io", 443)
    assert inner.connected == []


@pytest.mark.asyncio
async def test_dns_resolution_connects_to_validated_public_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inner = _RecordingBackend()
    backend = _SafeAsyncNetworkBackend(inner=inner)

    def fake_getaddrinfo(
        host: str, port: int, family: int = 0, type: int = 0, proto: int = 0, flags: int = 0
    ) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    await backend.connect_tcp("example.com", 443)
    assert inner.connected == [("93.184.216.34", 443)]
