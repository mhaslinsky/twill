import asyncio
import json
import socket
import ssl
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from cryptography import x509
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import URL, ASGITransport, AsyncClient

from app.api.chats import CHATS_PATH
from app.config import get_settings
from app.main import app
from app.models import ChatConnection
from app.services.public_download import resolve_addresses

PATH = "/api/v1/users/me/chat-connections"
OWN = PATH + "/own_key"
HARBOR = PATH + "/harborwall"
HOST = "models.test"
pytestmark = pytest.mark.asyncio


@pytest.fixture
def settings(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "chat_enabled", True)
    monkeypatch.setattr(settings, "chat_secrets_key", Fernet.generate_key().decode())
    return settings


@pytest.fixture
async def session_client(auth_headers):
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers=auth_headers,
    ) as client:
        yield client


async def test_feature_and_session_gate(session_client, settings, monkeypatch):
    chats = "/api/v1" + CHATS_PATH
    features = "/api/v1/health/features"
    monkeypatch.setattr(settings, "chat_enabled", False)
    for path in (PATH, chats, f"{chats}/invalid-id/messages"):
        disabled = await session_client.get(path)
        assert (disabled.status_code, disabled.headers["Cache-Control"]) == (404, "no-store")
    assert (await session_client.get(features)).json()["chat"] is False
    monkeypatch.setattr(settings, "chat_enabled", True)
    assert (await session_client.get(features)).json()["chat"] is True
    for path in (PATH, chats):
        signed_out = await session_client.get(path, headers={"Authorization": ""})
        assert (signed_out.status_code, signed_out.headers["Cache-Control"]) == (401, "no-store")
    minted = await session_client.post("/api/v1/users/me/access-tokens", json={"name": "test"})
    authorization = f"Bearer {minted.json()['token']}"
    denied = await session_client.get(PATH, headers={"Authorization": authorization})
    assert (denied.status_code, denied.headers["Cache-Control"]) == (403, "no-store")
    statuses = [(await session_client.post(f"{OWN}/test")).status_code for _request in range(7)]
    assert statuses == [404] * 6 + [429]


async def test_saved_key_lifecycle(session_client, db_session, test_user, settings, monkeypatch):
    key = Fernet.generate_key().decode()
    input_data = {"address": "HTTPS://MODELS.TEST:443/v1/", "model": "chosen"}
    for address in (
        "http://models.test",
        "https://user@models.test",
        "https://models.test?",
        "https://models.test#",
        "https://models.test:65536",
    ):
        assert (
            await session_client.put(OWN, json={**input_data, "address": address})
        ).status_code == 422
    for invalid_key in ("", "two words", "mé", "line\nbreak"):
        response = await session_client.put(OWN, json={**input_data, "key": invalid_key})
        assert response.status_code == 422
    original = settings.chat_secrets_key
    for configuration in ("", "invalid"):
        monkeypatch.setattr(settings, "chat_secrets_key", configuration)
        assert (await session_client.put(OWN, json=input_data)).status_code == 503
    monkeypatch.setattr(settings, "chat_secrets_key", original)
    created = await session_client.put(OWN, json={**input_data, "key": f" {key} "})
    assert created.status_code == 200
    assert created.json()["address"] == "https://models.test/v1"
    row = await db_session.get(ChatConnection, (test_user.id, "own_key"))
    exposed = key in created.text or key in row.encrypted_key
    assert not exposed

    rotated = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "chat_secrets_key", f"{rotated},{original}")
    same = await session_client.put(OWN, json={**input_data, "address": "https://models.test/v1"})
    assert same.json()["key_status"] == "saved"
    row.address = "https://models.test/tampered"
    await db_session.commit()
    read = await session_client.get(PATH)
    assert read.json()[0]["key_status"] == "enter_key_again"
    changed = await session_client.put(
        OWN, json={**input_data, "address": "https://models.test/v2"}
    )
    assert changed.json()["key_status"] == "no_key"
    resaved = await session_client.put(OWN, json={**input_data, "key": key})
    monkeypatch.setattr(settings, "chat_secrets_key", rotated)
    assert resaved.status_code == 200
    assert (await session_client.get(PATH)).json()[0]["key_status"] == "saved"
    assert (await session_client.delete(f"{OWN}/key")).status_code == 204
    listed = (await session_client.get(PATH)).json()
    assert (listed[0]["model"], listed[0]["key_status"]) == ("chosen", "no_key")
    assert (await session_client.delete(OWN)).status_code == 204
    assert (await session_client.get(PATH)).json() == []


def use_dns(monkeypatch, addresses):
    loop = asyncio.get_running_loop()
    resolve = loop.getaddrinfo

    async def local_dns(host, port, **kwargs):
        if host != HOST:
            return await resolve(host, port, **kwargs)
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, port))
            for address in addresses
        ]

    monkeypatch.setattr(loop, "getaddrinfo", local_dns)


