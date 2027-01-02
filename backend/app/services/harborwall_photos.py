from base64 import b64encode
from dataclasses import dataclass

from app.services.chat_connection import ProviderError, wire
from app.services.chat_photos import MAX_PHOTO_BYTES, MAX_PHOTOS, prepare_photo_limited

# Existing conversations stay pinned to their original definition after new imports.
FIRST_PHOTO_DEFINITION_VERSION = 24
MEDIA_TYPES = ("image/jpeg", "image/png")
MAX_BODY_BYTES = 256 * 1024
MAX_CONVERSATION_PHOTOS = 20


def photos_enabled(reply: dict) -> bool:
    capabilities = reply.get("capabilities")
    return isinstance(capabilities, dict) and capabilities.get("images") is True


def require_photo_version(version: int) -> None:
    if version < FIRST_PHOTO_DEFINITION_VERSION:
        raise ProviderError("harborwall_photo_chat_old")


@dataclass(frozen=True)
class PhotoLimits:
    max_count: int
    max_bytes: int
    media_types: tuple[str, ...]
    max_turn_body: int
    max_conversation_count: int

    @classmethod
    def from_reply(cls, limits: object) -> "PhotoLimits":
        if not isinstance(limits, dict):
            raise ProviderError("bad_reply")
        count = limits.get("maxCount")
        size = limits.get("maxBytes")
        types = limits.get("mediaTypes")
        body = limits.get("maxTurnBodyBytes")
        total = limits.get("maxImagesPerConversation")
        if (
            type(count) is not int
            or not 0 < count <= MAX_PHOTOS
            or type(size) is not int
            or not 0 < size <= MAX_PHOTO_BYTES
            or not isinstance(types, list)
            or not types
            or any(media not in MEDIA_TYPES for media in types)
            or len(types) != len(set(types))
            or type(body) is not int
            or body <= 0
            or type(total) is not int
            or not 0 < total <= MAX_CONVERSATION_PHOTOS
        ):
            raise ProviderError("bad_reply")
        return cls(count, size, tuple(types), body, total)

    def check_count(self, count: int, photos_sent: int) -> None:
        if count > self.max_count:
            raise ProviderError("harborwall_photo_rejected")
        if photos_sent + count > self.max_conversation_count:
            raise ProviderError("harborwall_photo_chat_full")

    async def turn_body(
        self, fields: dict, photos: list[bytes], body_limit: int, photos_sent: int
    ) -> bytes:
        self.check_count(len(photos), photos_sent)
        if sum(
            len(fields.get(name, "").encode())
            for name in ("text", "contextNote", "clientMessageId")
        ) > min(body_limit, MAX_BODY_BYTES):
            raise ProviderError("harborwall_photo_size")
        images = [await self.encode(photo) for photo in photos]
        body = wire({**fields, "images": images})
        if len(body) > self.max_turn_body:
            raise ProviderError("harborwall_photo_size")
        return body

    async def encode(self, photo: bytes) -> dict:
        media_type = (
            "image/jpeg"
            if photo.startswith(b"\xff\xd8\xff")
            else "image/png"
            if photo.startswith(b"\x89PNG\r\n\x1a\n")
            else None
        )
        if media_type not in self.media_types or len(photo) > self.max_bytes:
            media_type = "image/jpeg" if "image/jpeg" in self.media_types else "image/png"
            try:
                photo = await prepare_photo_limited(
                    photo,
                    "chat.jpg",
                    max_bytes=self.max_bytes,
                    output_format="JPEG" if media_type == "image/jpeg" else "PNG",
                )
            except ValueError:
                raise ProviderError("harborwall_photo_rejected") from None
        return {"mediaType": media_type, "data": b64encode(photo).decode("ascii")}
