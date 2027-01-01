import asyncio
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
from app.services.harborwall_definition import shipped_definition
from app.services.public_download import resolve_addresses
from tests.test_harborwall_connection import KEY, StandIn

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


async def test_harborwall_setup_and_test(
    session_client,
    db_session,
    test_user,
    settings,
    monkeypatch,
    tmp_path,
):
    context, ca_file = tls_server(tmp_path)
    sni_names = []
    context.set_servername_callback(lambda _socket, name, _context: sni_names.append(name))
    use_dns(monkeypatch, ["127.0.0.2", "127.0.0.1"])
    reached, release = asyncio.Event(), asyncio.Event()

    async def no_turn(_message):
        pytest.fail("Testing the connection started a turn")

    stand_in = StandIn(str(test_user.id), no_turn)
    capabilities = stand_in.route
    local = shipped_definition()
    source_hash = "different-release"
    paused = False

    async def route(method, target, body):
        if paused:
            reached.set()
            await release.wait()
        status, payload = await capabilities(method, target, body)
        if status == 200:
            payload.update(sourceHash=source_hash, definitionVersion=local["definitionVersion"] + 1)
        return status, payload

    stand_in.route = route
    async with await asyncio.start_server(stand_in.serve, "127.0.0.1", 0, ssl=context) as server:
        port = server.sockets[0].getsockname()[1]
        origin = f"https://{HOST}:{port}"
        monkeypatch.setattr(settings, "chat_harborwall_origin", origin)
        monkeypatch.setattr(settings, "chat_harborwall_ca_file", ca_file)
        monkeypatch.setattr(settings, "chat_harborwall_owner_id", str(uuid4()))
        db_session.add(
            ChatConnection(
                user_id=test_user.id,
                kind="harborwall",
                address=origin,
                model="absent",
                revision=uuid4(),
            )
        )
        await db_session.commit()
        assert (await session_client.get(PATH)).json() == []
        for method, target, options in (
            ("PUT", HARBOR, {"json": {"key": "hwapp_v1_test"}}),
            ("GET", f"{HARBOR}/setup", {}),
            ("PATCH", f"{HARBOR}/preference", {"json": {"kind": "harborwall"}}),
            ("DELETE", f"{HARBOR}/key", {}),
            ("DELETE", HARBOR, {}),
        ):
            denied = await session_client.request(method, target, **options)
            assert (denied.status_code, denied.json()) == (404, {"detail": "connection_not_found"})
        assert (await session_client.post(f"{HARBOR}/test")).status_code == 404
        monkeypatch.setattr(settings, "chat_harborwall_owner_id", str(test_user.id))
        setup = await session_client.get(f"{HARBOR}/setup")
        assert (setup.status_code, setup.json()) == (200, local)
        assert "attachment" in setup.headers["Content-Disposition"]
        for invalid in ({"key": "wrong-prefix"}, {"key": KEY, "address": "https://other.test"}):
            assert (await session_client.put(HARBOR, json=invalid)).status_code == 422
        saved = await session_client.put(HARBOR, json={"key": KEY})
        assert saved.status_code == 200
        assert saved.json()["address"].rstrip("/") == origin
        assert saved.json()["key_status"] == "saved" and KEY not in saved.text
        assert (
            await session_client.patch(f"{HARBOR}/preference", json={"kind": "harborwall"})
        ).status_code == 204
        assert (await session_client.get(PATH)).json()[0]["preferred"] is True
        test_path = f"{HARBOR}/test"
        monkeypatch.setattr(settings, "chat_harborwall_origin", f"http://{HOST}:{port}")
        assert (await session_client.post(test_path)).json()["test_status"] == "address_not_allowed"
        monkeypatch.setattr(settings, "chat_harborwall_origin", origin)
        for scenario, result in (
            ("revoked", "key_rejected"),
            ("setup_missing", "setup_missing"),
            ("", "setup_outdated"),
        ):
            stand_in.scenario = scenario
            assert (await session_client.post(test_path)).json()["test_status"] == result
        assert all("cf-access-client-id" not in headers for headers in stand_in.request_headers)
        assert all("cf-access-client-secret" not in headers for headers in stand_in.request_headers)
        monkeypatch.setattr(settings, "chat_harborwall_access_id", "test-id")
        monkeypatch.setattr(settings, "chat_harborwall_access_secret", "test-secret")
        source_hash = local["sourceHash"]
        result = await session_client.post(test_path)
        assert result.json()["test_status"] == "key_works"
        assert "test-secret" not in result.text
        assert stand_in.requests == [("GET", "/api/app/v1/capabilities", b"")] * 4
        assert sni_names == [HOST] * 4
        assert stand_in.request_headers[-1]["cf-access-client-id"] == "test-id"
        assert stand_in.request_headers[-1]["cf-access-client-secret"] == "test-secret"

        paused = True
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            pending = tasks.create_task(session_client.post(test_path))
            await reached.wait()
            try:
                assert (await session_client.delete(f"{HARBOR}/key")).status_code == 204
            finally:
                release.set()
        assert pending.result().status_code == 409
        assert pending.result().json()["detail"] == "connection_changed"
        assert (await session_client.get(PATH)).json()[0]["test_status"] is None
        assert (await session_client.delete(HARBOR)).status_code == 204
        assert (await session_client.get(PATH)).json()[0]["key_status"] == "no_key"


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
