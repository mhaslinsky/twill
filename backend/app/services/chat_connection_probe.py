import asyncio
import json
import ssl
from collections.abc import Awaitable, Callable
from typing import Literal, NamedTuple
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from app.config import Settings
from app.models.chat_connection import ChatConnectionKind
from app.services.chat_secrets import KeyUnavailable
from app.services.public_download import resolve_addresses

MAX_ADDRESS_LENGTH = 2048
MAX_MODELS_BYTES = 8 * 1024 * 1024
AUTH_REQUIRED = {401, 403}
ProbeStatus = (
    Literal[
        "address_works_key_not_checked",
        "key_works",
        "key_rejected",
        "address_not_allowed",
        "connection_failed",
        "invalid_models",
        "timeout",
    ]
    | KeyUnavailable
)


class ProbeResult(NamedTuple):
    status: ProbeStatus
    model_missing: bool | None = None


def normalize_address(value: str, *, allow_http: bool = False) -> httpx.URL:
    value = value.strip()
    if len(value) > MAX_ADDRESS_LENGTH or any(char in value for char in "?#\\"):
        raise ValueError("Invalid address")
    split = urlsplit(value)
    url = httpx.URL(value)
    schemes = ("http", "https") if allow_http else ("https",)
    if (
        url.scheme not in schemes
        or not url.host
        or "@" in split.netloc
        or "%" in url.host
        or split.port == 0
        or any(char.isspace() or ord(char) < 32 for char in value)
    ):
        raise ValueError("Invalid address")
    path = url.raw_path.rstrip(b"/") or b"/"
    return url.copy_with(raw_path=path)


def harborwall_owner(settings: Settings, user_id: UUID) -> bool:
    return settings.chat_harborwall_owner_id.strip().lower() == str(user_id)


async def probe_connection(
    settings: Settings,
    user_id: UUID,
    kind: ChatConnectionKind,
    address: str,
    model: str,
    key: str | None,
    unavailable: KeyUnavailable | None,
    check_revision: Callable[[], Awaitable[None]],
) -> ProbeResult:
    private = kind == "harborwall"
    try:
        url = normalize_address(address, allow_http=private)
        if private:
            origin = normalize_address(settings.chat_harborwall_origin, allow_http=True)
            if (
                not harborwall_owner(settings, user_id)
                or origin.raw_path != b"/"
                or (url.scheme, url.netloc) != (origin.scheme, origin.netloc)
            ):
                return ProbeResult("address_not_allowed")
        async with asyncio.timeout(8):
            addresses = await resolve_addresses(url, public_only=not private)
            verify = True
            if private and settings.chat_harborwall_ca_file:
                verify = ssl.create_default_context(cafile=settings.chat_harborwall_ca_file)
            target = url.copy_with(raw_path=url.raw_path.rstrip(b"/") + b"/models")
            async with httpx.AsyncClient(
                timeout=3, trust_env=False, follow_redirects=False, verify=verify
            ) as client:
                for address_ip in addresses:
                    pinned = target.copy_with(host=address_ip)
                    headers = {"Host": url.netloc.decode("ascii"), "Accept-Encoding": "identity"}
                    try:
                        status, models = await fetch_models(client, pinned, url, headers)
                    except (httpx.ConnectError, httpx.ConnectTimeout):
                        continue
                    if 400 <= status < 500:
                        if key is None:
                            if status in AUTH_REQUIRED:
                                return ProbeResult(unavailable or "no_key")
                            return ProbeResult("connection_failed")
                        await check_revision()
                        headers["Authorization"] = f"Bearer {key}"
                        status, models = await fetch_models(client, pinned, url, headers)
                        if status in AUTH_REQUIRED:
                            return ProbeResult("key_rejected")
                        success = "key_works"
                    else:
                        success = "address_works_key_not_checked"
                    if 200 <= status < 300:
                        if models is None:
                            return ProbeResult("invalid_models")
                        return ProbeResult(success, model not in models)
                    return ProbeResult("connection_failed")
    except ValueError:
        return ProbeResult("address_not_allowed")
    except (TimeoutError, httpx.TimeoutException):
        return ProbeResult("timeout")
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        return ProbeResult("connection_failed")
    return ProbeResult("connection_failed")


async def fetch_models(
    client: httpx.AsyncClient, target: httpx.URL, origin: httpx.URL, headers: dict[str, str]
) -> tuple[int, set[str] | None]:
    async with client.stream(
        "GET", target, headers=headers, extensions={"sni_hostname": origin.raw_host.decode("ascii")}
    ) as response:
        if not response.is_success:
            return response.status_code, None
        body = bytearray()
        async for chunk in response.aiter_raw():
            if len(body) + len(chunk) > MAX_MODELS_BYTES:
                return response.status_code, None
            body.extend(chunk)
        try:
            models = json.loads(body)["data"]
            if isinstance(models, list) and all(
                isinstance(entry, dict) and isinstance(entry.get("id"), str) for entry in models
            ):
                return response.status_code, {entry["id"] for entry in models}
        except (ValueError, KeyError, TypeError, RecursionError):
            pass
        return response.status_code, None
