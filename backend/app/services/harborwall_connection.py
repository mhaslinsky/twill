import asyncio
import logging
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from time import monotonic
from typing import Literal
from urllib.parse import quote
from uuid import UUID

import httpx
from cryptography.fernet import MultiFernet
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models.chat import Chat, ChatTurn, EventKind
from app.models.chat_connection import ChatConnection
from app.models.user import User
from app.services.ai_telemetry_service import record_own_key_call
from app.services.chat_connection import (
    ConnectionNotConfigured,
    History,
    ProviderError,
    ProviderErrorCode,
    RunContext,
    SavedConversation,
    SavedTurn,
    Tools,
)
from app.services.chat_secrets import open_key
from app.services.chat_store import queue_remote_deletion
from app.services.harborwall_photos import PhotoLimits, photos_enabled, require_photo_version
from app.services.own_key_connection import JSON_NUL, history_messages, wire
from app.services.pinned_ai import InvalidPinnedReply, PinnedClient, normalize_address, origin
from app.utils.locale import language_name
from app.utils.timezone import resolve_timezone

API = "/api/app/v1"
logger = logging.getLogger(__name__)
APP_ID = "twill"
KEY_PREFIX = "hwapp_v1_"
POLL_INTERVAL = 0.25
REQUEST_TIMEOUT = 4.0
PHOTO_TURN_REQUEST_TIMEOUT = 60.0
RETRIES = 3
MAX_CONTEXT_NOTE_BYTES = 32_768
HTTP_ERROR_CODES = frozenset(
    {
        "validation_failed",
        "unsupported_contract_version",
        "invalid_api_key",
        "corpus_not_granted",
        "not_found",
        "method_not_allowed",
        "definition_mismatch",
        "turn_in_progress",
        "idempotency_conflict",
        "tool_result_conflict",
        "tool_call_closed",
        "question_closed",
        "cursor_expired",
        "payload_too_large",
        "rate_limited",
        "internal_error",
        "worker_node_offline",
        "claude_route_unavailable",
    }
)


def harborwall_owner(settings: Settings, user_id: UUID) -> bool:
    return settings.chat_harborwall_owner_id.strip().lower() == str(user_id)


def harborwall_origin(settings: Settings) -> httpx.URL:
    access_id, access_secret = settings.harborwall_access_token
    if bool(access_id) != bool(access_secret):
        raise ValueError("Harborwall Access token is incomplete")
    base = normalize_address(settings.chat_harborwall_origin, allow_http=True)
    if base.raw_path != b"/":
        raise ValueError("Harborwall requires an origin")
    return base


async def harborwall_client(settings: Settings, base: httpx.URL) -> PinnedClient:
    ca_file = settings.chat_harborwall_ca_file
    verify = ssl.create_default_context(cafile=ca_file) if ca_file else True
    return await PinnedClient.connect(base, private=True, timeout=REQUEST_TIMEOUT, verify=verify)


def harborwall_headers(settings: Settings, user_id: UUID, key: str) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {key}",
        "X-Harborwall-App-User-Id": str(user_id),
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    access_id, access_secret = settings.harborwall_access_token
    if access_id and access_secret:
        headers["CF-Access-Client-Id"] = access_id
        headers["CF-Access-Client-Secret"] = access_secret
    return headers


class ConversationMissing(ProviderError):
    def __init__(self) -> None:
        super().__init__("bad_reply")


def definition_version(reply: dict) -> int:
    version = reply.get("definitionVersion")
    if type(version) is not int or version <= 0:
        raise ProviderError("bad_reply")
    return version


def active_turn(conversation: dict) -> str | None:
    if "activeTurnId" in conversation and conversation["activeTurnId"] is None:
        return None
    return remote_id(conversation.get("activeTurnId"))


def conversation_path(conversation_id: str) -> str:
    return f"/conversations/{quote(conversation_id, safe='')}"


def creation_body(options: dict, history: History, cap: int, body_cap: int) -> bytes:
    body = wire(options)
    if len(body) > body_cap:
        return wire({"expectedDefinitionVersion": options["expectedDefinitionVersion"]})
    previous = history_messages(history)
    for offset in range(len(previous) - 2, -1, -2):
        note = (
            options.get("contextNote", "")
            + "\nPrevious conversation (JSON): "
            + wire(previous[offset:]).decode()
        )
        if len(note.encode()) > cap:
            break
        candidate = wire({**options, "contextNote": note})
        if len(candidate) > body_cap:
            break
        body = candidate
    return body


