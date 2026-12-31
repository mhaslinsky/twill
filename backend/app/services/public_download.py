import asyncio
import ipaddress
import socket

import httpx
from fastapi import HTTPException


async def resolve_addresses(url: httpx.URL, *, public_only: bool = True) -> list[str]:
    port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)
    records = await asyncio.get_running_loop().getaddrinfo(
        url.raw_host.decode("ascii"), port, type=socket.SOCK_STREAM
    )
    addresses = list(dict.fromkeys(record[4][0] for record in records))
    for address in addresses:
        ip = ipaddress.ip_address(address)
        checked = (ip.ipv4_mapped or ip) if isinstance(ip, ipaddress.IPv6Address) else ip
        site_local = isinstance(checked, ipaddress.IPv6Address) and checked.is_site_local
        if public_only and (
            not checked.is_global or checked.is_multicast or checked.is_reserved or site_local
        ):
            raise ValueError("Use a public URL")
    if not addresses:
        raise ValueError("No addresses found")
    return addresses


async def download_public(
    url: str,
    *,
    content_types: set[str],
    limit: int,
    deadline: float,
    timeout: float,
    size_error: str,
    allow_redirects: bool = True,
) -> tuple[bytes, str, str]:
    async with asyncio.timeout(deadline):
        parsed = httpx.URL(url)
        async with httpx.AsyncClient(
            timeout=timeout, trust_env=False, follow_redirects=False
        ) as client:
            for _hop in range(5):
                if parsed.scheme not in ("http", "https") or not parsed.host or parsed.userinfo:
                    raise ValueError("Use a public HTTP or HTTPS URL")
                addresses = await resolve_addresses(parsed)
                # Pin the checked address so DNS cannot redirect the connection to a private host.
                target = parsed.copy_with(host=addresses[0])
                async with client.stream(
                    "GET",
                    target,
                    headers={"Host": parsed.netloc.decode()},
                    extensions={"sni_hostname": parsed.host},
                ) as response:
                    if response.is_redirect:
                        if not allow_redirects:
                            raise ValueError("Redirects not allowed")
                        parsed = parsed.join(response.headers["location"])
                        continue
                    response.raise_for_status()
                    content_type = response.headers.get("content-type", "").split(";")[0].lower()
                    if content_type not in content_types:
                        raise ValueError("Unsupported content type")
                    content = bytearray()
                    async for chunk in response.aiter_bytes(64 * 1024):
                        content.extend(chunk)
                        if len(content) > limit:
                            raise HTTPException(413, size_error)
                    return bytes(content), content_type, str(parsed)
            raise ValueError("Too many redirects")
