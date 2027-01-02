import asyncio
import json
from base64 import b64decode
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import delete, text

from app.config import Settings
from app.models.chat import (
    Chat,
    ChatRemoteDeletion,
    ChatTurn,
    ConnectionKind,
    EventKind,
    TurnStatus,
)
from app.models.chat_connection import ChatConnection
from app.models.user import User
from app.services import ai_telemetry_service, chat_tools, harborwall_connection
from app.services.chat_connection import ProviderError
from app.services.chat_runner import ChatRunner
from app.services.chat_secrets import chat_cipher, key_scope, seal_key
from app.services.chat_store import ChatStore
from app.services.harborwall_connection import (
    HarborwallAPI,
    HarborwallConnection,
    harborwall_client,
    harborwall_headers,
    harborwall_origin,
)
from app.services.preference_service import PreferenceService
from app.utils.timezone import get_user_today
from tests.test_chat_runner import HANG_TIMEOUT, another_user
from tests.test_outfit_read_api import wardrobe

EXAMPLES = json.loads((Path(__file__).parent / "fixtures/harborwall/examples.json").read_text())
PHOTO_EXAMPLES = json.loads(
    (Path(__file__).parent / "fixtures/harborwall/photo-fixtures.json").read_text()
)["valid"]
KEY = "hwapp_v1_local_test"
CONVERSATION = EXAMPLES["conversation"][0]["conversationId"]
MESSAGE = EXAMPLES["createTurnRequest"][0]["text"]


@pytest.mark.parametrize("failure", ["offline", "missing_key", 401, 500, 404])
async def test_deleted_conversation_retries_after_restart(
    harborwall, test_user, session_maker, failure, caplog
):
    peer, make_runner, chat, settings = harborwall
    runner = make_runner()
    await runner.start()
    try:
        await runner.send(test_user.id, chat, uuid4(), MESSAGE)
        async with asyncio.timeout(HANG_TIMEOUT):
            await runner.wait_idle()
        if failure == "offline":
            peer.scenario = "offline"
        elif failure == "missing_key":
            async with session_maker.begin() as db:
                connection = await db.get(ChatConnection, (test_user.id, "harborwall"))
                connection.encrypted_key = None
        elif failure == 404:
            peer.conversation = False
        else:
            peer.response_override = (failure, "application/json", b"{}")
        await runner.store.delete(test_user.id, chat)
        await runner.store.drain_stops()
        async with session_maker() as db:
            assert await db.scalar(text("SELECT to_regclass('public.chat_remote_deletions')"))
            pending = await db.scalar(text("SELECT count(*) FROM chat_remote_deletions"))
        assert pending == (0 if failure == 404 else 1)
        if failure == 404:
            assert peer.requests[-2][0] == "DELETE"
            return
        if failure == "missing_key":
            peer.key = "hwapp_v1_replacement"
            cipher = runner.connections[ConnectionKind.HARBORWALL].cipher
            async with session_maker.begin() as db:
                connection = await db.get(ChatConnection, (test_user.id, "harborwall"))
                scope = key_scope(test_user.id, "harborwall", connection.address)
                connection.encrypted_key = seal_key(cipher, scope, peer.key)
        other_peer = StandIn(str(test_user.id), peer.before_start)
        async with await asyncio.start_server(other_peer.serve, "127.0.0.1", 0) as listener:
            old_address = settings.chat_harborwall_origin
            port = listener.sockets[0].getsockname()[1]
            settings.chat_harborwall_origin = f"http://127.0.0.1:{port}"
            other_runner = make_runner()
            await asyncio.gather(
                runner._retry_deletions(datetime.now(UTC) + timedelta(hours=2)),
                other_runner._retry_deletions(datetime.now(UTC) + timedelta(hours=2)),
            )
            assert not other_peer.requests
            async with session_maker() as db:
                assert await db.scalar(text("SELECT count(*) FROM chat_remote_deletions")) == 1
            settings.chat_harborwall_origin = old_address
        if failure == 500:
            await runner._retry_deletions(datetime.now(UTC) + timedelta(hours=25))
            await runner._retry_deletions(datetime.now(UTC) + timedelta(hours=27))
            messages = [
                record.getMessage()
                for record in caplog.records
                if record.name == "app.services.chat_runner"
            ]
            assert messages.count("Chat deletion has failed for a day") == 1
            assert all(
                peer.conversation_id not in message and old_address not in message
                for message in messages
            )
        peer.response_override = None
        peer.scenario = "normal"
        await runner.close()
        runner = make_runner()
        runner.clock = lambda: datetime.now(UTC) + timedelta(hours=30)
        await runner.start()
        async with asyncio.timeout(HANG_TIMEOUT):
            while True:
                async with session_maker() as db:
                    if not await db.scalar(text("SELECT count(*) FROM chat_remote_deletions")):
                        break
        assert not peer.conversation
    finally:
        await runner.close()