def remote_id(value: object) -> str:
    if not isinstance(value, str) or not value or value in {".", ".."}:
        raise ProviderError("bad_reply")
    return value


def object_reply(value: object) -> dict:
    if not isinstance(value, dict):
        raise ProviderError("bad_reply")
    return value


def response_code(code: object) -> ProviderErrorCode:
    match code:
        case "invalid_api_key" | "key_revoked":
            return "key_refused"
        case "rate_limited":
            return "quota_reached"
        case "definition_mismatch" | "claude_route_unavailable":
            return "model_unavailable"
        case "worker_node_offline" | "internal_error" | "turn_in_progress" | "turn_timeout":
            return "service_down"
        case _:
            return "bad_reply"


@dataclass(frozen=True)
class HarborwallAPI:
    base: httpx.URL
    client: PinnedClient
    headers: dict[str, str]
    model: str
    context_note: str

    async def capabilities(self) -> dict:
        try:
            reply = await self.retry("GET", "/capabilities")
        except ConversationMissing:
            raise ProviderError("setup_missing") from None
        if reply.get("appId") != APP_ID:
            raise ProviderError("key_refused")
        definition_version(reply)
        return reply

    async def request(
        self,
        method: Literal["GET", "POST", "DELETE"],
        path: str,
        body: bytes | None = None,
        *,
        missing_ok: bool = False,
        reply: bool = True,
        photo_written: asyncio.Event | None = None,
    ) -> dict | None:
        url = self.base.copy_with(raw_path=(API + path).encode("ascii"))
        try:
            match method:
                case "GET":
                    response = await self.client.get(url, headers=self.headers)
                case "POST":
                    response = await self.client.post(
                        url,
                        headers=self.headers,
                        content=body,
                        request_timeout=PHOTO_TURN_REQUEST_TIMEOUT
                        if photo_written is not None
                        else None,
                        body_written=photo_written,
                    )
                case "DELETE":
                    response = await self.client.delete(url, headers=self.headers)
        except InvalidPinnedReply:
            raise ProviderError("bad_reply") from None
        except httpx.RequestError:
            raise ProviderError("service_down") from None
        status = response.status_code
        if response.is_redirect:
            raise ProviderError("service_down")
        if status == 404:
            if missing_ok:
                return None
            raise ConversationMissing
        if status == 429 and photo_written is None:
            raise ProviderError("quota_reached", http_status=status)
        if response.is_success and not reply:
            return None
        try:
            payload = response.json()
        except (ValueError, RecursionError):
            payload = None
        if response.is_success:
            return object_reply(payload)
        error = payload.get("error") if isinstance(payload, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
        if status == 429:
            raise ProviderError(
                "quota_reached" if code == "rate_limited" else "harborwall_photo_busy",
                http_status=status,
            )
        if status in {401, 403}:
            if (
                not isinstance(code, str)
                or code not in HTTP_ERROR_CODES
                or not isinstance(error.get("message"), str)
            ):
                raise ProviderError("service_down")
            if status == 401:
                raise ProviderError("key_refused")
        if status >= 500 and code != "claude_route_unavailable":
            raise ProviderError("service_down", http_status=status)
        raise ProviderError(response_code(code), http_status=status)

    async def retry(
        self,
        method: Literal["GET", "POST"],
        path: str,
        body: bytes | None = None,
        *,
        stop: asyncio.Event | None = None,
        photo_written: asyncio.Event | None = None,
    ) -> dict:
        for attempt in range(RETRIES + 1):
            try:
                return object_reply(
                    await self.request(method, path, body, photo_written=photo_written)
                )
            except ProviderError as error:
                if error.code != "service_down" or attempt == RETRIES:
                    raise
                if stop is None:
                    await asyncio.sleep(POLL_INTERVAL)
                else:
                    try:
                        async with asyncio.timeout(POLL_INTERVAL):
                            await stop.wait()
                    except TimeoutError:
                        continue
                    raise
        raise AssertionError("Retry loop did not return")

    async def stop_turn(self, path: str, active: str) -> None:
        escaped = quote(active, safe="")
        response = await self.request("POST", f"{path}/turns/{escaped}/stop", missing_ok=True)
        if response is not None and response.get("stopped") is not True:
            raise ProviderError("bad_reply")

    async def prepare(self, path: str) -> tuple[int, int | None]:
        conversation = await self.retry("GET", path)
        active = active_turn(conversation)
        if active is not None:
            await self.stop_turn(path, active)
            for attempt in range(RETRIES + 1):
                conversation = await self.retry("GET", path)
                if active_turn(conversation) is None:
                    break
                if attempt == RETRIES:
                    raise ProviderError("service_down")
                await asyncio.sleep(POLL_INTERVAL)
        events = await self.events(path, None)
        cursor = max((event_number(object_reply(event)) for event in events), default=None)
        return definition_version(conversation), cursor

    async def events(self, path: str, cursor: int | None) -> list:
        query = "" if cursor is None else f"?afterEventId={cursor}"
        payload = await self.retry("GET", f"{path}/events{query}")
        events = payload.get("events")
        if not isinstance(events, list):
            raise ProviderError("bad_reply")
        return events


def event_number(envelope: dict) -> int:
    number = envelope.get("eventId")
    if type(number) is not int or number <= 0:
        raise ProviderError("bad_reply")
    return number


class HarborwallConnection:
    time_limit = 180.0
    delete_timeout = 2 * REQUEST_TIMEOUT + 2

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        cipher: MultiFernet | None,
        settings: Settings,
    ) -> None:
        self.sessions = sessions
        self.cipher = cipher
        self.settings = settings

    @asynccontextmanager
    async def _connect(self, saved: SavedTurn | SavedConversation) -> AsyncIterator[HarborwallAPI]:
        if not harborwall_owner(self.settings, saved.user_id):
            raise ConnectionNotConfigured
        async with self.sessions() as db:
            query = (
                select(ChatConnection, User.timezone, User.locale)
                .join(User, User.id == ChatConnection.user_id)
                .where(ChatConnection.user_id == saved.user_id, ChatConnection.kind == "harborwall")
            )
            record = (await db.execute(query)).one_or_none()
            if record is None:
                raise ConnectionNotConfigured
            row, timezone, locale = record
            key, _ = open_key(row, self.cipher)
        if key is None:
            raise ConnectionNotConfigured
        try:
            base = harborwall_origin(self.settings)
            addresses = [row.address]
            if saved.address is not None:
                addresses.append(saved.address)
            if any(
                origin(normalize_address(address, allow_http=True)) != origin(base)
                for address in addresses
            ):
                raise ConnectionNotConfigured
            if "conversation_id" in saved.state and saved.state.get("origin") != str(base):
                raise ConnectionNotConfigured
            client = await harborwall_client(self.settings, base)
        except (ValueError, httpx.InvalidURL):
            raise ConnectionNotConfigured from None
        except (httpx.RequestError, OSError):
            raise ProviderError("service_down") from None
        zone = resolve_timezone(timezone)
        today = datetime.now(UTC).astimezone(zone)
        note = f"Date: {today.date()}\nWeekday: {today:%A}\nTime zone: {zone.key}\nLanguage: {language_name(locale)}"
        headers = harborwall_headers(self.settings, saved.user_id, key)
        async with client:
            yield HarborwallAPI(base, client, headers, row.model, note)

    async def run(self, context: RunContext, tools: Tools) -> None:
        async with self._connect(context.turn) as api:
            capabilities = await api.capabilities()
            limits = object_reply(capabilities.get("limits"))
            cap, body_cap = limits.get("maxContextNoteBytes"), limits.get("maxBodyBytes")
            if type(cap) is not int or not 0 <= cap <= MAX_CONTEXT_NOTE_BYTES:
                raise ProviderError("bad_reply")
            if type(body_cap) is not int or body_cap <= 0:
                raise ProviderError("bad_reply")
            options = {"expectedDefinitionVersion": definition_version(capabilities)}
            if len(api.context_note.encode()) <= cap:
                options["contextNote"] = api.context_note
            photos = context.turn.photos.get(len(context.history) - 1, [])
            if photos and not photos_enabled(capabilities):
                raise ProviderError("harborwall_photos_disabled")
            conversation_id = context.turn.state.get("conversation_id")
            cursor = None
            recreate = False
            if conversation_id is not None:
                path = conversation_path(remote_id(conversation_id))
                try:
                    options["expectedDefinitionVersion"], cursor = await api.prepare(path)
                except ConversationMissing:
                    recreate = True
            if context.stop.is_set():
                return
            created = conversation_id is None or recreate
            version = options["expectedDefinitionVersion"]
            if photos:
                require_photo_version(version)
            saved = {} if created else context.turn.state
            photo_limits = saved.get("photo_limits")
            photo_text_body_limit = saved.get("photo_text_body_limit", body_cap)
            if version == definition_version(capabilities) and photos_enabled(capabilities):
                photo_limits = limits.get("images")
                photo_text_body_limit = body_cap
            photos_sent = saved.get("photos_sent", 0)
            fields = {
                **options,
                "clientMessageId": str(context.turn.turn_id),
                "text": context.history[-1][1],
            }
            body = (
                await PhotoLimits.from_reply(
                    limits.get("images") if photo_limits is None else photo_limits
                ).turn_body(fields, photos, photo_text_body_limit, photos_sent)
                if photos
                else wire(fields)
            )
            if created:
                history = context.history if recreate else []
                conversation = object_reply(
                    await api.request(
                        "POST", "/conversations", creation_body(options, history, cap, body_cap)
                    )
                )
                conversation_id = remote_id(conversation.get("conversationId"))
            path = conversation_path(remote_id(conversation_id))
            state = {
                "conversation_id": conversation_id,
                "local_turn_id": str(context.turn.turn_id),
                "origin": str(api.base),
            }
            if photo_limits is not None:
                state["photo_limits"] = photo_limits
                state["photo_text_body_limit"] = photo_text_body_limit
            if photos_sent:
                state["photos_sent"] = photos_sent
            status = {"kind": EventKind.STATUS, "text": "Working"}
            try:
                await context.emit(status, state)
            except (Exception, asyncio.CancelledError):
                if created:
                    referenced = False
                    try:
                        async with self.sessions.begin() as db:
                            referenced = (
                                await db.scalar(
                                    select(Chat.id)
                                    .outerjoin(
                                        ChatTurn,
                                        (ChatTurn.chat_id == Chat.id)
                                        & (ChatTurn.id == context.turn.turn_id),
                                    )
                                    .where(
                                        Chat.user_id == context.turn.user_id,
                                        or_(
                                            Chat.connection_state["conversation_id"].as_string()
                                            == conversation_id,
                                            ChatTurn.connection_state["conversation_id"].as_string()
                                            == conversation_id,
                                        ),
                                    )
                                    .limit(1)
                                )
                            ) is not None
                            if not referenced:
                                queue_remote_deletion(
                                    db,
                                    SavedConversation(
                                        context.turn.user_id, context.turn.address, state
                                    ),
                                )
                    except Exception:
                        pass
                    finally:
                        if not referenced:
                            with suppress(ProviderError):
                                await api.request("DELETE", path, missing_ok=True, reply=False)
                raise
            if context.stop.is_set():
                return
            if not photos:
                # Let a short start return its turn ID so Stop can reach Harborwall.
                context.starting.set()
            try:
                turn_id = await self._send(api, path, context, body, has_photos=bool(photos))
                if photos:
                    state["photos_sent"] = photos_sent + len(photos)
                await context.emit(None, {**state, "remote_turn_id": turn_id})
                if context.stop.is_set():
                    await api.stop_turn(path, turn_id)
                    return
            finally:
                context.starting.clear()
            await self._read_events(api, path, turn_id, cursor, context, tools)

    async def allows_photos(self, saved: SavedConversation, *, count: int = 0) -> bool:
        async with self._connect(saved) as api:
            capabilities = await api.capabilities()
            if not photos_enabled(capabilities):
                return False
            if not count:
                return True
            limits = object_reply(capabilities.get("limits")).get("images")
            photos_sent = 0
            if (conversation_id := saved.state.get("conversation_id")) is not None:
                path = conversation_path(remote_id(conversation_id))
                conversation = await api.request("GET", path, missing_ok=True)
                if conversation is not None:
                    version = definition_version(conversation)
                    require_photo_version(version)
                    if version != definition_version(capabilities):
                        limits = saved.state.get("photo_limits", limits)
                    photos_sent = saved.state.get("photos_sent", 0)
            PhotoLimits.from_reply(limits).check_count(count, photos_sent)
            return True

    async def _send(
        self, api: HarborwallAPI, path: str, context: RunContext, body: bytes, *, has_photos: bool
    ) -> str:
        created_at, started = datetime.now(UTC), monotonic()
        code: ProviderErrorCode | Literal["cancelled"] | None = None
        http_status = None
        try:
            response = await api.retry(
                "POST",
                f"{path}/turns",
                body,
                stop=context.stop,
                photo_written=context.starting if has_photos else None,
            )
            return remote_id(response.get("turnId"))
        except ProviderError as error:
            code = error.code
            http_status = error.http_status
            if has_photos:
                match http_status:
                    case 400:
                        code = "harborwall_photo_rejected"
                    case 413:
                        code = "harborwall_photo_size"
                logger.warning("Harborwall photo turn failed (%s, HTTP %s)", code, http_status)
                if code != error.code:
                    raise ProviderError(code, http_status=http_status) from None
            raise
        except asyncio.CancelledError:
            code = "cancelled"
            raise
        finally:
            record_own_key_call(
                user_id=context.turn.user_id,
                turn_id=context.turn.turn_id,
                model=api.model,
                created_at=created_at,
                request=body,
                messages=[],
                latency_ms=(monotonic() - started) * 1000,
                http_status=http_status,
                error_code=code,
                usage=None,
                provider="harborwall",
            )

    async def _read_events(
        self,
        api: HarborwallAPI,
        path: str,
        turn_id: str,
        cursor: int | None,
        context: RunContext,
        tools: Tools,
    ) -> None:
        results: dict[str, bytes] = {}
        while not context.stop.is_set():
            for value in await api.events(path, cursor):
                envelope = object_reply(value)
                number = event_number(envelope)
                if cursor is not None and number <= cursor:
                    continue
                cursor = number
                event = object_reply(envelope.get("event"))
                event_turn = event.get("turnId", envelope.get("turnId"))
                if event_turn != turn_id and not (
                    event_turn is None and event.get("type") == "error"
                ):
                    continue
                match event.get("type"):
                    case "text_delta":
                        delta = event.get("delta")
                        if not isinstance(delta, str):
                            raise ProviderError("bad_reply")
                        await context.emit({"kind": EventKind.TEXT, "text": delta}, None)
                    case "tool_call":
                        call_id = remote_id(event.get("callId"))
                        if call_id not in results:
                            results[call_id] = await self._lookup(context, tools, call_id, event)
                        if context.stop.is_set():
                            return
                        response = await api.retry(
                            "POST",
                            f"{path}/tool-results/{quote(call_id, safe='')}",
                            results[call_id],
                        )
                        if response.get("accepted") is not True:
                            raise ProviderError("bad_reply")
                    case "question":
                        raise ProviderError("bad_reply")
                    case "error":
                        raise ProviderError(response_code(event.get("code")))
                    case "turn_done":
                        if event.get("reason") in ("completed", "tool_ended_turn"):
                            return
                        raise ProviderError("service_down")
            await asyncio.sleep(POLL_INTERVAL)

    async def _lookup(self, context: RunContext, tools: Tools, call_id: str, event: dict) -> bytes:
        name = remote_id(event.get("name"))
        arguments = event.get("args")
        tool = tools.get(name)
        if not isinstance(arguments, dict) or JSON_NUL.search(wire(arguments)):
            return wire({"ok": False, "error": "invalid_arguments"})
        if tool is None:
            return wire({"ok": False, "error": "unknown_tool"})
        await context.emit(
            {"kind": EventKind.TOOL_CALL, "call_id": call_id, "name": name, "arguments": arguments},
            None,
        )
        result = await tool.run(arguments)
        if not context.stop.is_set():
            await context.emit(
                {"kind": EventKind.TOOL_RESULT, "call_id": call_id, "result": result}, None
            )
        if "error" in result and not (
            name
            in {
                "offer_outfit",
                "offer_wear",
                "offer_wash",
                "offer_outfit_action",
                "offer_preference_change",
                "offer_piece_action",
                "offer_wishlist_action",
                "offer_buy_check",
                "offer_trip_delete",
                "offer_trip_plan",
                "offer_clear_out",
                "offer_inspiration_add",
                "offer_inspiration_delete",
                "offer_photo_edit",
                "offer_picture",
                "offer_day_suggestions",
            }
            and result["error"] == "outfit_refused"
        ):
            return wire({"ok": False, "error": result["error"]})
        return wire({"ok": True, "result": result})

    async def stop(self, turn: SavedTurn) -> None:
        if "conversation_id" in turn.state:
            async with self._connect(turn) as api:
                path = conversation_path(remote_id(turn.state["conversation_id"]))
                conversation = await api.request("GET", path, missing_ok=True)
                if conversation is not None and (active := active_turn(conversation)) is not None:
                    await api.stop_turn(path, active)

    async def delete(self, conversation: SavedConversation) -> None:
        if "conversation_id" in conversation.state:
            async with self._connect(conversation) as api:
                path = conversation_path(remote_id(conversation.state["conversation_id"]))
                try:
                    await api.request("DELETE", path, reply=False)
                except ConversationMissing:
                    await api.capabilities()
