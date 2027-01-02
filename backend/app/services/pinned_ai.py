import asyncio
import ssl
from collections.abc import AsyncIterator, Mapping
from contextlib import AsyncExitStack
from typing import Any, Literal, Self
from urllib.parse import urlsplit

import httpx

from app.services.public_download import resolve_addresses

MAX_ADDRESS_LENGTH = 2048
MAX_REPLY_BYTES = 8 * 1024 * 1024
CONNECT_TIMEOUT = 3


class InvalidAddress(ValueError):
    code: Literal["invalid_address"] = "invalid_address"


class AddressNotAllowed(ValueError):
    code: Literal["address_not_allowed"] = "address_not_allowed"

    def __init__(self, message: str, *, host: str | None = None):
        super().__init__(message)
        self.host = host


class InvalidPinnedReply(httpx.RequestError):
    pass


def normalize_address(
    value: str, *, allow_http: bool = False, preserve_path: bool = False
) -> httpx.URL:
    value = value.strip()
    if len(value) > MAX_ADDRESS_LENGTH or any(
        char in "?#\\\x7f" or char.isspace() or ord(char) < 32 for char in value
    ):
        raise InvalidAddress("Invalid address")
    try:
        split = urlsplit(value)
        url = httpx.URL(value)
        if (
            split.scheme not in ("http", "https")
            or not split.hostname
            or not url.host
            or "@" in split.netloc
            or "%" in url.host
            or split.port == 0
        ):
            raise InvalidAddress("Invalid address")
    except (ValueError, httpx.InvalidURL) as error:
        raise InvalidAddress("Invalid address") from error
    if url.scheme == "http" and not allow_http:
        raise AddressNotAllowed("address_not_allowed")
    if preserve_path:
        return url
    return url.copy_with(raw_path=url.raw_path.rstrip(b"/") or b"/")


def origin(url: httpx.URL) -> tuple[str, bytes]:
    return url.scheme, url.netloc


def checked_address(
    value: str, allowed_addresses: str, *, preserve_path: bool = False
) -> tuple[httpx.URL, bool]:
    url = normalize_address(value, allow_http=True, preserve_path=preserve_path)
    for allowed in allowed_addresses.split(","):
        if not allowed.strip():
            continue
        try:
            entry = normalize_address(allowed, allow_http=True)
        except InvalidAddress:
            continue
        if entry.raw_path == b"/" and origin(url) == origin(entry):
            return url, True
    if url.scheme == "http":
        raise AddressNotAllowed("address_not_allowed", host=url.host)
    return url, False


def models_url(url: httpx.URL) -> httpx.URL:
    return url.copy_with(raw_path=url.raw_path.rstrip(b"/") + b"/models")


def tags_url(url: httpx.URL) -> httpx.URL | None:
    path = url.raw_path.rstrip(b"/")
    if path.endswith(b"/v1"):
        return url.copy_with(raw_path=path.removesuffix(b"/v1") + b"/api/tags")
    return None


