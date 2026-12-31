import asyncio
import json
import logging
from dataclasses import dataclass, field
from uuid import UUID, uuid4

from app.models.chat import ConnectionKind, EventKind, TurnStatus
from app.services.chat_connection import (
    ChatConnection,
    ConnectionEvent,
    ErrorCode,
    RunContext,
    Tools,
    connection_event,
)
from app.services.chat_store import MAX_EVENT_BYTES, ChatStore, TurnRef

logger = logging.getLogger(__name__)
MAX_RUNNING = 4
MAX_EVENTS = 256
TEXT_INTERVAL = 0.5
HEARTBEAT_INTERVAL = 1.0
STOP_TIMEOUT = 2.0
SHUTDOWN_TIMEOUT = 3.0


class EventLimitExceeded(Exception):
    pass


class TurnClosed(Exception):
    pass


@dataclass
class Job:
    ref: TurnRef
    run_id: UUID = field(default_factory=uuid4)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    model: asyncio.Task[None] | None = None
    writing: bool = False


class TurnOutput:
    def __init__(self, store: ChatStore, job: Job) -> None:
        self.store, self.job = store, job
        self.pending = ""
        self.next_text = 0.0
        self.count = 0

    async def _append(self, kind: EventKind, payload: dict, state: dict | None) -> None:
        if (
            self.count >= MAX_EVENTS - 3
            or len(json.dumps(payload, ensure_ascii=False).encode()) > MAX_EVENT_BYTES
            or (state is not None and len(json.dumps(state).encode()) > MAX_EVENT_BYTES)
        ):
            raise EventLimitExceeded
        self.job.writing = True
        try:
            appended = await self.store.append(self.job.ref, self.job.run_id, kind, payload, state)
        finally:
            self.job.writing = False
        if not appended:
            raise TurnClosed
        self.count += 1

    async def _flush(self, state: dict | None = None) -> None:
        loop = asyncio.get_running_loop()
        delay = self.next_text - loop.time()
        if delay > 0:
            await asyncio.sleep(delay)
        await self._append(EventKind.TEXT, {"text": self.pending}, state)
        self.pending = ""
        self.next_text = loop.time() + TEXT_INTERVAL

    async def emit(self, event: ConnectionEvent, state: dict | None = None) -> None:
        payload = connection_event.validate_python(event)
        kind = payload.pop("kind")
        if kind == EventKind.TEXT:
            combined = self.pending + payload["text"]
            if len(json.dumps({"text": combined}, ensure_ascii=False).encode()) > MAX_EVENT_BYTES:
                if self.pending:
                    await self._flush()
                combined = payload["text"]
                if (
                    len(json.dumps({"text": combined}, ensure_ascii=False).encode())
                    > MAX_EVENT_BYTES
                ):
                    raise EventLimitExceeded
            self.pending = combined
            if state is not None or asyncio.get_running_loop().time() >= self.next_text:
                await self._flush(state)
        else:
            if self.pending:
                await self._flush()
            await self._append(kind, payload, state)


class ChatRunner:
    def __init__(
        self,
        store: ChatStore,
        connections: dict[ConnectionKind, ChatConnection],
        tools: Tools | None = None,
    ) -> None:
        self.store, self.connections = store, connections
        self.tools = {} if tools is None else tools
        self.pending: dict[TurnRef, None] = {}
        self.running: dict[asyncio.Task, Job] = {}
        self.idle = asyncio.Event()
        self.idle.set()
        self.monitor: asyncio.Task[None] | None = None
        self.admission = asyncio.Lock()

    async def start(self) -> None:
        await self.store.interrupt_all()
        self.monitor = asyncio.create_task(self._heartbeat(), name="chat-heartbeat")

    async def send(self, user_id: UUID, chat_id: UUID, message_id: UUID, message: str) -> TurnRef:
        async with self.admission:
            if self.monitor is None:
                raise RuntimeError("Chat runner is closed")
            ref, created = await self.store.accept(user_id, chat_id, message_id, message)
            if created:
                self.idle.clear()
                self.pending[ref] = None
                self._start_ready()
            return ref

    async def wait_idle(self) -> None:
        await self.idle.wait()

    async def close(self) -> None:
        try:
            async with asyncio.timeout(SHUTDOWN_TIMEOUT):
                async with self.admission:
                    monitor, self.monitor = self.monitor, None
                    if monitor is None:
                        return
                    tasks = [monitor, *self.running]
                    for task in tasks:
                        task.cancel()
                    self.pending.clear()
                await self.store.interrupt_all()
                await asyncio.wait(tasks)
        except TimeoutError:
            logger.error("Chat shutdown timed out")

    def _start_ready(self) -> None:
        while self.monitor is not None and self.pending and len(self.running) < MAX_RUNNING:
            ref = next(iter(self.pending))
            del self.pending[ref]
            job = Job(ref)
            task = asyncio.create_task(self._run(job), name="chat-turn")
            self.running[task] = job
            task.add_done_callback(self._completed)
        if not self.pending and not self.running:
            self.idle.set()

    def _completed(self, task: asyncio.Task) -> None:
        del self.running[task]
        if not task.cancelled() and task.exception() is not None:
            logger.error("Chat turn database operation failed")
        self._start_ready()

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_INTERVAL)
            try:
                for ref in tuple(self.pending):
                    if ref in self.pending and await self.store.heartbeat(ref, None) is None:
                        self.pending.pop(ref, None)
                for job in tuple(self.running.values()):
                    model = job.model
                    if model is not None and not model.done():
                        stopped = await self.store.heartbeat(job.ref, job.run_id)
                        if stopped is not False:
                            job.stop.set()
                            if not job.writing:
                                model.cancel()
                self._start_ready()
            except Exception:
                logger.error("Chat heartbeat failed")

    async def _run(self, job: Job) -> None:
        claim = await self.store.claim(job.ref, job.run_id)
        if claim is None:
            return
        kind, saved, history = claim
        connection = self.connections.get(kind)
        output = TurnOutput(self.store, job)
        error: ErrorCode | None = None
        status = TurnStatus.FINISHED
        if connection is None:
            error = "not_configured"
        else:
            deadline = asyncio.timeout(connection.time_limit)
            context = RunContext(saved, history, job.stop, output.emit, deadline)
            try:
                async with deadline:
                    job.model = asyncio.create_task(connection.run(context, self.tools))
                    await job.model
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                status = TurnStatus.STOPPED
            except TurnClosed:
                status = TurnStatus.STOPPED
            except EventLimitExceeded:
                error = "limit_exceeded"
            except TimeoutError:
                error = "timed_out"
            except Exception:
                error = "connection_failed"
        if error is not None:
            status = TurnStatus.FAILED
        stopped = await self.store.settle(job.ref, job.run_id, status, output.pending, error)
        if connection is not None and stopped is not None:
            try:
                async with asyncio.timeout(STOP_TIMEOUT):
                    await connection.stop(stopped)
            except Exception:
                logger.warning("Chat connection stop failed")
