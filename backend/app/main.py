import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.api.chat_connections import CHAT_CONNECTIONS_PATH
from app.api.router import api_router
from app.config import Settings, get_settings
from app.database import engine
from app.logging_config import configure_logging
from app.services.ai_telemetry_service import drain_recordings
from app.services.chat_secrets import chat_cipher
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
    if (settings.chat_enabled or settings.chat_secrets_key) and not chat_cipher(
        settings.chat_secrets_key
    ):
        logger.error("CHAT_SECRETS_KEY is missing or invalid")
    logger.info("Auth mode: %s", settings.get_auth_mode())
    yield
    await drain_recordings()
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


@app.middleware("http")
async def chat_connection_responses(request: Request, call_next):
    path = request.scope["path"]
    prefix = API_PREFIX + CHAT_CONNECTIONS_PATH
    if path != prefix and not path.startswith(prefix + "/"):
        return await call_next(request)
    if not get_settings().chat_enabled:
        response = JSONResponse({"detail": "Not Found"}, status_code=404)
    else:
        try:
            response = await call_next(request)
        except Exception:
            logger.error("Chat connection request failed")
            response = JSONResponse({"detail": "connection_request_failed"}, status_code=500)
    response.headers["Cache-Control"] = "no-store"
    return response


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