def tls_server(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, HOST)])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / "test-ca.pem", tmp_path / "test-key.pem"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return context, str(cert_path)


@pytest.mark.parametrize("challenge", [b"401 Unauthorized", b"404 Not Found"])
async def test_probe_tls_challenge_redirect_and_edit(
    session_client,
    db_session,
    test_user,
    settings,
    monkeypatch,
    tmp_path,
    challenge,
):
    context, ca_file = tls_server(tmp_path)
    sni_names = []
    context.set_servername_callback(lambda _socket, name, _context: sni_names.append(name))
    use_dns(monkeypatch, ["127.0.0.2", "127.0.0.1"])
    requests = []
    mode = "public"
    reached, release = asyncio.Event(), asyncio.Event()
    key = Fernet.generate_key().decode()

    async def peer(reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            request_line, *header_lines = request.split(b"\r\n")
            headers = {
                name.lower(): value.strip()
                for name, _, value in (line.partition(b":") for line in header_lines if line)
            }
            authorized = headers.get(b"authorization") == f"Bearer {key}".encode()
            requests.append((request_line, headers.get(b"host"), authorized))
            status, headers, body = b"200 OK", b"", json.dumps({"data": [{"id": "shown"}]}).encode()
            if mode == "redirect":
                status, headers, body = b"302 Found", b"Location: /other\r\n", b""
            if mode in {"challenge", "wait"} and not authorized:
                status, body = challenge, b""
            if mode == "wait" and not authorized:
                reached.set()
                await release.wait()
            writer.write(
                b"HTTP/1.1 "
                + status
                + b"\r\nConnection: close\r\n"
                + headers
                + f"Content-Length: {len(body)}\r\n\r\n".encode()
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with await asyncio.start_server(peer, "127.0.0.1", 0, ssl=context) as server:
        port = server.sockets[0].getsockname()[1]
        origin = f"https://{HOST}:{port}"
        address = f"{origin}/v1"
        monkeypatch.setattr(settings, "chat_harborwall_origin", origin)
        monkeypatch.setattr(settings, "chat_harborwall_ca_file", ca_file)
        encrypted = (
            Fernet(settings.chat_secrets_key)
            .encrypt(json.dumps([str(test_user.id), "harborwall", address, key]).encode())
            .decode()
        )
        db_session.add(
            ChatConnection(
                user_id=test_user.id,
                kind="harborwall",
                address=address,
                model="absent",
                encrypted_key=encrypted,
                revision=uuid4(),
            )
        )
        await db_session.commit()
        assert (await session_client.post(f"{HARBOR}/test")).status_code == 404
        monkeypatch.setattr(settings, "chat_harborwall_owner_id", str(test_user.id))
        test_path = f"{HARBOR}/test"
        monkeypatch.setattr(settings, "chat_harborwall_origin", f"http://{HOST}:{port}")
        assert (await session_client.post(test_path)).json()["test_status"] == "address_not_allowed"
        monkeypatch.setattr(settings, "chat_harborwall_origin", origin)
        public = (await session_client.post(test_path)).json()
        assert (public["test_status"], public["model_missing"]) == (
            "address_works_key_not_checked",
            True,
        )
        mode = "challenge"
        assert (await session_client.post(test_path)).json()["test_status"] == "key_works"
        mode = "redirect"
        assert (await session_client.post(test_path)).json()["test_status"] == "connection_failed"
        assert requests == [
            (b"GET /v1/models HTTP/1.1", f"{HOST}:{port}".encode(), sent)
            for sent in (False, False, True, False)
        ]
        assert sni_names == [HOST] * 4

        mode = "wait"
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(session_client.post(test_path))
            await reached.wait()
            try:
                assert (await session_client.delete(f"{HARBOR}/key")).status_code == 204
            finally:
                release.set()
        assert pending.result().status_code == 409
        assert pending.result().json()["detail"] == "connection_changed"
        assert [sent for _, _, sent in requests[4:]] == [False]
        assert (await session_client.get(PATH)).json()[0]["test_status"] is None


async def test_own_key_refuses_mixed_dns(session_client, settings, monkeypatch):
    use_dns(monkeypatch, ["93.184.215.14", "127.0.0.1"])
    with pytest.raises(ValueError):
        await resolve_addresses(URL(f"https://{HOST}"))
    use_dns(monkeypatch, ["127.0.0.1", "93.184.215.14"])
    assert (
        await session_client.put(OWN, json={"address": f"https://{HOST}:1", "model": "chosen"})
    ).status_code == 200
    result = await session_client.post(f"{OWN}/test")
    assert result.status_code == 200
    assert result.json()["test_status"] == "address_not_allowed"
