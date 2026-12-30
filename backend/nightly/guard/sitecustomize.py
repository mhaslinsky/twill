import os
import socket

import httpx

allowed_ports = {int(port) for port in os.environ["NIGHTLY_ALLOWED_PORTS"].split(",")}
ai_port = int(os.environ["NIGHTLY_AI_PORT"])
shop_address = "8.8.8.8"
original_connect = socket.socket.connect
original_connect_ex = socket.socket.connect_ex
original_resolve = socket.getaddrinfo
original_send = httpx.Client._send_single_request
original_async_send = httpx.AsyncClient._send_single_request


def reject(address):
    with open(os.environ["NIGHTLY_BLOCKED_CONNECTIONS"], "a", encoding="utf-8") as record:
        record.write(f"Blocked network destination: {address!r}\n")
    raise OSError("Nightly run blocked an outgoing network connection")


def check_address(address):
    if not isinstance(address, tuple) or len(address) < 2:
        reject(address)
    if address[0] != "127.0.0.1" or address[1] not in allowed_ports:
        reject(address)


def connect(sock, address):
    check_address(address)
    return original_connect(sock, address)


def connect_ex(sock, address):
    check_address(address)
    return original_connect_ex(sock, address)


def resolve(host, port, *args, **kwargs):
    if host in ("shop.nightly.test", b"shop.nightly.test") and port == ai_port:
        entries = original_resolve("127.0.0.1", port, *args, **kwargs)
        return [(*entry[:4], (shop_address, *entry[4][1:])) for entry in entries]
    if host not in ("127.0.0.1", b"127.0.0.1", None):
        reject((host, port))
    return original_resolve(host, port, *args, **kwargs)


def check_http(request):
    url = request.url
    if url.scheme != "http" or url.host != "127.0.0.1" or url.port != ai_port:
        reject((url.host, url.port))


def route_place_search(request):
    url = request.url
    if (url.host, url.path) == ("nominatim.openstreetmap.org", "/search"):
        request.url = url.copy_with(scheme="http", host="127.0.0.1", port=ai_port)


def send(client, request, *args, **kwargs):
    route_place_search(request)
    check_http(request)
    return original_send(client, request, *args, **kwargs)


async def async_send(client, request, *args, **kwargs):
    route_place_search(request)
    if request.url.host == "openrouter.ai" and request.url.path == "/api/v1/systemone":
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=ai_port)
    if request.url.host == shop_address and request.url.port == ai_port:
        request.url = request.url.copy_with(host="127.0.0.1")
    if request.url.host in {"nightly.invalid", "exp.host", "generativelanguage.googleapis.com"}:
        request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=ai_port)
    check_http(request)
    return await original_async_send(client, request, *args, **kwargs)


socket.socket.connect = connect
socket.socket.connect_ex = connect_ex
socket.getaddrinfo = resolve
httpx.Client._send_single_request = send
httpx.AsyncClient._send_single_request = async_send
