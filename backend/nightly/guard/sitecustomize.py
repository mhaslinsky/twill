import os
import socket

allowed_ports = {int(port) for port in os.environ["NIGHTLY_ALLOWED_PORTS"].split(",")}
original_connect = socket.socket.connect
original_connect_ex = socket.socket.connect_ex
original_resolve = socket.getaddrinfo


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
    if host not in ("127.0.0.1", b"127.0.0.1", None):
        reject((host, port))
    return original_resolve(host, port, *args, **kwargs)


socket.socket.connect = connect
socket.socket.connect_ex = connect_ex
socket.getaddrinfo = resolve