async def test_simultaneous_deletion_retries(harborwall, test_user, session_maker):
    peer, make_runner, chat, _settings = harborwall
    runner = make_runner()
    await runner.start()
    try:
        await runner.send(test_user.id, chat, uuid4(), MESSAGE)
        async with asyncio.timeout(HANG_TIMEOUT):
            await runner.wait_idle()
        peer.response_override = (500, "application/json", b"{}")
        await runner.store.delete(test_user.id, chat)
        await runner.store.drain_stops()
        peer.response_override = None
        other_runner = make_runner()
        now = datetime.now(UTC) + timedelta(hours=2)
        await asyncio.gather(runner._retry_deletions(now), other_runner._retry_deletions(now))
        async with session_maker() as db:
            assert await db.scalar(text("SELECT count(*) FROM chat_remote_deletions")) == 0
        assert not peer.conversation
    finally:
        await runner.close()


async def test_account_deletion_removes_pending_remote_deletion(
    harborwall, test_user, session_maker
):
    peer, make_runner, chat, _settings = harborwall
    runner = make_runner()
    await runner.start()
    try:
        await runner.send(test_user.id, chat, uuid4(), MESSAGE)
        async with asyncio.timeout(HANG_TIMEOUT):
            await runner.wait_idle()
        peer.response_override = (500, "application/json", b"{}")
        await runner.store.delete(test_user.id, chat)
        await runner.store.drain_stops()
        async with session_maker.begin() as db:
            assert await db.scalar(text("SELECT count(*) FROM chat_remote_deletions")) == 1
            await db.execute(delete(User).where(User.id == test_user.id))
        async with session_maker() as db:
            assert await db.scalar(text("SELECT count(*) FROM chat_remote_deletions")) == 0
        assert peer.conversation
    finally:
        await runner.close()


async def test_created_conversation_is_queued_when_checkpoint_fails(
    harborwall, test_user, session_maker, monkeypatch
):
    peer, make_runner, chat, _settings = harborwall
    runner = make_runner()

    async def fail_checkpoint(*args):
        peer.response_override = (500, "application/json", b"{}")
        raise RuntimeError("checkpoint failed")

    monkeypatch.setattr(runner.store, "append", fail_checkpoint)
    await runner.start()
    try:
        await runner.send(test_user.id, chat, uuid4(), MESSAGE)
        async with asyncio.timeout(HANG_TIMEOUT):
            await runner.wait_idle()
        async with session_maker() as db:
            assert await db.scalar(text("SELECT count(*) FROM chat_remote_deletions")) == 1
        assert peer.conversation
        peer.response_override = None
        await runner._retry_deletions(datetime.now(UTC) + timedelta(hours=2))
        async with session_maker() as db:
            assert await db.scalar(text("SELECT count(*) FROM chat_remote_deletions")) == 0
        assert not peer.conversation
    finally:
        await runner.close()


@pytest.mark.parametrize("scenario", ["api_off", "wrong_app", "normal"])
async def test_delete_404_requires_capabilities(harborwall, test_user, session_maker, scenario):
    peer, make_runner, chat, _settings = harborwall
    runner = make_runner()
    await runner.start()
    try:
        await runner.send(test_user.id, chat, uuid4(), MESSAGE)
        async with asyncio.timeout(HANG_TIMEOUT):
            await runner.wait_idle()
        peer.conversation = False
        peer.scenario = scenario
        requests_before = len(peer.requests)
        await runner.store.delete(test_user.id, chat)
        await runner.store.drain_stops()
        async with session_maker() as db:
            pending = await db.scalar(text("SELECT count(*) FROM chat_remote_deletions"))
        assert pending == (0 if scenario == "normal" else 1)
        assert [request[0] for request in peer.requests[requests_before:]] == ["DELETE", "GET"]
    finally:
        await runner.close()
        async with session_maker.begin() as db:
            await db.execute(
                delete(ChatRemoteDeletion).where(ChatRemoteDeletion.user_id == test_user.id)
            )


