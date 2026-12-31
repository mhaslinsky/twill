import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import func, select

from app.models.chat import ChatEvent, ChatTurn, ConnectionKind, EventKind, TurnStatus
from app.services.chat_connection import ScriptedConnection
from app.services.chat_runner import ChatRunner
from app.services.chat_store import ChatStore

HANG_TIMEOUT = 20


class PausedConnection(ScriptedConnection):
    def __init__(self):
        super().__init__(enabled=True, events=({"kind": EventKind.TEXT, "text": "Reply"},))
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.histories = []
        self.stopped = []

    async def run(self, context, tools):
        self.histories.append(context.history)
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
        with pytest.raises(HTTPException) as conflict:
            await runner.send(user_id, chat_id, uuid4(), "Next")
        assert conflict.value.status_code == 409
        connection.release.set()
        await runner.wait_idle()
    status, events = await runner.store.poll(user_id, first)
    assert status == TurnStatus.FINISHED
    assert connection.histories == [[("user", "Hello")]]
    assert [event.payload["text"] for event in events if event.kind == EventKind.TEXT] == ["Reply"]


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
        assert (await store.poll(user_id, previous))[0] == TurnStatus.INTERRUPTED
        await runner.start()
    else:
        previous, _created = await store.accept(user_id, chat_id, uuid4(), "Old")
    if recovery in ("poll", "send"):
        if recovery == "send":
            assert await store.claim(previous, uuid4()) is not None
        async with store.sessions.begin() as db:
            dead = await db.get(ChatTurn, previous.turn_id)
            dead.heartbeat_at = datetime.now(UTC) - timedelta(seconds=31)
        if recovery == "poll":
            assert (await store.poll(user_id, previous))[0] == TurnStatus.INTERRUPTED
    elif recovery == "startup":
        await runner.start()
    connection.release.set()
    current = await runner.send(user_id, chat_id, uuid4(), "New")
    async with asyncio.timeout(HANG_TIMEOUT):
        await runner.wait_idle()
    assert (await store.poll(user_id, previous))[0] == TurnStatus.INTERRUPTED
    assert (await store.poll(user_id, current))[0] == TurnStatus.FINISHED
    earlier_history = [[("user", "Old")]] if recovery == "shutdown" else []
    assert connection.histories == [*earlier_history, [("user", "New")]]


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
    status, events = await runner.store.poll(user_id, ref)
    expected = TurnStatus.STOPPED if stop_wins else TurnStatus.FINISHED
    assert status == expected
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
    assert connection.stopped == []
