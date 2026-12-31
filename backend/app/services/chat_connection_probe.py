import asyncio
import json
import ssl
from collections.abc import Awaitable, Callable
from typing import Literal, NamedTuple
from uuid import UUID

import httpx

from app.config import Settings
from app.models.chat_connection import ChatConnectionKind
from app.services.chat_secrets import KeyUnavailable
from app.services.pinned_ai import MAX_ADDRESS_LENGTH as MAX_ADDRESS_LENGTH
from app.services.pinned_ai import InvalidAIReply, PinnedAIClient, models_url
from app.services.pinned_ai import normalize_address as normalize_address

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
            verify = True
            if private and settings.chat_harborwall_ca_file:
                verify = ssl.create_default_context(cafile=settings.chat_harborwall_ca_file)
            target = models_url(url)
            async with await PinnedAIClient.connect(
                url, private=private, timeout=8, verify=verify
            ) as client:
                response = await client.request("GET", target, read_error_body=False)
                if 400 <= response.status_code < 500:
                    if key is None:
                        if response.status_code in AUTH_REQUIRED:
                            return ProbeResult(unavailable or "no_key")
                        return ProbeResult("connection_failed")
                    await check_revision()
                    response = await client.request(
                        "GET",
                        target,
                        headers={"Authorization": f"Bearer {key}"},
                        address_ip=response.request.url.host,
                        read_error_body=False,
                    )
                    if response.status_code in AUTH_REQUIRED:
                        return ProbeResult("key_rejected")
                    success = "key_works"
                else:
                    success = "address_works_key_not_checked"
                if not response.is_success:
                    return ProbeResult("connection_failed")
                models = read_models(response)
                if models is None:
                    return ProbeResult("invalid_models")
                return ProbeResult(success, model not in models)
    except ValueError:
        return ProbeResult("address_not_allowed")
    except InvalidAIReply:
        return ProbeResult("invalid_models")
    except (TimeoutError, httpx.TimeoutException):
        return ProbeResult("timeout")
    except (httpx.HTTPError, httpx.InvalidURL, OSError):
        return ProbeResult("connection_failed")


def read_models(response: httpx.Response) -> set[str] | None:
    try:
        models = json.loads(response.content)["data"]
        if isinstance(models, list) and all(
            isinstance(entry, dict) and isinstance(entry.get("id"), str) for entry in models
        ):
            return {entry["id"] for entry in models}
    except (ValueError, KeyError, TypeError, RecursionError):
        pass
    return None