@pytest.mark.parametrize("failure", ["read", "write"])
async def test_checkpoint_database_failure_still_deletes(
    harborwall, test_user, monkeypatch, failure
):
    peer, make_runner, chat, _settings = harborwall
    runner = make_runner()
    connection = runner.connections[ConnectionKind.HARBORWALL]

    @asynccontextmanager
    async def fail_begin():
        raise RuntimeError("database unavailable")
        yield

    def fail_queue(*args):
        raise RuntimeError("database unavailable")

    async def fail_checkpoint(*args):
        if failure == "read":
            monkeypatch.setattr(connection.sessions, "begin", fail_begin)
        else:
            monkeypatch.setattr(harborwall_connection, "queue_remote_deletion", fail_queue)
        raise RuntimeError("checkpoint failed")

    monkeypatch.setattr(runner.store, "append", fail_checkpoint)
    await runner.start()
    try:
        await runner.send(test_user.id, chat, uuid4(), MESSAGE)
        async with asyncio.timeout(HANG_TIMEOUT):
            await runner.wait_idle()
        assert not peer.conversation
        assert any(method == "DELETE" for method, _target, _body in peer.requests)
    finally:
        monkeypatch.undo()
        await runner.close()


async def test_cancel_after_checkpoint_keeps_conversation(
    harborwall, test_user, session_maker, monkeypatch
):
    peer, make_runner, chat, _settings = harborwall
    runner = make_runner()
    append = runner.store.append

    async def cancel_after_save(ref, run_id, kind, payload, state):
        result = await append(ref, run_id, kind, payload, state)
        if state is not None:
            raise asyncio.CancelledError
        return result

    monkeypatch.setattr(runner.store, "append", cancel_after_save)
    await runner.start()
    try:
        await runner.send(test_user.id, chat, uuid4(), MESSAGE)
        async with asyncio.timeout(HANG_TIMEOUT):
            await runner.wait_idle()
        async with session_maker() as db:
            saved = await db.get(Chat, chat)
            assert saved.connection_state["conversation_id"] == peer.conversation_id
            assert await db.scalar(text("SELECT count(*) FROM chat_remote_deletions")) == 0
        assert peer.conversation
        assert all(method != "DELETE" for method, _target, _body in peer.requests)
    finally:
        await runner.close()


