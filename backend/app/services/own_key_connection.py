import base64
import json
import re
from asyncio import CancelledError
from dataclasses import dataclass
from datetime import UTC, date, datetime
from enum import Enum
from time import monotonic
from typing import Literal

import httpx
from cryptography.fernet import MultiFernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.chat import ConnectionKind, EventKind
from app.models.chat_connection import ChatConnection
from app.models.user import User
from app.services.ai_telemetry_service import record_own_key_call
from app.services.chat_connection import (
    HISTORY_BYTES,
    ConnectionNotConfigured,
    History,
    ProviderError,
    ProviderErrorCode,
    RunContext,
    SavedTurn,
    Tools,
    TurnLimitExceeded,
    selected_history,
    wire,
)
from app.services.chat_secrets import open_key
from app.services.pinned_ai import InvalidPinnedReply, PinnedClient, normalize_address
from app.utils.prompts import load_prompt
from app.utils.timezone import resolve_timezone

MAX_CALLS = 8
MAX_LOOKUPS = 16
OUTPUT_TOKENS = 4_000
TURN_BYTES = 560 * 1024
REPLY_BYTES = 128 * 1024
TOOL_ENVELOPE_BYTES = REPLY_BYTES + HISTORY_BYTES
ARGUMENT_BYTES = 8 * 1024
JSON_NUL = re.compile(rb"(?<!\\)(?:\\\\)*\\u0000")


def compact_schema(schema: dict) -> None:
    schema.pop("title", None)
    if "default" in schema and schema["default"] is None:
        del schema["default"]
    for key in ("properties", "patternProperties", "$defs"):
        for child in schema.get(key, {}).values():
            compact_schema(child)
    for key in ("items", "additionalProperties", "not", "if", "then", "else"):
        child = schema.get(key)
        if isinstance(child, dict):
            compact_schema(child)
    for key in ("anyOf", "allOf", "oneOf", "prefixItems"):
        for child in schema.get(key, []):
            compact_schema(child)


def history_messages(history: History) -> list[dict]:
    return [message for _index, message in selected_history(history)]


@dataclass(frozen=True)
class Lookup:
    call_id: str
    name: str
    arguments: dict | None

    def result(self, result: dict) -> dict:
        return {"role": "tool", "tool_call_id": self.call_id, "content": wire(result).decode()}


@dataclass(frozen=True)
class TextReply:
    text: str
    truncated: bool = False


@dataclass(frozen=True)
class ToolReply:
    message: dict
    lookups: list[Lookup]

    def tool_messages(self) -> list[dict]:
        return [
            self.message,
            *(lookup.result({"error": "limit_exceeded"}) for lookup in self.lookups),
        ]


def arguments_object(value: object) -> dict | None:
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            if isinstance(decoded, dict):
                encoded = wire(decoded)
                if len(encoded) <= ARGUMENT_BYTES and not JSON_NUL.search(encoded):
                    return decoded
        except (ValueError, RecursionError):
            pass
    return None


def parse_reply(payload: object, final: bool) -> TextReply | ToolReply:
    try:
        choice = payload["choices"][0]
        message = choice["message"]
        text = message.get("content")
        if text is None:
            text = ""
        if not isinstance(text, str):
            raise ValueError
        text.encode()
        text = text.replace("\x00", "")
        if choice.get("finish_reason") == "length":
            return TextReply(text if text.strip() else "", truncated=True)
        if final:
            if not text.strip():
                raise ValueError
            return TextReply(text)
        calls = message.get("tool_calls", [])
        if calls is None:
            calls = []
        if not isinstance(calls, list):
            raise ValueError
        lookups = []
        cleaned_calls = []
        ids = set()
        for call in calls:
            call_id, function = call["id"], call["function"]
            name = function["name"]
            if (
                call["type"] != "function"
                or not isinstance(call_id, str)
                or not isinstance(name, str)
                or not call_id
                or not name
                or "\x00" in call_id
                or "\x00" in name
                or call_id in ids
                or len(wire([call_id, name])) > ARGUMENT_BYTES
            ):
                raise ValueError
            ids.add(call_id)
            arguments = arguments_object(function.get("arguments"))
            lookups.append(Lookup(call_id, name, arguments))
            cleaned_calls.append(
                {**call, "function": {**function, "arguments": wire(arguments or {}).decode()}}
            )
        if cleaned_calls:
            assistant = {"role": "assistant", **message, "tool_calls": cleaned_calls}
            reply = ToolReply(assistant, lookups)
            if len(wire(reply.tool_messages())) > TOOL_ENVELOPE_BYTES:
                raise ValueError
            return reply
        if not text.strip():
            raise ValueError
        return TextReply(text)
    except (IndexError, KeyError, TypeError, AttributeError, ValueError, RecursionError):
        raise ProviderError("bad_reply") from None


def response_error(status: int, error: object) -> ProviderErrorCode:
    if status in (401, 403):
        return "key_refused"
    if status in (402, 429):
        return "quota_reached"
    if status == 404 or (
        isinstance(error, dict) and error.get("code") in ("model_not_found", "model_unavailable")
    ):
        return "model_unavailable"
    return "service_down" if status >= 500 or 300 <= status < 400 else "bad_reply"


