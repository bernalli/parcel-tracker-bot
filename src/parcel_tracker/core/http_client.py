"""Shared async HTTP client with UA rotation and configured timeouts."""

from __future__ import annotations

import asyncio
import functools
import ipaddress
import random
import re
import socket
import zlib
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, TypeAlias

import httpcore
import httpx

from parcel_tracker.core.retry_policy import RetryProfile, RetryProfileConfig, send_with_retry

_DEFAULT_USER_AGENTS: list[str] = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_2) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.2 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.2 Mobile/15E148 Safari/604.1",
]


# Carrier pages are a few hundred KB at most; anything far larger is an error page
# loop, a misbehaving upstream or an attack, and must not be buffered whole.
MAX_RESPONSE_BYTES = 5 * 1024 * 1024


_ResponseBuilder: TypeAlias = Callable[[httpx.Response, bytearray, httpx.Request], httpx.Response]


def _decoded_once(build: _ResponseBuilder) -> _ResponseBuilder:
    """Stop httpx decoding an already-decoded body a second time.

    ``aiter_bytes()`` decompresses the stream, but the original response still
    carries ``Content-Encoding``; rebuilt with it, httpx would decode again and
    fail. Only encoded responses are touched; plain ones pass through as is.

    Parameters
    ----------
    build : _ResponseBuilder
        Builds a buffered response from the streamed one and its decoded body.

    Returns
    -------
    _ResponseBuilder
        ``build``, with the encoding headers dropped from encoded responses.
    """

    @functools.wraps(build)
    def wrapper(
        response: httpx.Response, body: bytearray, request: httpx.Request
    ) -> httpx.Response:
        if "Content-Encoding" in response.headers:
            headers = response.headers.copy()
            del headers["Content-Encoding"]
            headers.pop("Content-Length", None)
            response = httpx.Response(
                status_code=response.status_code,
                headers=headers,
                request=request,
                extensions=response.extensions,
                history=response.history,
            )
        return build(response, body, request)

    return wrapper


@_decoded_once
def _buffered_response(
    response: httpx.Response, body: bytearray, request: httpx.Request
) -> httpx.Response:
    """Rebuild a closed streamed ``response`` around its buffered ``body``.

    Parameters
    ----------
    response : httpx.Response
        The streamed response, already read and closed.
    body : bytearray
        Its decoded body, within the size cap.
    request : httpx.Request
        The final request that produced it.

    Returns
    -------
    httpx.Response
        A fully-read response with the same status, headers, history and extensions.
    """
    return httpx.Response(
        status_code=response.status_code,
        headers=response.headers,
        content=bytes(body),
        request=request,
        extensions=response.extensions,
        history=response.history,
    )


class ResponseTooLargeError(httpx.RequestError):
    """Raised when a response body exceeds ``max_response_bytes``."""


class UnsafeRedirectError(httpx.RequestError):
    """Raised when a carrier redirects to a non-public host or downgrades to plain HTTP."""


_SENSITIVE_REDIRECT_HEADERS = ("authorization", "dhl-api-key", "17token", "x-api-key")
_TRANSITION_IPV6 = (
    ipaddress.ip_network("64:ff9b::/96"),  # NAT64 well-known prefix
    ipaddress.ip_network("64:ff9b:1::/48"),  # NAT64 local-use prefix
    ipaddress.ip_network("2002::/16"),  # 6to4
    ipaddress.ip_network("2001::/32"),  # Teredo
)


class _BlockedAddressError(Exception):
    """Raised internally when DNS resolves to a non-public IP address."""


