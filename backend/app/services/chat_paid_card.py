import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import cast, func, select, update
from sqlalchemy.dialects.postgresql import JSONB, array

from app.models.chat import ChatEvent, EventKind
from app.services.preview_service import finish_before_cancel

logger = logging.getLogger(__name__)
MAX_RUNNING_CARDS = 4
OTHER_STEPS_SECONDS = 60
SETTLEMENT_GRACE = timedelta(minutes=1)


def paid_failure(kind, reason, may_have_paid):
    return {"kind": kind, "status": "failed", "reason": reason, "may_have_paid": may_have_paid}


def running_card_update(event_id):
    return (
        update(ChatEvent)
        .where(ChatEvent.id == event_id, ChatEvent.payload["result"]["status"].astext == "running")
        .returning(ChatEvent.id)
    )


async def end_paid_card(db, event_id, result) -> bool:
    updated = await db.scalar(
        running_card_update(event_id).values(
            payload=ChatEvent.payload.op("||")(cast({"result": result}, JSONB))
        )
    )
    return updated is not None


async def mark_paid_attempt(db, event_id) -> bool:
    return (
        await db.scalar(
            running_card_update(event_id).values(
                payload=func.jsonb_set(
                    ChatEvent.payload, array(["result", "may_have_paid"]), cast(True, JSONB)
                )
            )
        )
        is not None
    )


async def paid_card_is_running(db, event_id) -> bool:
    status = await db.scalar(
        select(ChatEvent.payload["result"]["status"].astext).where(ChatEvent.id == event_id)
    )
    return status == "running"


async def interrupt_paid_cards(db, kind):
    await db.execute(
        update(ChatEvent)
        .where(
            ChatEvent.kind == EventKind.CARD,
            ChatEvent.payload["card"]["kind"].astext == kind,
            ChatEvent.payload["result"]["status"].astext == "running",
        )
        .values(
            payload=ChatEvent.payload.op("||")(
                func.jsonb_set(
                    cast({"result": paid_failure(kind, "interrupted", True)}, JSONB),
                    array(["result", "may_have_paid"]),
                    func.coalesce(ChatEvent.payload["result"]["may_have_paid"], cast(True, JSONB)),
                )
            )
        )
    )


def paid_card_result(kind, result, timeout):
    if result and result["status"] == "running":
        started_at = (
            datetime.fromisoformat(result["started_at"]) if "started_at" in result else None
        )
        if started_at is None or datetime.now(UTC) - started_at > (
            timedelta(seconds=timeout) + SETTLEMENT_GRACE
        ):
            return paid_failure(kind, "interrupted", result.get("may_have_paid", True))
    return result or {"result": None, "day_logged": False}


async def start_paid_card(
    db,
    user,
    event,
    card,
    runner,
    run,
    kind,
    *,
    may_have_paid,
    refusal=None,
    timeout_seconds: int | None = None,
):
    if runner is None:
        result = paid_failure(kind, "interrupted", False)
        event.payload = {**event.payload, "result": result}
        await finish_before_cancel(db.commit())
        return result

    async def launch():
        async with runner.admission:
            if not runner.accepting:
                result = paid_failure(kind, "interrupted", False)
            elif refusal is not None and (reason := await refusal()) is not None:
                result = paid_failure(kind, reason, False)
            elif len(runner.tasks) >= MAX_RUNNING_CARDS:
                result = paid_failure(kind, "busy", False)
            else:
                result = {
                    "kind": kind,
                    "status": "running",
                    "may_have_paid": may_have_paid,
                    "started_at": datetime.now(UTC).isoformat(),
                }
                if timeout_seconds is not None:
                    result["timeout_seconds"] = timeout_seconds
            user_id, event_id = user.id, event.id
            event.payload = {**event.payload, "result": result}
            await db.commit()
            if result["status"] == "running":
                await runner.start_task(event_id, run, user_id, card)
            return result

    return await finish_before_cancel(launch())


class PaidCardRunner:
    def __init__(self, sessions):
        self.sessions = sessions
        self.accepting = True
        self.admission = asyncio.Lock()
        self.tasks: dict[int, asyncio.Task] = {}

    async def close(self):
        from app.services.chat_runner import SHUTDOWN_TIMEOUT

        self.accepting = False
        try:
            async with asyncio.timeout(SHUTDOWN_TIMEOUT):
                async with self.admission:
                    tasks = tuple(self.tasks.values())
                    for task in tasks:
                        task.cancel()
                if tasks:
                    await asyncio.wait(tasks)
        except TimeoutError:
            logger.error("Paid chat card shutdown timed out")

    async def start_task(self, event_id, run, *arguments):
        started = asyncio.Event()
        task = asyncio.create_task(run(event_id, *arguments, started))
        self.tasks[event_id] = task
        task.add_done_callback(lambda _task: self.tasks.pop(event_id))
        await started.wait()