class PinnedClient:
    """An HTTP client scoped to one checked origin."""

    @classmethod
    async def connect(
        cls,
        url: httpx.URL,
        *,
        private: bool,
        timeout: float,
        verify: bool | ssl.SSLContext = True,
    ) -> Self:
        addresses = await resolve_checked_addresses(url, private=private, timeout=timeout)
        return cls(url, addresses, timeout=timeout, verify=verify)

    def __init__(
        self, url: httpx.URL, addresses: list[str], *, timeout: float, verify: bool | ssl.SSLContext
    ):
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=min(CONNECT_TIMEOUT, timeout)),
            trust_env=False,
            follow_redirects=False,
            verify=verify,
        )
        self._origin = url
        self._addresses = addresses
        self._deadline = timeout

    async def __aenter__(self) -> Self:
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc) -> None:
        await self._client.__aexit__(*exc)

    async def get(
        self,
        url: httpx.URL | str,
        *,
        headers: Mapping[str, str] | None = None,
        read_error_body: bool = True,
    ) -> httpx.Response:
        response, _ = await self._request(
            "GET", url, headers=headers, read_error_body=read_error_body
        )
        return response

    async def probe_models(
        self,
        url: httpx.URL,
        *,
        headers: Mapping[str, str] | None = None,
        address_ip: str | None = None,
    ) -> tuple[httpx.Response, str]:
        return await self._request(
            "GET", url, headers=headers, address_ip=address_ip, read_error_body=False
        )

    async def post(
        self,
        url: httpx.URL | str,
        *,
        headers: Mapping[str, str] | None = None,
        json: dict[str, Any] | None = None,
        content: str | bytes | None = None,
        read_body: bool = True,
        max_reply_bytes: int = MAX_REPLY_BYTES,
        request_timeout: float | None = None,
        body_written: asyncio.Event | None = None,
    ) -> httpx.Response:
        outgoing: str | bytes | AsyncIterator[bytes] | None = content
        if body_written is not None:
            if not isinstance(content, bytes) or json is not None:
                raise ValueError("Tracking the upload requires a byte body")
            headers = httpx.Headers(headers)
            headers["Content-Length"] = str(len(content))
            outgoing = _tracked_body(content, body_written)
        response, _ = await self._request(
            "POST",
            url,
            headers=headers,
            json=json,
            content=outgoing,
            read_body=read_body,
            max_reply_bytes=max_reply_bytes,
            request_timeout=request_timeout,
        )
        return response

    async def delete(self, url: httpx.URL, *, headers: Mapping[str, str]) -> httpx.Response:
        response, _ = await self._request("DELETE", url, headers=headers)
        return response

    async def _request(
        self,
        method: str,
        url: httpx.URL | str,
        *,
        headers: Mapping[str, str] | None = None,
        json: dict[str, Any] | None = None,
        content: str | bytes | AsyncIterator[bytes] | None = None,
        address_ip: str | None = None,
        read_body: bool = True,
        read_error_body: bool = True,
        max_reply_bytes: int = MAX_REPLY_BYTES,
        request_timeout: float | None = None,
    ) -> tuple[httpx.Response, str]:
        url = httpx.URL(url)
        if origin(url) != origin(self._origin):
            raise AddressNotAllowed("address_not_allowed")
        addresses = self._addresses
        if address_ip is not None:
            if address_ip not in addresses:
                raise AddressNotAllowed("address_not_allowed")
            addresses = [address_ip]
        request_headers = httpx.Headers(headers)
        request_headers["Host"] = self._origin.netloc.decode("ascii")
        request_headers["Accept-Encoding"] = "identity"
        extensions = {"sni_hostname": self._origin.raw_host.decode("ascii")}
        timeout = self._deadline if request_timeout is None else request_timeout
        timeouts = (
            {}
            if request_timeout is None
            else {
                "timeout": httpx.Timeout(
                    timeout, connect=min(CONNECT_TIMEOUT, self._deadline, timeout)
                )
            }
        )
        try:
            async with asyncio.timeout(timeout):
                for ip in addresses:
                    async with AsyncExitStack() as stack:
                        try:
                            response = await stack.enter_async_context(
                                self._client.stream(
                                    method,
                                    url.copy_with(host=ip),
                                    headers=request_headers,
                                    extensions=extensions,
                                    json=json,
                                    content=content,
                                    **timeouts,
                                )
                            )
                        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
                            last_error = error
                            continue
                        body = bytearray()
                        if (
                            read_body
                            and not response.is_redirect
                            and (response.is_success or read_error_body)
                        ):
                            encoding = response.headers.get("Content-Encoding", "identity").strip()
                            if encoding.lower() != "identity":
                                raise InvalidPinnedReply("Unsupported reply encoding")
                            async for chunk in response.aiter_raw():
                                if len(body) + len(chunk) > max_reply_bytes:
                                    raise InvalidPinnedReply("Reply is too large")
                                body.extend(chunk)
                        response.request.url = url
                        reply = httpx.Response(
                            response.status_code,
                            headers=[
                                (name, value)
                                for name, value in response.headers.raw
                                if name.lower() not in {b"content-encoding", b"content-length"}
                            ],
                            content=bytes(body),
                            request=response.request,
                        )
                        return reply, ip
        except TimeoutError as error:
            raise httpx.ReadTimeout("Request timed out") from error
        raise last_error


async def _tracked_body(body: bytes, written: asyncio.Event) -> AsyncIterator[bytes]:
    yield body
    # The transport requests the next chunk after writing the previous one.
    written.set()


async def resolve_checked_addresses(url: httpx.URL, *, private: bool, timeout: float) -> list[str]:
    try:
        async with asyncio.timeout(timeout):
            return await resolve_addresses(url, public_only=not private)
    except ValueError as error:
        raise AddressNotAllowed("address_not_allowed") from error
    except TimeoutError as error:
        raise httpx.ConnectTimeout("Address lookup timed out") from error
    except OSError as error:
        raise httpx.ConnectError("Address lookup failed") from error
