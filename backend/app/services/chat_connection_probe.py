import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Literal, NamedTuple
from uuid import UUID

import httpx

from app.config import Settings
from app.models.chat_connection import ChatConnectionKind
from app.services.chat_connection import ProviderError
from app.services.chat_secrets import KeyUnavailable
from app.services.harborwall_connection import (
    HarborwallAPI,
    definition_version,
    harborwall_client,
    harborwall_headers,
    harborwall_origin,
    harborwall_owner,
)
from app.services.harborwall_definition import shipped_definition
from app.services.pinned_ai import MAX_ADDRESS_LENGTH as MAX_ADDRESS_LENGTH
from app.services.pinned_ai import InvalidPinnedReply, PinnedClient, models_url, origin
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
        "setup_missing",
        "setup_outdated",
    ]
    | KeyUnavailable
)


class ProbeResult(NamedTuple):
    status: ProbeStatus
    model_missing: bool | None = None


async def probe_harborwall(
    settings: Settings,
    user_id: UUID,
    address: str,
    model: str,
    key: str | None,
    unavailable: KeyUnavailable | None,
    check_revision: Callable[[], Awaitable[None]],
) -> ProbeResult:
    base = harborwall_origin(settings)
    if not harborwall_owner(settings, user_id) or origin(
        normalize_address(address, allow_http=True)
    ) != origin(base):
        return ProbeResult("address_not_allowed")
    if key is None:
        return ProbeResult(unavailable or "no_key")
    async with await harborwall_client(settings, base) as client:
        await check_revision()
        api = HarborwallAPI(base, client, harborwall_headers(settings, user_id, key), model, "")
        try:
            remote = await api.capabilities()
        except ProviderError as error:
            match error.code:
                case "key_refused":
                    return ProbeResult("key_rejected")
                case "setup_missing":
                    return ProbeResult("setup_missing")
                case _:
                    return ProbeResult("connection_failed")
    local = shipped_definition()
    remote_hash = remote.get("sourceHash")
    outdated = (
        remote_hash != local["sourceHash"]
        if remote_hash is not None
        else definition_version(remote) < local["definitionVersion"]
    )
    return ProbeResult("setup_outdated" if outdated else "key_works")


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
    try:
        async with asyncio.timeout(8):
            if kind == "harborwall":
                return await probe_harborwall(
                    settings, user_id, address, model, key, unavailable, check_revision
                )
            url = normalize_address(address)
            target = models_url(url)
            async with await PinnedClient.connect(url, private=False, timeout=8) as client:
                response, address_ip = await client.probe_models(target)
                if 400 <= response.status_code < 500:
                    if key is None:
                        if response.status_code in AUTH_REQUIRED:
                            return ProbeResult(unavailable or "no_key")
                        return ProbeResult("connection_failed")
                    await check_revision()
                    response, _ = await client.probe_models(
                        target,
                        headers={"Authorization": f"Bearer {key}"},
                        address_ip=address_ip,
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
    except InvalidPinnedReply:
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
