from typing import Annotated, Literal
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import case, delete, select, update
from sqlalchemy.dialects.postgresql import insert

from app.config import get_settings
from app.database import DbSession
from app.models import ChatConnection, User
from app.models.chat_connection import ChatConnectionKind
from app.services.chat_connection_probe import (
    MAX_ADDRESS_LENGTH,
    ProbeStatus,
    harborwall_owner,
    normalize_address,
    probe_connection,
)
from app.services.chat_secrets import (
    MAX_KEY_LENGTH,
    KeyUnavailable,
    chat_cipher,
    key_scope,
    open_key,
    seal_key,
    valid_key,
)
from app.utils.auth import SessionUser
from app.utils.rate_limit import rate_limit_by_user

CHAT_CONNECTIONS_PATH = "/users/me/chat-connections"
router = APIRouter(prefix=CHAT_CONNECTIONS_PATH, tags=["chat connections"])


class ConnectionInput(BaseModel):
    address: str = Field(max_length=MAX_ADDRESS_LENGTH)
    model: str = Field(max_length=256)
    key: SecretStr | None = Field(default=None, max_length=MAX_KEY_LENGTH, repr=False)


class ConnectionInfo(BaseModel):
    kind: ChatConnectionKind
    address: str
    model: str
    key_status: Literal["saved", "no_key", "enter_key_again"]
    test_status: ProbeStatus | None
    model_missing: bool | None


def connection_info(
    connection: ChatConnection, unavailable: KeyUnavailable | None
) -> ConnectionInfo:
    return ConnectionInfo(
        kind=connection.kind,
        address=connection.address,
        model=connection.model,
        key_status=unavailable or "saved",
        test_status=connection.test_status,
        model_missing=connection.model_missing,
    )


async def connection_user(user: SessionUser) -> User:
    await rate_limit_by_user(user.id, "chat-connections", 60, 60, fail_closed=True)
    return user


ConnectionUser = Annotated[User, Depends(connection_user)]


def connection_scope(user_id: UUID, kind: ChatConnectionKind):
    if kind == "harborwall" and not harborwall_owner(get_settings(), user_id):
        raise HTTPException(404, "connection_not_found")
    return ChatConnection.user_id == user_id, ChatConnection.kind == kind


@router.get("")
async def list_connections(user: ConnectionUser, db: DbSession) -> list[ConnectionInfo]:
    query = select(ChatConnection).where(ChatConnection.user_id == user.id)
    if not harborwall_owner(get_settings(), user.id):
        query = query.where(ChatConnection.kind == "own_key")
    cipher = chat_cipher(get_settings().chat_secrets_key)
    return [connection_info(row, open_key(row, cipher)[1]) for row in await db.scalars(query)]


@router.put("/own_key")
async def save_connection(
    data: ConnectionInput, user: ConnectionUser, db: DbSession
) -> ConnectionInfo:
    try:
        address = str(normalize_address(data.address))
    except (ValueError, httpx.InvalidURL):
        raise HTTPException(422, "invalid_address") from None
    model = data.model.strip()
    if not model or "\x00" in model:
        raise HTTPException(422, "invalid_model")
    key = data.key.get_secret_value().strip() if data.key is not None else None
    if key is not None and not valid_key(key):
        raise HTTPException(422, "invalid_key")
    cipher = chat_cipher(get_settings().chat_secrets_key)
    if cipher is None:
        raise HTTPException(503, "key_storage_unavailable")
    encrypted_key = (
        None if key is None else seal_key(cipher, key_scope(user.id, "own_key", address), key)
    )
    values = {
        "address": address,
        "model": model,
        "revision": uuid4(),
        "encrypted_key": encrypted_key,
    }
    statement = insert(ChatConnection).values(user_id=user.id, kind="own_key", **values)
    if encrypted_key is None:
        values["encrypted_key"] = case(
            (ChatConnection.address == address, ChatConnection.encrypted_key),
            else_=None,
        )
    statement = statement.on_conflict_do_update(
        index_elements=[ChatConnection.user_id, ChatConnection.kind],
        set_={**values, "test_status": None, "model_missing": None},
    ).returning(ChatConnection)
    row = (await db.scalars(statement)).one()
    return connection_info(row, open_key(row, cipher)[1])


@router.delete("/{kind}", status_code=204)
async def delete_connection(
    kind: ChatConnectionKind, user: ConnectionUser, db: DbSession
) -> Response:
    await db.execute(delete(ChatConnection).where(*connection_scope(user.id, kind)))
    return Response(status_code=204)


@router.delete("/{kind}/key", status_code=204)
async def clear_key(kind: ChatConnectionKind, user: ConnectionUser, db: DbSession) -> Response:
    await db.execute(
        update(ChatConnection)
        .where(*connection_scope(user.id, kind))
        .values(encrypted_key=None, revision=uuid4(), test_status=None, model_missing=None)
    )
    return Response(status_code=204)


@router.post("/{kind}/test")
async def test_connection(
    kind: ChatConnectionKind, user: ConnectionUser, db: DbSession
) -> ConnectionInfo:
    user_id = user.id
    await rate_limit_by_user(user_id, "chat-connection-test", 6, 60, fail_closed=True)
    scope = connection_scope(user_id, kind)
    connection = await db.scalar(select(ChatConnection).where(*scope))
    if connection is None:
        raise HTTPException(404, "connection_not_found")
    settings = get_settings()
    key, unavailable = open_key(connection, chat_cipher(settings.chat_secrets_key))
    revision = connection.revision
    info = connection_info(connection, unavailable)
    # Release the database connection while the external service responds.
    await db.close()

    async def check_revision() -> None:
        try:
            current = await db.scalar(select(ChatConnection.revision).where(*scope))
        finally:
            await db.close()
        if current != revision:
            raise HTTPException(409, "connection_changed")

    result = await probe_connection(
        settings, user_id, kind, info.address, info.model, key, unavailable, check_revision
    )
    saved = await db.scalar(
        update(ChatConnection)
        .where(*scope, ChatConnection.revision == revision)
        .values(test_status=result.status, model_missing=result.model_missing, revision=uuid4())
        .returning(ChatConnection.revision)
    )
    if saved is None:
        raise HTTPException(409, "connection_changed")
    info.test_status, info.model_missing = result
    return info