def _is_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True when ``ip`` is globally routable (excluding multicast/reserved/mapped-private)."""
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return _is_public_ip(ip.ipv4_mapped)
        if any(ip in net for net in _TRANSITION_IPV6):
            return False
    return ip.is_global and not ip.is_multicast and not ip.is_unspecified and not ip.is_reserved


def _redirect_problem(source: httpx.URL, target: httpx.URL) -> str | None:
    """Return why following ``source`` -> ``target`` is unsafe, or ``None`` if it is fine."""
    if target.scheme not in ("http", "https"):
        return f"scheme {target.scheme!r}"
    if source.scheme == "https" and target.scheme != "https":
        return "HTTPS to HTTP downgrade"
    host = target.host.lower().rstrip(".")
    if host == "localhost" or host.endswith(".localhost"):
        return "loopback host"
    ip = _literal_ip(host)
    if ip is not None and not _is_public_ip(ip):
        return "non-public address"
    return None


_LOOSE_IPV4 = re.compile(r"^(0x[0-9a-f]+|[0-9]+)(\.(0x[0-9a-f]+|[0-9]+)){0,3}$")


def _literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse ``host`` as an IP literal, including the shorthand forms resolvers accept.

    ``127.1``, ``2130706433`` and ``0x7f.0.0.1`` all reach loopback through
    getaddrinfo but are rejected by ``ipaddress``; ``inet_aton`` reads them the
    way the resolver will.
    """
    cleaned = host.strip("[]").split("%", 1)[0]
    try:
        return ipaddress.ip_address(cleaned)
    except ValueError:
        pass
    if _LOOSE_IPV4.fullmatch(host):
        try:
            return ipaddress.IPv4Address(socket.inet_aton(host))
        except OSError:
            return None
    return None


def _origin(url: httpx.URL) -> tuple[str, str, int]:
    default_port = 443 if url.scheme == "https" else 80
    return (url.scheme, url.host.lower(), url.port or default_port)


async def _on_request(request: httpx.Request) -> None:
    """Strip sensitive auth/API-key headers if a redirect crossed origins."""
    origin = _origin(request.url)
    initial = request.extensions.get("_initial_origin")
    if initial is None:
        request.extensions = {**request.extensions, "_initial_origin": origin}
        return
    if origin != initial:
        for name in _SENSITIVE_REDIRECT_HEADERS:
            request.headers.pop(name, None)


async def _check_redirect(response: httpx.Response) -> None:
    """Response hook: refuse redirects that would reach internal services."""
    if not response.has_redirect_location:
        return
    try:
        target = response.request.url.join(response.headers["Location"])
    except httpx.InvalidURL as exc:
        raise UnsafeRedirectError(
            f"refusing malformed redirect ({exc})",
            request=response.request,
        ) from exc
    problem = _redirect_problem(response.request.url, target)
    if problem:
        raise UnsafeRedirectError(
            f"refusing redirect to {target.scheme}://{target.host} ({problem})",
            request=response.request,
        )


async def _resolve_public_ips(host: str, port: int) -> list[str]:
    """Resolve ``host`` once and ensure every returned address is globally routable."""
    literal = _literal_ip(host)
    if literal is not None:
        if not _is_public_ip(literal):
            raise _BlockedAddressError(f"refusing non-public address {host}")
        return [str(literal)]
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise httpcore.ConnectError(str(exc)) from exc
    ips: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        addr = str(sockaddr[0])
        ip = _literal_ip(addr)
        if ip is None or not _is_public_ip(ip):
            raise _BlockedAddressError(f"refusing non-public address for {host}")
        if addr not in ips:
            ips.append(addr)
    if not ips:
        raise httpcore.ConnectError(f"no addresses resolved for {host}")
    return ips


