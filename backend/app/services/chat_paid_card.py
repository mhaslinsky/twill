import asyncio
import logging

from sqlalchemy import cast, update
from sqlalchemy.dialects.postgresql import JSONB

from app.models.chat import ChatEvent, EventKind

logger = logging.getLogger(__name__)
MAX_RUNNING_CARDS = 4


def paid_failure(kind, reason, may_have_paid):
    return {"kind": kind, "status": "failed", "reason": reason, "may_have_paid": may_have_paid}


async def end_paid_card(db, event_id, result) -> bool:
    updated = await db.scalar(
        update(ChatEvent)
        .where(ChatEvent.id == event_id, ChatEvent.payload["result"]["status"].astext == "running")
        .values(payload=ChatEvent.payload.op("||")(cast({"result": result}, JSONB)))
        .returning(ChatEvent.id)
    )
    return updated is not None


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
                cast({"result": paid_failure(kind, "interrupted", True)}, JSONB)
            )
        )
    )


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
