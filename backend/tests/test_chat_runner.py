import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta
from itertools import count
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from redis.asyncio import Redis
from sqlalchemy import func, select

from app.config import get_settings
from app.models.chat import ChatEvent, ChatTurn, ConnectionKind, EventKind, TurnStatus
from app.services import chat_connection, chat_runner, chat_store
from app.services.chat_connection import ScriptedConnection
from app.services.chat_runner import ChatRunner
from app.services.chat_store import ChatStore
from app.utils.rate_limit import build_key

HANG_TIMEOUT = 20


class PausedConnection(ScriptedConnection):
    def __init__(self):
        super().__init__(enabled=True, events=({"kind": EventKind.TEXT, "text": "Reply"},))
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.histories = []
        self.stopped = []
        self.stops_at_run = []

    async def run(self, context, tools):
        self.histories.append(context.history)
        self.stops_at_run.append(len(self.stopped))
        await context.emit({"kind": EventKind.STATUS, "text": "Working"}, {"remote": "test"})
        self.started.set()
        await context.wait_for_person(self.release.wait())
        await super().run(context, tools)

    async def stop(self, turn):
        self.stopped.append(turn.state)


@pytest_asyncio.fixture
async def chat_lane(session_maker, test_user):
    store = ChatStore(session_maker)
    connection = PausedConnection()
    runner = ChatRunner(store, {ConnectionKind.SCRIPTED: connection})
    await runner.start()
    chat_id = await store.create(test_user.id, ConnectionKind.SCRIPTED)
    try:
        yield runner, connection, test_user.id, chat_id
    finally:
        await runner.close()


async def test_retry_runs_the_message_once(chat_lane):
    runner, connection, user_id, chat_id = chat_lane
    message_id = uuid4()
    async with asyncio.timeout(HANG_TIMEOUT):
        first, retry = await asyncio.gather(
            runner.send(user_id, chat_id, message_id, "Hello"),
            runner.send(user_id, chat_id, message_id, "Hello"),
        )
        assert first == retry
        with pytest.raises(HTTPException) as reused:
            await runner.send(user_id, chat_id, message_id, "Different")
        assert reused.value.status_code == 409
        with pytest.raises(HTTPException) as conflict:
            await runner.send(user_id, chat_id, uuid4(), "Next")
        assert conflict.value.status_code == 409
        connection.release.set()
        await runner.wait_idle()
    latest, events = await runner.store.poll(user_id, chat_id)
    assert (latest.id, latest.status) == (first.turn_id, TurnStatus.FINISHED)
    assert connection.histories == [[("user", "Hello")]]
    assert [event.payload["text"] for event in events if event.kind == EventKind.TEXT] == ["Reply"]