def rejects_max_tokens(error: object) -> bool:
    if not isinstance(error, dict):
        return False
    message = error.get("message")
    return error.get("param") == "max_tokens" or (
        isinstance(message, str) and re.search(r"\bmax_tokens\b", message) is not None
    )


def rejects_photos(error: object) -> bool:
    text = error.get("message") if isinstance(error, dict) else error
    if not isinstance(text, str):
        return False
    return bool(
        re.search(
            r"no endpoints found that support image input"
            r"|unknown variant\s+[`'\"]?image_url[`'\"]?,?\s+expected\s+[`'\"]?text"
            r"|(?:does not|doesn't|do not|don't|cannot|can't|not) support\s+(?:image_url|images?|photos?|vision|multimodal)\b"
            r"|(?:image(?:s| input)?|photo(?:s| input)?|vision|multimodal)\s+(?:is|are)\s+(?:not supported|unsupported)\b"
            r"|unsupported\s+(?:image|photo|vision|multimodal)\b",
            text,
            re.IGNORECASE,
        )
    )


class RetryWithoutPhotos(Enum):
    RETRY = "retry"


class OwnKeyConnection:
    time_limit = 180.0

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], cipher: MultiFernet | None
    ) -> None:
        self.sessions = sessions
        self.cipher = cipher

    async def run(self, context: RunContext, tools: Tools) -> None:
        turn = context.turn
        async with self.sessions() as db:
            query = (
                select(ChatConnection, User.timezone)
                .join(User, User.id == ChatConnection.user_id)
                .where(
                    ChatConnection.user_id == turn.user_id,
                    ChatConnection.kind == ConnectionKind.OWN_KEY.value,
                )
            )
            saved = (await db.execute(query)).one_or_none()
            if saved is None or saved[0].address != turn.address:
                raise ConnectionNotConfigured
            row, timezone = saved
            key, _ = open_key(row, self.cipher)
            if key is None:
                raise ConnectionNotConfigured
            address, model = row.address, row.model
        today = datetime.now(UTC).astimezone(resolve_timezone(timezone)).date()
        try:
            base = normalize_address(address)
            client = await PinnedClient.connect(base, private=False, timeout=self.time_limit)
        except (httpx.HTTPError, ValueError):
            raise ProviderError("service_down") from None
        url = base.copy_with(raw_path=base.raw_path.rstrip(b"/") + b"/chat/completions")
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        async with client:
            await self._answer(context, tools, client, url, headers, model, today)

    async def _answer(
        self,
        context: RunContext,
        tools: Tools,
        client: PinnedClient,
        url: httpx.URL,
        headers: dict[str, str],
        model: str,
        today: date,
    ) -> None:
        prompt = load_prompt("chat").rstrip() + f"\nToday is {today:%A}, {today.isoformat()}."
        system = {"role": "system", "content": prompt}
        current_text = context.history[-1][1]
        current = {"role": "user", "content": current_text if current_text.strip() else "[photo]"}
        selected = selected_history(context.history)
        history = [message for _index, message in selected]
        photo_messages: list[tuple[dict, list[bytes], str]] = []
        for history_index, message in selected:
            original_text = message["content"]
            if message["role"] == "user" and not original_text.strip():
                message["content"] = "[photo]"
            if history_index in context.turn.photos:
                photo_messages.append((message, context.turn.photos[history_index], original_text))
        if len(context.history) - 1 in context.turn.photos:
            photo_messages.append(
                (current, context.turn.photos[len(context.history) - 1], current_text)
            )
        current_has_photos = any(entry is current for entry, _photos, _text in photo_messages)
        rounds: list[list[dict]] = []
        compact_round: list[dict] = []
        schemas = [
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": tool.description,
                    "parameters": tool.arguments.model_json_schema(),
                },
            }
            for name, tool in tools.items()
        ]
        for schema in schemas:
            compact_schema(schema["function"]["parameters"])
        token_field = "max_tokens"
        remaining = TURN_BYTES
        lookups_left = MAX_LOOKUPS

        def request(messages: list[dict], final: bool) -> bytes:
            return wire(
                {
                    "model": model,
                    "messages": messages,
                    "stream": False,
                    "tools": schemas,
                    "tool_choice": "none" if final else "auto",
                    token_field: OUTPUT_TOKENS,
                }
            )

        # Keep room for a final request with every ID from the next tool reply.
        reserve = len(request([system, current], True)) + TOOL_ENVELOPE_BYTES + 32
        for number in range(1, MAX_CALLS + 1):
            if context.stop.is_set():
                return
            messages = [system, *history, current, *(part for group in rounds for part in group)]
            body = request(messages, False)
            final = number == MAX_CALLS or not lookups_left or len(body) + reserve > remaining
            if final:
                body = request(messages, True)
                while len(body) > remaining and (history or len(rounds) > 1):
                    if history:
                        del history[:2]
                    else:
                        rounds.pop(0)
                    messages = [
                        system,
                        *history,
                        current,
                        *(part for group in rounds for part in group),
                    ]
                    body = request(messages, True)
                if len(body) > remaining:
                    messages = [system, current, *compact_round]
                    body = request(messages, True)
            if len(body) > remaining:
                raise ProviderError("bad_reply")
            remaining -= len(body)
            image_messages = []
            for message in messages:
                attachment = next(
                    (
                        (photos, original)
                        for entry, photos, original in photo_messages
                        if entry is message
                    ),
                    None,
                )
                photos, original_text = attachment if attachment else ([], "")
                if photos:
                    content = [
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/jpeg;base64,"
                                + base64.b64encode(photo).decode("ascii")
                            },
                        }
                        for photo in photos
                    ]
                    if original_text.strip():
                        content.append({"type": "text", "text": original_text})
                    image_messages.append({**message, "content": content})
                else:
                    image_messages.append(message)
            body = request(image_messages, final)
            has_photos = any(isinstance(message.get("content"), list) for message in image_messages)
            reply = await self._call(
                context.turn,
                client,
                url,
                headers,
                model,
                image_messages,
                body,
                final,
                can_switch_tokens=token_field == "max_tokens" and number < MAX_CALLS,
                can_retry_without_photos=not current_has_photos
                and has_photos
                and number < MAX_CALLS,
            )
            if reply is None:
                token_field = "max_completion_tokens"
                continue
            if reply is RetryWithoutPhotos.RETRY:
                photo_messages.clear()
                continue
            if isinstance(reply, TextReply):
                if context.stop.is_set():
                    return
                if reply.text:
                    await context.emit({"kind": EventKind.TEXT, "text": reply.text}, None)
                if reply.truncated:
                    raise TurnLimitExceeded
                return
            compact_round = reply.tool_messages()
            group = compact_round.copy()
            for index, lookup in enumerate(reply.lookups, start=1):
                if context.stop.is_set():
                    return
                if lookups_left:
                    lookups_left -= 1
                    result = await self._lookup(context, tools, lookup)
                    group[index] = lookup.result(result)
                    if "error" in result and len(wire(result)) <= len(
                        wire({"error": "limit_exceeded"})
                    ):
                        compact_round[index] = group[index]
            rounds.append(group)
        raise ProviderError("bad_reply")

    async def _lookup(self, context: RunContext, tools: Tools, lookup: Lookup) -> dict:
        await context.emit(
            {
                "kind": EventKind.TOOL_CALL,
                "call_id": lookup.call_id,
                "name": lookup.name,
                "arguments": lookup.arguments or {},
            },
            None,
        )
        tool = tools.get(lookup.name)
        if lookup.arguments is None:
            result = {"error": "invalid_arguments"}
        elif tool is None:
            result = {"error": "unknown_tool"}
        else:
            result = await tool.run(lookup.arguments)
        if not context.stop.is_set():
            await context.emit(
                {"kind": EventKind.TOOL_RESULT, "call_id": lookup.call_id, "result": result}, None
            )
        return result

    async def _call(
        self,
        turn: SavedTurn,
        client: PinnedClient,
        url: httpx.URL,
        headers: dict[str, str],
        model: str,
        messages: list[dict],
        body: bytes,
        final: bool,
        *,
        can_switch_tokens: bool,
        can_retry_without_photos: bool,
    ) -> TextReply | ToolReply | RetryWithoutPhotos | None:
        created_at = datetime.now(UTC)
        started = monotonic()
        status = None
        usage = None
        code: ProviderErrorCode | Literal["cancelled", "limit_exceeded"] | None = "service_down"
        try:
            response = await client.post(
                url, headers=headers, content=body, max_reply_bytes=REPLY_BYTES
            )
            status = response.status_code
            try:
                payload = response.json()
            except (ValueError, RecursionError):
                payload = None
            data = payload if isinstance(payload, dict) else {}
            error, usage = data.get("error"), data.get("usage")
            if not response.is_success or error:
                code = response_error(status, error)
                token_error = error if error is not None else {"message": response.text}
                if status == 400 and can_switch_tokens and rejects_max_tokens(token_error):
                    return None
                if status in (400, 404, 415, 422) and can_retry_without_photos:
                    return RetryWithoutPhotos.RETRY
                if (
                    status in (400, 404, 415, 422)
                    and any(isinstance(message.get("content"), list) for message in messages)
                    and rejects_photos(error if error is not None else response.text)
                ):
                    code = "photos_unsupported"
                raise ProviderError(code)
            code = "bad_reply"
            reply = parse_reply(payload, final)
            code = "limit_exceeded" if isinstance(reply, TextReply) and reply.truncated else None
            return reply
        except CancelledError:
            code = "cancelled"
            raise
        except InvalidPinnedReply:
            code = "bad_reply"
            raise ProviderError("bad_reply") from None
        except httpx.HTTPError:
            raise ProviderError("service_down") from None
        finally:
            record_own_key_call(
                user_id=turn.user_id,
                turn_id=turn.turn_id,
                model=model,
                created_at=created_at,
                request=body,
                messages=messages,
                latency_ms=(monotonic() - started) * 1000,
                http_status=status,
                error_code=code,
                usage=usage,
            )

    async def stop(self, turn: SavedTurn) -> None:
        pass