@pytest.mark.parametrize(
    ("access_id", "access_secret", "status", "content_type", "body", "expected"),
    [
        ("", "", 200, "application/json", b"{}", None),
        ("test-id", "test-secret", 200, "application/json", b"{}", None),
        (" test-id ", " test-secret ", 200, "application/json", b"{}", None),
        ("test-id", "test-secret", 302, "text/html", b"sign in", "service_down"),
        ("test-id", "test-secret", 403, "text/html", b"sign in", "service_down"),
        ("test-id", "test-secret", 401, "application/json", b"{}", "service_down"),
        ("test-id", "test-secret", 403, "application/json", b"{}", "service_down"),
        (
            "test-id",
            "test-secret",
            403,
            "application/json",
            b'{"error":{"code":"access_denied","message":"Denied"}}',
            "service_down",
        ),
        (
            "test-id",
            "test-secret",
            401,
            "application/json",
            json.dumps(EXAMPLES["httpError"][0]).encode(),
            "key_refused",
        ),
        (
            "test-id",
            "test-secret",
            403,
            "application/json",
            b'{"error":{"code":"corpus_not_granted","message":"Denied"}}',
            "bad_reply",
        ),
    ],
)
async def test_access_headers_and_responses(
    access_id, access_secret, status, content_type, body, expected
):
    async def no_turn(_message):
        pytest.fail("Checking capabilities started a turn")

    user_id = uuid4()
    peer = StandIn(str(user_id), no_turn, response_override=(status, content_type, body))
    async with await asyncio.start_server(peer.serve, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        settings = Settings(
            chat_harborwall_origin=f"http://127.0.0.1:{port}",
            chat_harborwall_access_id=access_id,
            chat_harborwall_access_secret=access_secret,
        )
        base = harborwall_origin(settings)
        async with await harborwall_client(settings, base) as client:
            api = HarborwallAPI(base, client, harborwall_headers(settings, user_id, KEY), "", "")
            methods = ("GET", "DELETE") if status in {401, 403} else ("GET",)
            for method in methods:
                if expected is None:
                    assert await api.request(method, "/capabilities") == {}
                else:
                    with pytest.raises(ProviderError) as error:
                        await api.request(method, "/capabilities")
                    assert error.value.code == expected
        assert len(peer.request_headers) == len(methods)
        for headers in peer.request_headers:
            assert headers.get("cf-access-client-id") == (access_id.strip() or None)
            assert headers.get("cf-access-client-secret") == (access_secret.strip() or None)
        if access_secret:
            assert access_secret not in repr(settings)


@pytest.mark.parametrize(
    ("access_id", "access_secret"),
    [("test-id", ""), ("", "test-secret"), ("test-id", "  "), ("  ", "test-secret")],
)
async def test_partial_access_token_is_not_configured(access_id, access_secret):
    settings = Settings(
        chat_harborwall_origin="https://harborwall.test",
        chat_harborwall_access_id=access_id,
        chat_harborwall_access_secret=access_secret,
    )
    with pytest.raises(ValueError):
        harborwall_origin(settings)


@dataclass
class StandIn:
    user_id: str
    before_start: Callable[[dict], Awaitable[None]]
    key: str = KEY
    response_override: tuple[int, str, bytes] | None = None
    scenario: str = ""
    conversation: bool = False
    active: str | None = None
    requests: list = field(default_factory=list)
    request_headers: list = field(default_factory=list)
    turns: dict = field(default_factory=dict)
    events: list = field(default_factory=list)
    results: list = field(default_factory=list)
    stopped: list = field(default_factory=list)
    records: list = field(default_factory=list)
    conversation_id: str = CONVERSATION
    version: int = EXAMPLES["capabilities"][0]["definitionVersion"]
    pinned_version: int = EXAMPLES["conversation"][0]["definitionVersion"]
    photos: bool = False
    photo_error: tuple[int, str | None] | None = None
    limit_overrides: dict = field(default_factory=dict)
    started: asyncio.Event = field(default_factory=asyncio.Event)
    tool_name: str = "search_closet"
    tool_args: dict = field(default_factory=dict)
    tool_count: int = 1

    async def serve(self, reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            first, *lines = request.decode().strip().split("\r\n")
            method, target, _protocol = first.split()
            headers = dict(line.lower().split(": ", 1) for line in lines)
            body = await reader.readexactly(int(headers.get("content-length", "0")))
            self.requests.append((method, target, body))
            self.request_headers.append(headers)
            assert headers["authorization"] == f"bearer {self.key}"
            assert headers["x-harborwall-app-user-id"] == self.user_id
            assert headers["accept"] == "application/json"
            assert target.startswith("/api/app/v1/")
            if self.scenario == "offline":
                return
            if self.response_override is not None:
                status, content_type, encoded = self.response_override
            else:
                reply = await self.route(method, target.removeprefix("/api/app/v1"), body)
                if reply is None:
                    return
                status, payload = reply
                content_type, encoded = "application/json", json.dumps(payload).encode()
            writer.write(
                f"HTTP/1.1 {status} Reply\r\nContent-Length: {len(encoded)}\r\n"
                f"Content-Type: {content_type}\r\nLocation: https://other.test/\r\n"
                "Connection: close\r\n\r\n".encode()
                + encoded
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def event(self, index=None, **changes):
        event = {"type": "future_event"} if index is None else EXAMPLES["event"][index]
        envelope = {
            **EXAMPLES["eventEnvelope"][0],
            "eventId": len(self.events) + 1,
            "turnId": self.active,
            "event": {**event, "turnId": self.active, **changes},
        }
        self.events.append(envelope)

    async def route(self, method, target, body):
        url = urlsplit(target)
        path = url.path
        if self.scenario == "api_off":
            return 404, {}
        if self.scenario == "revoked":
            return 401, EXAMPLES["httpError"][0]
        if path == "/capabilities":
            if self.scenario == "setup_missing":
                return 404, {"error": {"code": "not_found", "message": "Not found"}}
            if self.scenario == "quota":
                return 429, {"error": {"code": "rate_limited", "message": "Quota"}}
            example = (PHOTO_EXAMPLES if self.photos else EXAMPLES)["capabilities"][0]
            return 200, {
                **example,
                "appId": "other" if self.scenario == "wrong_app" else "twill",
                "definitionVersion": self.version,
                "limits": {**example["limits"], **self.limit_overrides},
            }
        if (method, path) == ("POST", "/conversations"):
            assert not self.conversation
            self.conversation = True
            if self.photos:
                self.pinned_version = self.version
            return 201, {
                **EXAMPLES["conversation"][0],
                "conversationId": self.conversation_id,
                "definitionVersion": self.pinned_version,
            }
        current = f"/conversations/{self.conversation_id}"
        if not self.conversation:
            return 404, {}
        if (method, path) == ("GET", current):
            return 200, {
                **EXAMPLES["conversation"][int(bool(self.active))],
                "activeTurnId": self.active,
                "conversationId": self.conversation_id,
                "definitionVersion": self.pinned_version,
            }
        if (method, path) == ("DELETE", current):
            self.conversation, self.active = False, None
            return 200, EXAMPLES["deleteConversationResponse"][0]
        if path == f"{current}/turns":
            message = json.loads(body)
            if self.photos and "images" in message and self.photo_error:
                status, code = self.photo_error
                return status, {"error": {"code": code, "message": "Refused"}} if code else {}
            if message.get("expectedDefinitionVersion", self.pinned_version) != self.pinned_version:
                return 409, {"error": {"code": "definition_mismatch", "message": "Failed"}}
            message_id = message["clientMessageId"]
            if message_id in self.turns:
                original, turn_id = self.turns[message_id]
                assert body == original
                if self.scenario == "uncertain":
                    return None
                return 200, {
                    **EXAMPLES["createTurnResponse"][0],
                    "turnId": turn_id,
                    "idempotent": True,
                }
            await self.before_start(message)
            assert self.active is None
            self.active = f"remote-{len(self.turns) + 1}"
            self.turns[message_id] = body, self.active
            self.started.set()
            if self.scenario == "accepted_then_missing":
                self.conversation = False
                return None
            if self.scenario == "question":
                self.event(2)
            else:
                self.event()
                if self.scenario != "expired":
                    for index in range(self.tool_count):
                        call_id = (
                            EXAMPLES["event"][1]["callId"]
                            if self.tool_count == 1
                            else f"offer-{index}"
                        )
                        self.event(1, name=self.tool_name, args=self.tool_args, callId=call_id)
            if self.scenario in {"lost", "uncertain"}:
                return None
            return 201, {**EXAMPLES["createTurnResponse"][0], "turnId": self.active}
        if path == f"{current}/events":
            if self.active and self.scenario == "expired" and url.query:
                return 410, EXAMPLES["httpError"][1]
            if self.active and self.scenario == "read_failed":
                return 500, EXAMPLES["httpError"][2]
            after = int(parse_qs(url.query).get("afterEventId", ["0"])[0])
            return 200, {"events": [event for event in self.events if event["eventId"] > after]}
        if path.endswith("/stop"):
            assert path == f"{current}/turns/{self.active}/stop"
            if self.scenario == "uncertain":
                return 500, EXAMPLES["httpError"][2]
            self.stopped.append(self.active)
            self.active = None
            return 200, EXAMPLES["stopResponse"][0]
        call_ids = (
            [EXAMPLES["event"][1]["callId"]]
            if self.tool_count == 1
            else [f"offer-{index}" for index in range(self.tool_count)]
        )
        assert path in {f"{current}/tool-results/{call_id}" for call_id in call_ids}
        previous = self.results[-1] if self.results else None
        self.results.append(body)
        if self.scenario == "lost":
            if previous is None:
                return None
            assert body == previous
        self.event(0)
        self.event(3)
        self.active = None
        return 200, EXAMPLES["toolResultResponse"][0]


@pytest_asyncio.fixture
async def harborwall(session_maker, db_session, test_user, monkeypatch):
    async def check_checkpoint(message):
        async with session_maker() as db:
            state = (await db.get(Chat, chat)).connection_state
        assert state == {
            "conversation_id": stand_in.conversation_id,
            "local_turn_id": message["clientMessageId"],
            "origin": address + "/",
        }
        assert message["text"] == MESSAGE
        fields = [line.split(": ", 1)[0] for line in message["contextNote"].splitlines()]
        assert fields == ["Date", "Weekday", "Time zone", "Language"]

    stand_in = StandIn(str(test_user.id), check_checkpoint)
    async with await asyncio.start_server(stand_in.serve, "127.0.0.1", 0) as listener:
        port = listener.sockets[0].getsockname()[1]
        address = f"http://127.0.0.1:{port}"
        settings = Settings(
            chat_harborwall_owner_id=str(test_user.id), chat_harborwall_origin=address
        )
        cipher = chat_cipher(Fernet.generate_key().decode())
        db_session.add(
            ChatConnection(
                kind="harborwall",
                user_id=test_user.id,
                address=address,
                model="fixture",
                revision=uuid4(),
                encrypted_key=seal_key(cipher, key_scope(test_user.id, "harborwall", address), KEY),
            )
        )
        await db_session.commit()
        monkeypatch.setattr(ai_telemetry_service, "_enqueue", stand_in.records.append)

        def make_runner():
            store = ChatStore(session_maker)
            connection = HarborwallConnection(session_maker, cipher, settings)
            return ChatRunner(store, {ConnectionKind.HARBORWALL: connection})

        store = ChatStore(session_maker)
        chat = await store.create(test_user.id, ConnectionKind.HARBORWALL)

        yield stand_in, make_runner, chat, settings


@pytest.mark.parametrize(
    "scenario",
    [
        "updated_definition",
        "missing_conversation",
        "accepted_then_missing",
        "card",
        "color_conflict",
        "piece_unavailable",
    ],
)
async def test_harborwall_followup(harborwall, test_user, db_session, scenario):
    peer, make_runner, chat, _settings = harborwall
    if scenario == "card":
        pieces = await wardrobe(db_session, test_user.id, "t-shirt", "jeans")
        ids = [str(piece.id) for piece in pieces.values()]
        day = get_user_today(test_user).isoformat()
        peer.tool_name = "offer_outfit"
        peer.tool_args = {"day": day, "piece_ids": ids, "name": "A look", "reason": "Today"}
    if scenario == "color_conflict":
        preferences = await PreferenceService(db_session).get_or_create_preferences(test_user.id)
        preferences.color_favorites = ["black"]
        await db_session.commit()
        peer.tool_name = "offer_preference_change"
        peer.tool_args = {
            "change": {
                "kind": "avoided_color",
                "operation": "add",
                "value": "black",
                "scope": "near_face",
            }
        }
    if scenario == "piece_unavailable":
        peer.tool_name = "offer_piece_action"
        peer.tool_args = {"action": {"kind": "archive", "piece_id": str(uuid4())}}
    runner = make_runner()
    await runner.start()
    try:
        async with asyncio.timeout(HANG_TIMEOUT):
            await runner.send(test_user.id, chat, uuid4(), MESSAGE)
            await runner.wait_idle()
            if scenario == "updated_definition":
                peer.version += 1
            elif scenario in {"missing_conversation", "card"}:
                peer.conversation = False
                peer.conversation_id = "replacement"
                if scenario == "card":
                    peer.tool_count = 5
            else:
                peer.scenario = scenario
            await runner.send(test_user.id, chat, uuid4(), MESSAGE)
            await runner.wait_idle()
        latest, events = await runner.store.poll(test_user.id, chat)
        creates = [
            body
            for method, target, body in peer.requests
            if (method, target) == ("POST", "/api/app/v1/conversations")
        ]
        assert len(peer.turns) == 2
        if scenario == "color_conflict":
            result = json.loads(peer.results[0])
            assert result["ok"] is True
            assert result["result"]["reason"] == "color_conflict"
            assert "instruction" in result["result"]
        if scenario == "piece_unavailable":
            result = json.loads(peer.results[0])
            assert result["ok"] is True
            assert result["result"]["reason"] == "piece_unavailable"
        if scenario == "accepted_then_missing":
            assert latest.status == TurnStatus.FAILED and len(creates) == 1
        else:
            assert latest.status == TurnStatus.FINISHED
            assert latest.connection_state["conversation_id"] == peer.conversation_id
            assert len(creates) == (2 if scenario in {"missing_conversation", "card"} else 1)
            if scenario == "missing_conversation":
                note = json.loads(creates[-1])["contextNote"]
                assert json.loads(note.split("Previous conversation (JSON): ", 1)[1]) == [
                    {"role": "user", "content": MESSAGE},
                    {"role": "assistant", "content": EXAMPLES["event"][0]["delta"]},
                ]
            if scenario == "card":
                card = next(event for event in events if event.kind == EventKind.CARD)
                assert card.payload["card"]["piece_ids"] == ids
                assert json.loads(peer.results[0])["result"]["data"]["shown"] is True
                assert json.loads(peer.results[5]) == {
                    "ok": True,
                    "result": {
                        "error": "outfit_refused",
                        "reason": "card_limit",
                        "piece_ids": ids,
                        "instruction": "Stop offering outfits for this turn.",
                    },
                }
                note = json.loads(creates[-1])["contextNote"]
                previous = json.loads(note.split("Previous conversation (JSON): ", 1)[1])
                assert all(value in previous[1]["content"] for value in (day, "A look", *ids))
    finally:
        await runner.close()


@pytest.mark.parametrize(
    "scenario",
    [
        "normal",
        "lost",
        "uncertain",
        "revoked",
        "setup_missing",
        "question",
        "expired",
        "read_failed",
        "non_owner",
        "wrong_origin",
    ],
)
async def test_harborwall_turn(harborwall, test_user, db_session, scenario):
    peer, make_runner, chat, settings = harborwall
    settings.chat_harborwall_access_id = "test-id"
    settings.chat_harborwall_access_secret = "test-secret"
    peer.scenario = scenario
    runner = make_runner()
    user = test_user
    if scenario == "non_owner":
        user = await another_user(db_session)
        chat = await runner.store.create(user.id, ConnectionKind.HARBORWALL)
    if scenario == "wrong_origin":
        settings.chat_harborwall_origin = "http://127.0.0.1:1"
    await runner.start()
    try:
        await runner.send(user.id, chat, uuid4(), MESSAGE)
        async with asyncio.timeout(HANG_TIMEOUT):
            await runner.wait_idle()
        latest, events = await runner.store.poll(user.id, chat)
        if scenario == "uncertain":
            assert latest.status == TurnStatus.FAILED
            assert events[-1].payload == {"code": "service_down"}
            assert peer.active == "remote-1" and len(peer.turns) == 1
            peer.scenario = "normal"
            await runner.send(user.id, chat, uuid4(), MESSAGE)
            async with asyncio.timeout(HANG_TIMEOUT):
                await runner.wait_idle()
            latest, _events = await runner.store.poll(user.id, chat)
            assert latest.status == TurnStatus.FINISHED
            assert peer.stopped == ["remote-1"] and len(peer.turns) == 2 and len(peer.results) == 1
            return
        errors = {
            "revoked": "key_refused",
            "setup_missing": "setup_missing",
            "question": "bad_reply",
            "expired": "bad_reply",
            "read_failed": "service_down",
            "non_owner": "not_configured",
            "wrong_origin": "not_configured",
        }
        if scenario in errors:
            assert latest.status == TurnStatus.FAILED
            assert events[-1].payload == {"code": errors[scenario]}
            if scenario in {"non_owner", "wrong_origin"}:
                assert peer.requests == []
            if scenario in {"question", "expired", "read_failed"}:
                assert peer.stopped == ["remote-1"]
            return
        assert latest.status == TurnStatus.FINISHED
        assert latest.connection_state["remote_turn_id"] == "remote-1"
        assert "event_id" not in latest.connection_state
        assert [event.payload["text"] for event in events if event.kind == EventKind.TEXT] == [
            EXAMPLES["event"][0]["delta"]
        ]
        assert len(peer.turns) == 1
        expected_results = 2 if scenario == "lost" else 1
        assert len(peer.results) == expected_results
        assert sum(event.kind == EventKind.TOOL_RESULT for event in events) == 1
        assert len(peer.records) == 1
        assert peer.records[0]["provider"] == "harborwall"
        assert all(secret not in repr(peer.records) for secret in (KEY, MESSAGE, "test-secret"))
        assert all(
            headers.get("cf-access-client-id") == "test-id" for headers in peer.request_headers
        )
        assert all(
            headers.get("cf-access-client-secret") == "test-secret"
            for headers in peer.request_headers
        )
        assert json.loads(peer.results[0]) == {
            "ok": True,
            "result": {"data": {"pieces": [], "total": 0}},
        }
    finally:
        await runner.close()


@pytest.mark.parametrize(
    "operation", ["stop", "stop_during_start", "stop_photo_upload", "restart", "delete", "change"]
)
async def test_harborwall_cleanup(harborwall, test_user, session_maker, monkeypatch, operation):
    peer, make_runner, chat, settings = harborwall
    settings.chat_harborwall_access_id = "test-id"
    settings.chat_harborwall_access_secret = "test-secret"
    runner = make_runner()
    entered = asyncio.Event()
    release = asyncio.Event()
    original = chat_tools.Lookups.search_closet
    photos = ()
    timeouts = []
    if operation == "stop_photo_upload":
        peer.photos, peer.version = True, 24
        peer.scenario = operation
        photos = (b64decode(PHOTO_EXAMPLES["createTurnRequest"][0]["images"][1]["data"]),)

        async def check_photo(message):
            assert message["images"]
            entered.set()
            await release.wait()

        peer.before_start = check_photo
        send_request = httpx.AsyncClient.send

        async def capture_timeouts(client, request, **kwargs):
            timeouts.append((request.url.path, request.extensions["timeout"]))
            return await send_request(client, request, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "send", capture_timeouts)
    if operation == "stop_during_start":
        checkpoint = peer.before_start

        async def wait_for_start_reply(message):
            await checkpoint(message)
            entered.set()
            await release.wait()

        peer.before_start = wait_for_start_reply

    async def wait_for_lookup(lookups, args):
        entered.set()
        await release.wait()
        return await original(lookups, args)

    registry = tuple(
        chat_tools.Tool(tool.name, tool.description, tool.arguments, wait_for_lookup)
        if tool.name == "search_closet"
        else tool
        for tool in chat_tools.REGISTRY
    )
    monkeypatch.setattr(chat_tools, "REGISTRY", registry)
    await runner.start()
    try:
        turn = await runner.send(test_user.id, chat, uuid4(), MESSAGE, photos)
        async with asyncio.timeout(HANG_TIMEOUT):
            if operation == "stop_photo_upload":
                await entered.wait()
                assert peer.active is None
                assert int(peer.request_headers[-1]["content-length"]) == len(peer.requests[-1][2])
                assert "transfer-encoding" not in peer.request_headers[-1]
                assert {
                    timeout["read"] for path, timeout in timeouts if path.endswith("/turns")
                } == {60.0}
                assert {
                    timeout["read"] for path, timeout in timeouts if not path.endswith("/turns")
                } == {4.0}
                assert {timeout["connect"] for _path, timeout in timeouts} == {3.0}
            else:
                await entered.wait()
            if operation == "restart":
                active_tasks = [runner.monitor, runner.deletion_monitor, *runner.running]
                for task in active_tasks:
                    task.cancel()
                await asyncio.gather(*active_tasks, return_exceptions=True)
                runner.monitor = None
                runner = make_runner()
                await runner.start()
            elif operation == "delete":
                await runner.store.delete(test_user.id, chat)
                await runner.store.drain_stops()
                assert not peer.conversation
                assert peer.requests[-1][0] == "DELETE"
                assert peer.request_headers[-1]["cf-access-client-id"] == "test-id"
                assert peer.request_headers[-1]["cf-access-client-secret"] == "test-secret"
                with pytest.raises(HTTPException) as deleted:
                    await runner.store.poll(test_user.id, chat)
                assert deleted.value.status_code == 404
                return
            else:
                await runner.store.request_stop(test_user.id, turn)
                if operation in {"stop_during_start", "stop_photo_upload"}:
                    job = next(iter(runner.running.values()))
                    await job.stop.wait()
                    if operation == "stop_photo_upload":
                        assert not job.model.cancelling()
                    if job.model.cancelling():
                        await runner.wait_idle()
                    release.set()
                    await peer.started.wait()
                await runner.wait_idle()
            assert peer.active is None and len(peer.stopped) == 1 and not peer.results
            async with session_maker() as db:
                saved = await db.get(ChatTurn, turn.turn_id)
                expected = TurnStatus.INTERRUPTED if operation == "restart" else TurnStatus.STOPPED
                assert saved.status == expected
                if operation == "stop_photo_upload":
                    assert saved.connection_state["photos_sent"] == 1
            if operation == "change":
                await runner.store.set_connection(test_user.id, chat, ConnectionKind.OWN_KEY, None)
                await runner.store.drain_stops()
                assert not peer.conversation
            if operation == "restart":
                release.set()
                await runner.send(test_user.id, chat, uuid4(), MESSAGE)
                await runner.wait_idle()
                assert len(peer.turns) == 2 and len(peer.results) == 1
    finally:
        release.set()
        await runner.close()