class _SafeAsyncNetworkBackend(httpcore.AsyncNetworkBackend):
    """Network backend that validates resolved IPs before opening TCP sockets."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend | None = None) -> None:
        self._inner = inner or httpcore.AsyncNetworkBackend()
        if type(self._inner) is httpcore.AsyncNetworkBackend:
            from httpcore._backends.auto import AutoBackend  # noqa: PLC0415

            self._inner = AutoBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109 — httpcore AsyncNetworkBackend API
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        ips = await _resolve_public_ips(host, port)
        last_exc: Exception | None = None
        for ip_addr in ips:
            try:
                return await self._inner.connect_tcp(
                    ip_addr,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_exc = exc
        assert last_exc is not None  # noqa: S101 — ips is non-empty
        raise last_exc

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109 — httpcore AsyncNetworkBackend API
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise _BlockedAddressError("refusing unix socket connection")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class _SafeAsyncTransport(httpx.AsyncHTTPTransport):
    """HTTP transport with DNS-rebinding/SSRF guard at socket connect time."""

    def __init__(self, *, limits: httpx.Limits) -> None:
        super().__init__(limits=limits)
        if isinstance(self._pool, httpcore.AsyncConnectionPool):
            self._pool = httpcore.AsyncConnectionPool(
                ssl_context=self._pool._ssl_context,
                max_connections=limits.max_connections,
                max_keepalive_connections=limits.max_keepalive_connections,
                keepalive_expiry=limits.keepalive_expiry,
                network_backend=_SafeAsyncNetworkBackend(),
            )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return await super().handle_async_request(request)
        except _BlockedAddressError as exc:
            raise UnsafeRedirectError(str(exc), request=request) from exc


def _decompress_bounded(
    decompressor: Any,
    chunk: bytes,
    body: bytearray,
    max_bytes: int,
    request: httpx.Request,
) -> bool:
    """Decompress ``chunk`` into ``body``; return True if zlib hit EOF."""
    buf = chunk
    while buf:
        remaining = max_bytes - len(body)
        piece = decompressor.decompress(buf, max_length=remaining + 1)
        body += piece
        if len(body) > max_bytes:
            raise ResponseTooLargeError(f"response exceeds {max_bytes} bytes", request=request)
        if decompressor.eof:
            return True
        buf = decompressor.unconsumed_tail
    return False


async def _read_zlib_capped(
    response: httpx.Response,
    max_bytes: int,
    *,
    wbits: int,
    allow_raw_deflate: bool = False,
) -> bytearray:
    """Stream raw bytes through a bounded zlib decoder to block zip-bomb amplification."""
    body = bytearray()
    dec = zlib.decompressobj(wbits)
    saw_data = False
    first_chunk = True
    try:
        async for chunk in response.aiter_raw():
            if not chunk:
                continue
            saw_data = True
            buf = chunk
            while buf:
                try:
                    hit_eof = _decompress_bounded(dec, buf, body, max_bytes, response.request)
                except zlib.error:
                    if first_chunk and allow_raw_deflate:
                        allow_raw_deflate = False
                        dec = zlib.decompressobj(-zlib.MAX_WBITS)
                        hit_eof = _decompress_bounded(dec, buf, body, max_bytes, response.request)
                    else:
                        raise
                first_chunk = False
                if hit_eof and dec.unused_data:
                    buf = dec.unused_data
                    dec = zlib.decompressobj(wbits)
                else:
                    buf = b""
        if saw_data:
            _flush_zlib(dec, body, max_bytes, response.request)
    except zlib.error as exc:
        raise httpx.DecodingError(str(exc), request=response.request) from exc
    return body


def _flush_zlib(dec: Any, body: bytearray, max_bytes: int, request: httpx.Request) -> None:
    flushed = dec.flush(max(1, max_bytes - len(body) + 1))
    body += flushed
    if len(body) > max_bytes:
        raise ResponseTooLargeError(f"response exceeds {max_bytes} bytes", request=request)
    if not dec.eof:
        raise httpx.DecodingError("incomplete compressed response", request=request)


def _parse_zlib_encoding(response: httpx.Response) -> tuple[int, bool] | None:
    """Return ``(wbits, allow_raw_deflate)`` for single gzip/deflate, None for identity, or fail."""
    tokens = [
        tok.strip().lower()
        for header in response.headers.get_list("content-encoding")
        for tok in header.split(",")
        if tok.strip() and tok.strip().lower() != "identity"
    ]
    if not tokens:
        return None
    if len(tokens) > 1:
        raise httpx.DecodingError(
            f"unsupported stacked Content-Encoding: {', '.join(tokens)}",
            request=response.request,
        )
    enc = tokens[0]
    if enc in ("gzip", "x-gzip"):
        return (zlib.MAX_WBITS | 16, False)
    if enc == "deflate":
        return (zlib.MAX_WBITS, True)
    raise httpx.DecodingError(f"unsupported Content-Encoding: {enc!r}", request=response.request)


def default_user_agents() -> list[str]:
    """Return the default User-Agent rotation pool."""
    return list(_DEFAULT_USER_AGENTS)


class HttpClient:
    """
    Async HTTP client wrapping httpx.AsyncClient with:
    - UA rotation per-request
    - Configurable timeout
    - Default headers for common scrape scenarios
    - Redirects followed only to public hosts, never from HTTPS to HTTP
    - Retry with jittered back-off on network transients, 408/429/5xx and
      ``Retry-After`` (``retry_profile=None`` disables it)

    Used by tracker plugins.
    """

    def __init__(
        self,
        *,
        timeout: float = 30.0,
        user_agents: list[str] | None = None,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        retry_profile: RetryProfileConfig | None = RetryProfile.HTTP_DEFAULT,
    ) -> None:
        self._user_agents = user_agents or default_user_agents()
        self._timeout = timeout
        self._max_bytes = max_response_bytes
        self._retry_profile = retry_profile
        limits = httpx.Limits(max_connections=10, max_keepalive_connections=5)
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=min(10.0, timeout)),
            limits=limits,
            transport=_SafeAsyncTransport(limits=limits),
            follow_redirects=True,
            event_hooks={"request": [_on_request], "response": [_check_redirect]},
        )

    def _pick_ua(self) -> str:
        return random.choice(self._user_agents)  # noqa: S311 (not crypto)

    def _default_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "User-Agent": self._pick_ua(),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
        }
        if extra:
            headers.update(extra)
        return headers

    async def get(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return await self._send(
            lambda: self._send_capped(
                self._client.build_request(
                    "GET", url, params=params, headers=self._default_headers(headers)
                )
            )
        )

    async def post(
        self,
        url: str,
        *,
        data: Any = None,
        json: Any = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        return await self._send(
            lambda: self._send_capped(
                self._client.build_request(
                    "POST", url, data=data, json=json, headers=self._default_headers(headers)
                )
            )
        )

    async def _read_body_capped(self, response: httpx.Response) -> bytearray:
        declared = response.headers.get("Content-Length")
        if declared and declared.isdigit() and int(declared) > self._max_bytes:
            raise ResponseTooLargeError(
                f"response declares {declared} bytes", request=response.request
            )
        zlib_spec = _parse_zlib_encoding(response)
        if zlib_spec is not None:
            wbits, allow_raw = zlib_spec
            return await _read_zlib_capped(
                response, self._max_bytes, wbits=wbits, allow_raw_deflate=allow_raw
            )
        body = bytearray()
        async for chunk in response.aiter_raw():
            body += chunk
            if len(body) > self._max_bytes:
                raise ResponseTooLargeError(
                    f"response exceeds {self._max_bytes} bytes", request=response.request
                )
        return body

    async def _send_capped(self, request: httpx.Request) -> httpx.Response:
        """Send ``request`` and buffer at most ``max_response_bytes`` of the body."""
        try:
            async with asyncio.timeout(self._timeout):
                response = await self._client.send(request, stream=True)
                try:
                    body = await self._read_body_capped(response)
                finally:
                    await response.aclose()
        except TimeoutError as exc:
            raise httpx.ReadTimeout("response timed out", request=request) from exc
        return _buffered_response(response, body, response.request)

    async def _send(self, send: Callable[[], Awaitable[httpx.Response]]) -> httpx.Response:
        if self._retry_profile is None:
            return await send()
        return await send_with_retry(send, self._retry_profile)

    async def close(self) -> None:
        await self._client.aclose()
