import asyncio
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from asyncpg.exceptions import UndefinedTableError
from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.exc import ProgrammingError
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app import database
from app.api.chat_connections import CHAT_CONNECTIONS_PATH
from app.api.chats import CHATS_PATH
from app.api.router import api_router
from app.config import Settings, get_settings
from app.database import engine
from app.logging_config import configure_logging
from app.models.chat import ConnectionKind, EventKind
from app.services.ai_telemetry_service import drain_recordings
from app.services.chat_buy_check import KIND as BUY_CHECK_KIND
from app.services.chat_buy_check import BuyCheckRunner
from app.services.chat_connection import ChatConnection, ScriptedConnection
from app.services.chat_day_suggestions import KIND as DAY_SUGGESTIONS_KIND
from app.services.chat_day_suggestions import DaySuggestionsRunner
from app.services.chat_paid_card import interrupt_paid_cards
from app.services.chat_picture import PictureRunner, interrupt_pictures
from app.services.chat_runner import ChatRunner
from app.services.chat_secrets import chat_cipher
from app.services.chat_store import ChatStore
from app.services.harborwall_connection import HarborwallConnection
from app.services.own_key_connection import OwnKeyConnection
from app.services.preview_service import interrupt_previews
from app.utils.public_origin import PublicHostMiddleware

settings = get_settings()
logger = logging.getLogger(__name__)
API_PREFIX = "/api/v1"


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    configure_logging(settings)
    warning = settings.validate_security()
    if warning:
        logger.error("Configuration: %s", warning)
    cipher = chat_cipher(settings.chat_secrets_key)
    if (settings.chat_enabled or settings.chat_secrets_key) and cipher is None:
        logger.error("CHAT_SECRETS_KEY is missing or invalid")
    access_id, access_secret = settings.harborwall_access_token
    if bool(access_id) != bool(access_secret):
        missing = "CHAT_HARBORWALL_ACCESS_ID" if not access_id else "CHAT_HARBORWALL_ACCESS_SECRET"
        logger.error("%s is missing", missing)
    logger.info("Auth mode: %s", settings.get_auth_mode())
    try:
        await interrupt_previews(database.async_session_maker)
        async with database.async_session_maker.begin() as db:
            await interrupt_pictures(db)
            await interrupt_paid_cards(db, DAY_SUGGESTIONS_KIND)
            await interrupt_paid_cards(db, BUY_CHECK_KIND)
    except ProgrammingError as error:
        if getattr(error.orig, "sqlstate", None) != UndefinedTableError.sqlstate:
            raise
        logger.warning("Preview recovery skipped before database migrations")
    runner = None
    pictures = None
    day_suggestions = None
    buy_checks = None
    if settings.chat_enabled:
        pictures = PictureRunner(database.async_session_maker)
        day_suggestions = DaySuggestionsRunner(database.async_session_maker)
        buy_checks = BuyCheckRunner(database.async_session_maker)
        connections: dict[ConnectionKind, ChatConnection] = {
            ConnectionKind.OWN_KEY: OwnKeyConnection(database.async_session_maker, cipher)
        }
        if settings.chat_harborwall_owner_id.strip() and settings.chat_harborwall_origin.strip():
            connections[ConnectionKind.HARBORWALL] = HarborwallConnection(
                database.async_session_maker, cipher, settings
            )
        if settings.chat_scripted_test:
            connections[ConnectionKind.SCRIPTED] = ScriptedConnection(
                enabled=True, events=({"kind": EventKind.TEXT, "text": "Scripted reply"},)
            )
        runner = ChatRunner(ChatStore(database.async_session_maker), connections)
        await runner.start()
    app.state.chat_runner = runner
    app.state.picture_runner = pictures
    app.state.day_suggestions_runner = day_suggestions
    app.state.buy_check_runner = buy_checks
    try:
        yield
    finally:
        try:
            if runner is not None:
                closing_cards = asyncio.gather(
                    pictures.close(), day_suggestions.close(), buy_checks.close()
                )
                try:
                    await runner.close()
                finally:
                    await closing_cards
        finally:
            try:
                await drain_recordings()
            finally:
                await engine.dispose()


def docs_urls(settings: Settings) -> dict[str, str | None]:
    enabled = settings.dev_mode
    return {
        "docs_url": "/docs" if enabled else None,
        "redoc_url": "/redoc" if enabled else None,
        "openapi_url": "/openapi.json" if enabled else None,
    }


app = FastAPI(
    title=settings.app_name,
    description="AI-powered wardrobe management and outfit recommendations",
    version="1.0.0",
    lifespan=lifespan,
    **docs_urls(settings),
)

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

# Enable GZip compression for responses > 500 bytes
app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(PublicHostMiddleware, settings=settings)
# Include API router
app.include_router(api_router, prefix=API_PREFIX)


class ChatConnectionMiddleware:
    def __init__(self, app: ASGIApp, prefixes: tuple[str, ...]):
        self.app = app
        self.prefixes = prefixes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not any(
            path == prefix or path.startswith(prefix + "/") for prefix in self.prefixes
        ):
            await self.app(scope, receive, send)
            return

        started = False

        async def send_no_store(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                if headers.get("Cache-Control") != "private, no-store":
                    headers["Cache-Control"] = "no-store"
            await send(message)

        if not get_settings().chat_enabled:
            await JSONResponse({"detail": "Not Found"}, status_code=404)(
                scope, receive, send_no_store
            )
            return
        try:
            await self.app(scope, receive, send_no_store)
        except Exception as error:
            logger.error("Chat request failed (%s)", type(error).__name__)
            if started:
                raise RuntimeError("Chat response failed") from None
            detail = (
                "chat_request_failed"
                if path.startswith(API_PREFIX + CHATS_PATH)
                else "connection_request_failed"
            )
            await JSONResponse({"detail": detail}, status_code=500)(scope, receive, send_no_store)


app.add_middleware(
    ChatConnectionMiddleware,
    prefixes=(API_PREFIX + CHAT_CONNECTIONS_PATH, API_PREFIX + CHATS_PATH),
)


# Global exception handlers
@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    errors = []
    for error in exc.errors():
        field = " -> ".join(str(loc) for loc in error["loc"])
        errors.append({"field": field, "message": error["msg"]})

    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "detail": "Validation error",
            "errors": errors,
        },
    )


@app.exception_handler(ValidationError)
async def pydantic_validation_handler(request: Request, exc: ValidationError) -> JSONResponse:
    errors = []
    for error in exc.errors():
        field = " -> ".join(str(loc) for loc in error["loc"])
        errors.append({"field": field, "message": error["msg"]})

    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "detail": "Validation error",
            "errors": errors,
        },
    )


@app.exception_handler(Exception)
async def generic_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception(f"Unhandled exception on {request.method} {request.url.path}: {exc}")

    # Don't expose internal error details in production
    return JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        content={
            "detail": "An unexpected error occurred. Please try again later.",
        },
    )
