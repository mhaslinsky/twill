import json
from asyncio import Event, Timeout, get_running_loop, timeout
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Literal, Protocol, TypeVar, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, Field, TypeAdapter
from typing_extensions import TypedDict

from app.models.chat import EventKind

ProviderErrorCode = Literal[
    "key_refused",
    "quota_reached",
    "model_unavailable",
    "service_down",
    "bad_reply",
    "setup_missing",
    "photos_unsupported",
    "harborwall_photos_disabled",
    "harborwall_photo_chat_old",
    "harborwall_photo_chat_full",
    "harborwall_photo_size",
    "harborwall_photo_rejected",
    "harborwall_photo_busy",
]
ErrorCode = (
    ProviderErrorCode
    | Literal[
        "not_configured", "timed_out", "person_wait_expired", "connection_failed", "limit_exceeded"
    ]
)
PERSON_WAIT_TIMEOUT = 3600.0
History = list[tuple[Literal["user", "assistant"], str]]
HISTORY_BYTES = 24 * 1024
Result = TypeVar("Result")


def wire(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def selected_history(history: History) -> list[tuple[int, dict]]:
    exchanges = []
    size = 2
    for index in range(len(history) - 2, 0, -1):
        role, answer = history[index]
        previous, question = history[index - 1]
        if role != "assistant" or previous != "user":
            continue
        pair = [
            (index - 1, {"role": "user", "content": question}),
            (index, {"role": "assistant", "content": answer}),
        ]
        size += sum(len(wire(message)) + 1 for _index, message in pair)
        if size > HISTORY_BYTES:
            break
        exchanges.append(pair)
    return [message for pair in reversed(exchanges) for message in pair]


class TextEvent(TypedDict):
    kind: Literal[EventKind.TEXT]
    text: str


class ToolCall(TypedDict):
    kind: Literal[EventKind.TOOL_CALL]
    call_id: str
    name: str
    arguments: dict


class ToolResult(TypedDict):
    kind: Literal[EventKind.TOOL_RESULT]
    call_id: str
    result: dict


class Question(TypedDict):
    kind: Literal[EventKind.QUESTION]
    text: str


class Card(TypedDict):
    kind: Literal[EventKind.CARD]
    card: dict


class Status(TypedDict):
    kind: Literal[EventKind.STATUS]
    text: str


class UserMessage(TypedDict):
    kind: Literal[EventKind.USER_MESSAGE]
    text: str


class TurnDone(TypedDict):
    kind: Literal[EventKind.TURN_DONE]
    status: Literal["finished", "stopped", "interrupted"]


class ErrorEvent(TypedDict):
    kind: Literal[EventKind.ERROR]
    code: ErrorCode


ConnectionEvent = Annotated[
    TextEvent | ToolCall | ToolResult | Question | Card | Status, Field(discriminator="kind")
]
ChatEventData = Annotated[
    TextEvent
    | ToolCall
    | ToolResult
    | Question
    | Card
    | Status
    | UserMessage
    | TurnDone
    | ErrorEvent,
    Field(discriminator="kind"),
]
connection_event = TypeAdapter(ConnectionEvent)


@dataclass(frozen=True)
class BoundTool:
    description: str
    arguments: type[BaseModel]
    run: Callable[[dict], Awaitable[dict]]


Tools = dict[str, BoundTool]


@dataclass
class SavedTurn:
    turn_id: UUID
    user_id: UUID
    address: str | None
    state: dict
    photos: dict[int, list[bytes]] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class SavedConversation:
    user_id: UUID
    address: str | None
    state: dict


@runtime_checkable
class DeletesConversation(Protocol):
    delete_timeout: float

    async def delete(self, conversation: SavedConversation) -> None: ...


class PersonWaitExpired(Exception):
    pass


class ConnectionNotConfigured(Exception):
    pass


class TurnLimitExceeded(Exception):
    pass


class ProviderError(Exception):
    def __init__(self, code: ProviderErrorCode, *, http_status: int | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status


@dataclass
class RunContext:
    turn: SavedTurn
    history: History
    stop: Event
    emit: Callable[[ConnectionEvent | None, dict | None], Awaitable[None]]
    deadline: Timeout
    release_slot: Callable[[], None]
    acquire_slot: Callable[[], Awaitable[None]]
    starting: Event = field(default_factory=Event)

    async def wait_for_person(self, reply: Awaitable[Result]) -> Result:
        loop = get_running_loop()
        expiry = self.deadline.when()
        assert expiry is not None
        remaining = expiry - loop.time()
        self.deadline.reschedule(None)
        self.release_slot()
        try:
            async with timeout(PERSON_WAIT_TIMEOUT):
                result = await reply
        except TimeoutError as error:
            raise PersonWaitExpired from error
        await self.acquire_slot()
        self.deadline.reschedule(loop.time() + remaining)
        return result


class ChatConnection(Protocol):
    time_limit: float

    async def run(self, context: RunContext, tools: Tools) -> None: ...

    async def stop(self, turn: SavedTurn) -> None: ...


class ScriptedConnection:
    time_limit = 60.0

    def __init__(self, *, enabled: bool, events: tuple[ConnectionEvent, ...] = ()) -> None:
        if not enabled:
            raise ValueError("Scripted chat requires the test setting")
        self.events = events

    async def run(self, context: RunContext, tools: Tools) -> None:
        for event in self.events:
            if context.stop.is_set():
                return
            await context.emit(event, None)
            if event["kind"] == EventKind.TOOL_CALL:
                tool = tools.get(event["name"])
                result = await tool.run(event["arguments"]) if tool else {"error": "unknown_tool"}
                if context.stop.is_set():
                    return
                await context.emit(
                    {"kind": EventKind.TOOL_RESULT, "call_id": event["call_id"], "result": result},
                    None,
                )

    async def stop(self, turn: SavedTurn) -> None:
        pass
