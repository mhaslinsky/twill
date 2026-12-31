import base64
import binascii
import json
from typing import Literal
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken, MultiFernet

from app.models.chat_connection import ChatConnection

KeyUnavailable = Literal["no_key", "enter_key_again"]
MAX_KEY_LENGTH = 4096


def valid_key(key: str) -> bool:
    return 0 < len(key) <= MAX_KEY_LENGTH and all("!" <= char <= "~" for char in key)


def chat_cipher(setting: str) -> MultiFernet | None:
    try:
        keys = [key.strip().encode("ascii") for key in setting.split(",")]
        if any(base64.urlsafe_b64encode(base64.urlsafe_b64decode(key)) != key for key in keys):
            return None
        return MultiFernet([Fernet(key) for key in keys])
    except (ValueError, binascii.Error):
        return None


def key_scope(user_id: UUID, kind: str, address: str) -> list[str]:
    return [str(user_id), kind, address]


def seal_key(cipher: MultiFernet, scope: list[str], key: str) -> str:
    return cipher.encrypt(json.dumps([*scope, key]).encode()).decode("ascii")


def open_key(
    row: ChatConnection, cipher: MultiFernet | None
) -> tuple[str | None, KeyUnavailable | None]:
    if row.encrypted_key is None:
        return None, "no_key"
    if cipher is not None:
        try:
            payload = json.loads(cipher.decrypt(row.encrypted_key.encode("ascii")))
            scope = key_scope(row.user_id, row.kind, row.address)
            if isinstance(payload, list) and len(payload) == len(scope) + 1:
                key = payload[-1]
                if payload[:-1] == scope and isinstance(key, str) and valid_key(key):
                    return key, None
        except (InvalidToken, ValueError, RecursionError):
            pass
    return None, "enter_key_again"
