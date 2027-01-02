from fastapi import HTTPException
from sqlalchemy import Integer, LargeBinary, Text, case, cast, column, func, select, true, values

from app.models.chat import Chat, ChatEvent, ChatPhoto, ChatTurn, EventKind
from app.services.chat_photos import PHOTO_FINGERPRINTS


def owned_chat_photo(photo_id, user_id, chat_id, column):
    return (
        select(column)
        .select_from(ChatPhoto)
        .join(ChatTurn, ChatTurn.id == ChatPhoto.turn_id)
        .join(Chat, Chat.id == ChatTurn.chat_id)
        .where(ChatPhoto.id == photo_id, Chat.user_id == user_id, Chat.id == chat_id)
    )


async def chat_photo_data(db, user_id, event, photo_id):
    card_chat = select(ChatTurn.chat_id).where(ChatTurn.id == event.turn_id).scalar_subquery()
    data = await db.scalar(owned_chat_photo(photo_id, user_id, card_chat, ChatPhoto.data))
    if data is None:
        raise HTTPException(404, "Photo not found")
    return data


async def chat_photo_fingerprint(db, user_id, event, photo_id):
    card_chat = select(ChatTurn.chat_id).where(ChatTurn.id == event.turn_id).scalar_subquery()
    return await db.scalar(
        owned_chat_photo(
            photo_id,
            user_id,
            card_chat,
            ChatEvent.payload[PHOTO_FINGERPRINTS][str(photo_id)].as_string(),
        )
        .join(ChatEvent, ChatEvent.turn_id == ChatPhoto.turn_id)
        .where(ChatEvent.kind == EventKind.USER_MESSAGE)
    )


async def previous_photo_fingerprints(db, user_id, uploads):
    incoming = values(
        column("position", Integer), column("data", LargeBinary), name="incoming"
    ).data(uploads)
    fingerprint = ChatEvent.payload[PHOTO_FINGERPRINTS][cast(ChatPhoto.id, Text)].as_string()
    previous = (
        select(fingerprint.label("fingerprint"))
        .select_from(ChatPhoto)
        .join(ChatTurn, ChatTurn.id == ChatPhoto.turn_id)
        .join(Chat, Chat.id == ChatTurn.chat_id)
        .join(ChatEvent, ChatEvent.turn_id == ChatTurn.id)
        .where(
            Chat.user_id == user_id,
            ChatEvent.kind == EventKind.USER_MESSAGE,
            fingerprint.is_not(None),
            case(
                (
                    func.octet_length(ChatPhoto.data) == func.octet_length(incoming.c.data),
                    ChatPhoto.data == incoming.c.data,
                ),
                else_=False,
            ),
        )
        .order_by(ChatEvent.id, ChatPhoto.position)
        .limit(1)
        .lateral()
    )
    rows = await db.execute(
        select(incoming.c.position, previous.c.fingerprint)
        .select_from(incoming)
        .join(previous, true())
    )
    return dict(rows.tuples().all())
