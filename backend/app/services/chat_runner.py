import asyncio
import json
import logging
from bisect import bisect_right
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from time import monotonic
from uuid import UUID, uuid4

from sqlalchemy import select

from app.models.chat import ChatRemoteDeletion, ConnectionKind, EventKind, TurnStatus
from app.services.chat_connection import (
    ChatConnection,
    ConnectionEvent,
    ConnectionNotConfigured,
    DeletesConversation,
    ErrorCode,
    PersonWaitExpired,
    ProviderError,
    RunContext,
    SavedConversation,
    TurnLimitExceeded,
    connection_event,
)
from app.services.chat_photos import PreparedChatPhoto
from app.services.chat_store import MAX_EVENT_BYTES, ChatStore, RemoteAction, TurnRef
from app.services.chat_tools import bind_tools

logger = logging.getLogger(__name__)
MAX_RUNNING = 4
MAX_EVENTS = 256
TEXT_INTERVAL = 0.5
TEXT_INTERVAL_STEP = 16
TRUNCATED = " [truncated]"
HEARTBEAT_INTERVAL = 1.0
STOP_TIMEOUT = 2.0
SHUTDOWN_TIMEOUT = 3.0
DELETION_POLL_INTERVAL = 30.0
DELETION_INITIAL_DELAY = timedelta(seconds=30)
DELETION_MAX_DELAY = timedelta(hours=1)
DELETION_ALERT_AFTER = timedelta(days=1)


class TurnClosed(Exception):
    pass


def event_size(payload: dict) -> int:
    return len(json.dumps(payload, ensure_ascii=False).encode())


def truncate(text: str, payload: Callable[[str], dict]) -> str:
    length = bisect_right(
        range(len(text) + 1),
        MAX_EVENT_BYTES,
        key=lambda length: event_size(payload(text[:length] + TRUNCATED)),
    )
    return text[: max(0, length - 1)] + TRUNCATED


@dataclass
class Job:
    ref: TurnRef
    run_id: UUID = field(default_factory=uuid4)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    starting: asyncio.Event = field(default_factory=asyncio.Event)
    model: asyncio.Task[None] | None = None
    writing: bool = False
    holds_slot: bool = True