@pytest.mark.parametrize("refusal", ["quota", "redis_unavailable", "redis_silent"])
async def test_message_quota_refuses_new_turns(chat_lane, monkeypatch, tmp_path, refusal):
    runner, connection, user_id, chat_id = chat_lane
    settings = get_settings()
    message_id = uuid4()
    if refusal == "quota":
        async with Redis.from_url(settings.redis_url) as redis:
            await redis.set(build_key(f"rate_limit:chat-messages:user:{user_id}"), 99, ex=86400)
    ref = await runner.send(user_id, chat_id, message_id, "Last message")
    async with asyncio.timeout(HANG_TIMEOUT):
        connection.release.set()
        await runner.wait_idle()
    if refusal == "redis_silent":
        deadline = None
        peer_closed = asyncio.Event()

        def stepped_timeout(delay):
            nonlocal deadline
            assert delay == 0.01
            deadline = asyncio.timeout(None)
            return deadline

        async def silent_redis(reader, writer):
            try:
                if await reader.read(4096) and deadline is not None:
                    deadline.reschedule(asyncio.get_running_loop().time())
                    await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()
                peer_closed.set()

        server = await asyncio.start_server(silent_redis, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with asyncio.timeout(HANG_TIMEOUT):
            with monkeypatch.context() as outage:
                outage.setattr(chat_store, "CHAT_QUOTA_TIMEOUT", 0.01)
                outage.setattr(chat_store, "timeout", stepped_timeout)
                outage.setattr(settings, "redis_url", f"redis://127.0.0.1:{port}/0")
                async with server:
                    assert await runner.send(user_id, chat_id, message_id, "Last message") == ref
                    assert deadline is None
                    with pytest.raises(HTTPException) as refused:
                        await runner.send(user_id, chat_id, uuid4(), "Next message")
                    assert deadline is not None and deadline.expired()
                    assert (refused.value.status_code, refused.value.detail) == (
                        503,
                        "rate_limit_unavailable",
                    )
                    await peer_closed.wait()
            other_chat = await runner.store.create(user_id, ConnectionKind.SCRIPTED)
            recovered = await runner.send(user_id, other_chat, uuid4(), "Recovered")
            await runner.wait_idle()
        latest, _events = await runner.store.poll(user_id, other_chat)
        assert (latest.id, latest.status) == (recovered.turn_id, TurnStatus.FINISHED)
        assert connection.histories == [[("user", "Last message")], [("user", "Recovered")]]
        return
    if refusal == "redis_unavailable":
        monkeypatch.setattr(settings, "redis_url", f"unix://{tmp_path.as_posix()}/missing.sock")
    assert await runner.send(user_id, chat_id, message_id, "Last message") == ref
    with pytest.raises(HTTPException) as refused:
        await runner.send(user_id, chat_id, uuid4(), "Next message")
    assert refused.value.status_code == (429 if refusal == "quota" else 503)
    assert connection.histories == [[("user", "Last message")]]


@pytest.mark.parametrize("recovery", ["poll", "send", "startup", "shutdown"])
async def test_interrupted_turn_allows_next_message(chat_lane, recovery):
    runner, connection, user_id, chat_id = chat_lane
    store = runner.store
    if recovery == "startup":
        await runner.close()
    if recovery == "shutdown":
        previous = await runner.send(user_id, chat_id, uuid4(), "Old")
        async with asyncio.timeout(HANG_TIMEOUT):
            await connection.started.wait()
        await runner.close()
        latest, _events = await store.poll(user_id, chat_id)
        assert (latest.id, latest.status) == (previous.turn_id, TurnStatus.INTERRUPTED)
        await runner.start()
    else:
        previous, _created = await store.accept(user_id, chat_id, uuid4(), "Old")
    if recovery != "shutdown":
        run_id = uuid4()
        assert await store.claim(previous, run_id) is not None
        assert await store.append(
            previous, run_id, EventKind.STATUS, {"text": "Working"}, {"remote": "test"}
        )
    if recovery in ("poll", "send"):
        async with store.sessions.begin() as db:
            dead = await db.get(ChatTurn, previous.turn_id)
            dead.heartbeat_at = datetime.now(UTC) - timedelta(seconds=31)
        if recovery == "poll":
            latest, _events = await store.poll(user_id, chat_id)
            assert (latest.id, latest.status) == (previous.turn_id, TurnStatus.INTERRUPTED)
    elif recovery == "startup":
        await runner.start()
    connection.release.set()
    current = await runner.send(user_id, chat_id, uuid4(), "New")
    async with asyncio.timeout(HANG_TIMEOUT):
        await runner.wait_idle()
    latest, events = await store.poll(user_id, chat_id)
    assert (latest.id, latest.status) == (current.turn_id, TurnStatus.FINISHED)
    assert [
        (event.turn_id, event.payload["status"])
        for event in events
        if event.kind == EventKind.TURN_DONE
    ] == [
        (previous.turn_id, TurnStatus.INTERRUPTED),
        (current.turn_id, TurnStatus.FINISHED),
    ]
    earlier_history = [[("user", "Old")]] if recovery == "shutdown" else []
    assert connection.histories == [*earlier_history, [("user", "New")]]
    assert connection.stopped == [{"remote": "test"}]
    assert connection.stops_at_run == ([0, 1] if recovery == "shutdown" else [1])


@pytest.mark.parametrize("stop_wins", [True, False])
async def test_stop_and_finish_write_one_final_event(chat_lane, stop_wins):
    runner, connection, user_id, chat_id = chat_lane
    ref = await runner.send(user_id, chat_id, uuid4(), "Hello")
    async with asyncio.timeout(HANG_TIMEOUT):
        await connection.started.wait()
        if stop_wins:
            await runner.store.request_stop(user_id, ref)
        connection.release.set()
        await runner.wait_idle()
        if not stop_wins:
            await runner.store.request_stop(user_id, ref)
    latest, events = await runner.store.poll(user_id, chat_id)
    expected = TurnStatus.STOPPED if stop_wins else TurnStatus.FINISHED
    assert (latest.id, latest.status) == (ref.turn_id, expected)
    assert [event.payload for event in events if event.kind == EventKind.TURN_DONE] == [
        {"status": expected}
    ]
    assert connection.stopped == ([{"remote": "test"}] if stop_wins else [])


async def test_deleted_chat_ends_its_turn(chat_lane):
    runner, connection, user_id, chat_id = chat_lane
    ref = await runner.send(user_id, chat_id, uuid4(), "Hello")
    async with asyncio.timeout(HANG_TIMEOUT):
        await connection.started.wait()
        await runner.store.delete(user_id, chat_id)
        await runner.wait_idle()
    async with runner.store.sessions() as db:
        assert await db.get(ChatTurn, ref.turn_id) is None
        assert not await db.scalar(
            select(func.count()).select_from(ChatEvent).where(ChatEvent.turn_id == ref.turn_id)
        )
    assert connection.stopped == [{"remote": "test"}]


async def test_waiting_turn_releases_and_reacquires_its_place(chat_lane, monkeypatch):
    runner, connection, user_id, chat_id = chat_lane
    monkeypatch.setattr(chat_runner, "MAX_RUNNING", 1)
    other = await runner.store.create(user_id, ConnectionKind.SCRIPTED)
    waiting, second_started, answer, answered, second_release = (
        asyncio.Event() for _index in range(5)
    )

    async def reply():
        waiting.set()
        await answer.wait()
        answered.set()

    async def run(context, tools):
        if context.history[-1][1] == "First":
            await context.wait_for_person(reply())
        else:
            second_started.set()
            await second_release.wait()
        await context.emit({"kind": EventKind.TEXT, "text": "Reply"}, None)

    monkeypatch.setattr(connection, "run", run)
    async with asyncio.timeout(HANG_TIMEOUT):
        first = await runner.send(user_id, chat_id, uuid4(), "First")
        await waiting.wait()
        second = await runner.send(user_id, other, uuid4(), "Second")
        await second_started.wait()
        answer.set()
        await answered.wait()
        latest, events = await runner.store.poll(user_id, chat_id)
        assert (latest.id, latest.status) == (first.turn_id, TurnStatus.RUNNING)
        assert [event.kind for event in events] == [EventKind.USER_MESSAGE]
        second_release.set()
        await runner.wait_idle()
    first_latest, _first_events = await runner.store.poll(user_id, chat_id)
    second_latest, _second_events = await runner.store.poll(user_id, other)
    assert (first_latest.id, first_latest.status) == (first.turn_id, TurnStatus.FINISHED)
    assert (second_latest.id, second_latest.status) == (second.turn_id, TurnStatus.FINISHED)


@pytest.mark.parametrize("error", ["person_wait_expired", "timed_out", "connection_failed"])
async def test_failed_turn_stops_remote(chat_lane, monkeypatch, error):
    runner, connection, user_id, chat_id = chat_lane
    monkeypatch.setattr(chat_connection, "PERSON_WAIT_TIMEOUT", 0)

    async def run(context, tools):
        await context.emit({"kind": EventKind.STATUS, "text": "Working"}, {"remote": "test"})
        if error == "person_wait_expired":
            await context.wait_for_person(asyncio.Event().wait())
        elif error == "timed_out":
            context.deadline.reschedule(asyncio.get_running_loop().time())
            await asyncio.Event().wait()
        else:
            raise RuntimeError("Connection failed")

    monkeypatch.setattr(connection, "run", run)
    ref = await runner.send(user_id, chat_id, uuid4(), "Hello")
    async with asyncio.timeout(HANG_TIMEOUT):
        await runner.wait_idle()
    latest, events = await runner.store.poll(user_id, chat_id)
    assert (latest.id, latest.status) == (ref.turn_id, TurnStatus.FAILED)
    assert events[-1].payload == {"code": error}
    assert connection.stopped == [{"remote": "test"}]


@pytest.mark.parametrize("output", ["text", "tool_result"])
async def test_large_output_finishes_the_turn(chat_lane, monkeypatch, output):
    runner, connection, user_id, chat_id = chat_lane
    ticks = count(step=0.51)
    monkeypatch.setattr(chat_runner, "monotonic", lambda: next(ticks))
    text = "word " * 6000

    async def run(context, tools):
        if output == "text":
            for _index in range(300):
                await context.emit({"kind": EventKind.TEXT, "text": "x"}, None)
        else:
            await context.emit(
                {"kind": EventKind.TOOL_RESULT, "call_id": "call-1", "result": {"text": text}},
                None,
            )

    monkeypatch.setattr(connection, "run", run)
    ref = await runner.send(user_id, chat_id, uuid4(), "Hello")
    async with asyncio.timeout(HANG_TIMEOUT):
        await runner.wait_idle()
    latest, events = await runner.store.poll(user_id, chat_id)
    assert (latest.id, latest.status) == (ref.turn_id, TurnStatus.FINISHED)
    kinds = Counter(event.kind for event in events)
    if output == "text":
        assert kinds[EventKind.TEXT] < 100
        assert (
            "".join(event.payload["text"] for event in events if event.kind == output) == "x" * 300
        )
    else:
        assert kinds[EventKind.TOOL_RESULT] == 1
        payload = next(event.payload for event in events if event.kind == output)
        assert payload["call_id"] == "call-1"
        assert payload["result"]["preview"].endswith("[truncated]")