class TurnOutput:
    def __init__(self, store: ChatStore, job: Job) -> None:
        self.store, self.job = store, job
        self.pending = ""
        self.next_text = 0.0
        self.count = 0
        self.text_count = 0
        self.text_truncated = False

    async def _append(self, kind: EventKind | None, payload: dict, state: dict | None) -> None:
        if (
            (kind is not None and self.count >= MAX_EVENTS - 3)
            or event_size(payload) > MAX_EVENT_BYTES
            or (state is not None and event_size(state) > MAX_EVENT_BYTES)
        ):
            raise TurnLimitExceeded
        self.job.writing = True
        try:
            appended = await self.store.append(self.job.ref, self.job.run_id, kind, payload, state)
        finally:
            self.job.writing = False
        if not appended:
            raise TurnClosed
        if kind is not None:
            self.count += 1

    async def _flush(self, state: dict | None = None) -> None:
        await self._append(EventKind.TEXT, {"text": self.pending}, state)
        self.pending = ""
        self.text_count += 1
        self.next_text = monotonic() + TEXT_INTERVAL * 2 ** (self.text_count // TEXT_INTERVAL_STEP)

    async def emit(self, event: ConnectionEvent | None, state: dict | None = None) -> None:
        if event is None:
            await self._append(None, {}, state)
            return
        payload = connection_event.validate_python(event)
        kind = payload.pop("kind")
        if "text" in payload:
            payload["text"] = payload["text"].replace("\x00", "")
        if kind == EventKind.TEXT:
            if not self.text_truncated:
                combined = self.pending + payload["text"]
                if event_size({"text": combined}) > MAX_EVENT_BYTES:
                    if self.pending and self.count < MAX_EVENTS - 3:
                        await self._flush()
                        combined = payload["text"]
                    if event_size({"text": combined}) > MAX_EVENT_BYTES:
                        combined = truncate(combined, lambda text: {"text": text})
                        self.text_truncated = True
                self.pending = combined
            if state is not None or (
                self.pending and self.count < MAX_EVENTS - 3 and monotonic() >= self.next_text
            ):
                await self._flush(state)
        else:
            if self.pending and self.count < MAX_EVENTS - 4:
                await self._flush()
            if kind == EventKind.TOOL_RESULT and event_size(payload) > MAX_EVENT_BYTES:

                def preview(text: str) -> dict:
                    return {"call_id": payload["call_id"], "result": {"preview": text}}

                result = json.dumps(payload["result"], ensure_ascii=False)
                payload = preview(truncate(result, preview))
            await self._append(kind, payload, state)


class ChatRunner:
    def __init__(
        self,
        store: ChatStore,
        connections: dict[ConnectionKind, ChatConnection],
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store, self.connections = store, connections
        self.clock = clock or (lambda: datetime.now(UTC))
        self.store.clean_remote = self._clean_remote
        self.pending: dict[TurnRef, None] = {}
        self.running: dict[asyncio.Task, Job] = {}
        self.resuming: dict[UUID, tuple[Job, asyncio.Future[None]]] = {}
        self.idle = asyncio.Event()
        self.idle.set()
        self.monitor: asyncio.Task[None] | None = None
        self.deletion_monitor: asyncio.Task[None] | None = None
        self.deletion_lock = asyncio.Lock()
        self.admission = asyncio.Lock()
        self.accepting: set[asyncio.Task[TurnRef]] = set()

    async def start(self) -> None:
        await self.store.interrupt_all()
        self.monitor = asyncio.create_task(self._heartbeat(), name="chat-heartbeat")
        self.deletion_monitor = asyncio.create_task(self._deletion_loop(), name="chat-deletions")

    async def send(
        self,
        user_id: UUID,
        chat_id: UUID,
        message_id: UUID,
        message: str,
        photos: tuple[bytes | PreparedChatPhoto, ...] = (),
        *,
        photo_state: dict | None = None,
    ) -> TurnRef:
        task = asyncio.create_task(
            self._send(user_id, chat_id, message_id, message, photos, photo_state)
        )
        self.accepting.add(task)
        task.add_done_callback(self._accepted)
        return await asyncio.shield(task)

    def _accepted(self, task: asyncio.Task[TurnRef]) -> None:
        self.accepting.discard(task)
        if not task.cancelled():
            task.exception()

    async def _send(
        self,
        user_id: UUID,
        chat_id: UUID,
        message_id: UUID,
        message: str,
        photos: tuple[bytes | PreparedChatPhoto, ...],
        photo_state: dict | None,
    ) -> TurnRef:
        async with self.admission:
            if self.monitor is None:
                raise RuntimeError("Chat runner is closed")
            ref, created = await self.store.accept(
                user_id, chat_id, message_id, message, photos, photo_state=photo_state
            )
            if created:
                self.idle.clear()
                self.pending[ref] = None
                self._start_ready()
            return ref

    async def wait_idle(self) -> None:
        await self.idle.wait()

    async def close(self) -> None:
        monitor, self.monitor = self.monitor, None
        if monitor is None:
            return
        try:
            async with asyncio.timeout(SHUTDOWN_TIMEOUT):
                async with self.admission:
                    tasks = [monitor, *self.running]
                    if self.deletion_monitor is not None:
                        tasks.append(self.deletion_monitor)
                        self.deletion_monitor = None
                    for task in tasks:
                        task.cancel()
                    self.pending.clear()
                await self.store.interrupt_all()
                await self.store.drain_stops()
                await asyncio.wait(tasks)
        except TimeoutError:
            logger.error("Chat shutdown timed out")

    def _release_slot(self, job: Job) -> None:
        job.holds_slot = False
        self._start_ready()

    async def _acquire_slot(self, job: Job) -> None:
        ready = asyncio.get_running_loop().create_future()
        self.resuming[job.run_id] = job, ready
        self._start_ready()
        try:
            await ready
        finally:
            self.resuming.pop(job.run_id, None)

    def _start_ready(self) -> None:
        occupied = sum(job.holds_slot for job in self.running.values())
        while self.monitor is not None and occupied < MAX_RUNNING:
            if self.resuming:
                run_id = next(iter(self.resuming))
                job, ready = self.resuming.pop(run_id)
                if not ready.cancelled():
                    job.holds_slot = True
                    ready.set_result(None)
                    occupied += 1
                continue
            if not self.pending:
                break
            ref = next(iter(self.pending))
            del self.pending[ref]
            job = Job(ref)
            task = asyncio.create_task(self._run(job), name="chat-turn")
            self.running[task] = job
            occupied += 1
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
                            if not job.writing and not job.starting.is_set():
                                model.cancel()
                self._start_ready()
            except Exception:
                logger.exception("Chat heartbeat failed")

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
            context = RunContext(
                saved,
                history,
                job.stop,
                output.emit,
                deadline,
                lambda: self._release_slot(job),
                lambda: self._acquire_slot(job),
                job.starting,
            )
            try:
                async with deadline:
                    tools = bind_tools(
                        self.store.sessions,
                        saved.user_id,
                        output.emit,
                        chat_id=job.ref.chat_id,
                        connection_kind=kind,
                    )
                    job.model = asyncio.create_task(connection.run(context, tools))
                    await job.model
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise
                status = TurnStatus.STOPPED
            except TurnClosed:
                status = TurnStatus.STOPPED
            except TurnLimitExceeded:
                error = "limit_exceeded"
            except ConnectionNotConfigured:
                error = "not_configured"
            except ProviderError as failure:
                error = failure.code
            except PersonWaitExpired:
                error = "person_wait_expired"
            except TimeoutError:
                error = "timed_out"
            except Exception:
                error = "connection_failed"
        if error is not None:
            status = TurnStatus.FAILED
        await self.store.settle(job.ref, job.run_id, status, output.pending, error)

    async def _clean_remote(self, snapshot: RemoteAction) -> None:
        kind, saved = snapshot
        if isinstance(saved, SavedConversation):
            try:
                await self._retry_deletions(self.clock())
            except Exception:
                logger.warning("Chat deletion retry failed")
            return
        connection = self.connections.get(kind)
        if connection is not None:
            try:
                async with asyncio.timeout(STOP_TIMEOUT):
                    await connection.stop(saved)
            except Exception:
                logger.warning("Chat connection cleanup failed")

    async def _deletion_loop(self) -> None:
        while True:
            try:
                await self._retry_deletions(self.clock())
            except Exception:
                logger.warning("Chat deletion retry failed")
            await asyncio.sleep(DELETION_POLL_INTERVAL)

    async def _retry_deletions(self, now: datetime) -> None:
        async with self.deletion_lock:
            await self._deliver_deletions(now)

    async def _deliver_deletions(self, now: datetime) -> None:
        while True:
            async with self.store.sessions.begin() as db:
                pending = await db.scalar(
                    select(ChatRemoteDeletion)
                    .where(ChatRemoteDeletion.next_attempt <= now)
                    .order_by(ChatRemoteDeletion.next_attempt, ChatRemoteDeletion.id)
                    .with_for_update(skip_locked=True)
                    .limit(1)
                )
                if pending is None:
                    return
                connection = self.connections.get(ConnectionKind.HARBORWALL)
                try:
                    if not isinstance(connection, DeletesConversation):
                        raise ConnectionNotConfigured
                    saved = SavedConversation(pending.user_id, pending.address, pending.state)
                    async with asyncio.timeout(connection.delete_timeout):
                        await connection.delete(saved)
                except Exception:
                    pending.attempts += 1
                    delay = DELETION_INITIAL_DELAY * 2 ** min(pending.attempts - 1, 7)
                    pending.next_attempt = now + min(delay, DELETION_MAX_DELAY)
                    if not pending.alerted and now - pending.created_at >= DELETION_ALERT_AFTER:
                        pending.alerted = True
                        logger.error("Chat deletion has failed for a day")
                    else:
                        logger.warning("Chat deletion failed")
                else:
                    await db.delete(pending)
