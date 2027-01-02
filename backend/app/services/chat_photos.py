import asyncio
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from app.services.image_service import (
    ALLOWED_EXTENSIONS,
    ImageService,
    ImageTooLargeError,
    _flatten_to_rgb,
)

MAX_PHOTOS = 4
MAX_PHOTO_BYTES = 1024 * 1024
MAX_PHOTO_SIDE = 1568
photo_decode_lock = asyncio.Lock()
PHOTO_FINGERPRINTS = "photo_fingerprints"


@dataclass(frozen=True)
class PreparedChatPhoto:
    data: bytes
    fingerprint: str
    uploaded_data: bytes | None


async def prepare_photo_limited(data: bytes, filename: str) -> PreparedChatPhoto:
    async def decode() -> PreparedChatPhoto:
        async with photo_decode_lock:
            return await asyncio.to_thread(prepare_chat_photo, data, filename)

    task = asyncio.create_task(decode())
    task.add_done_callback(
        lambda completed: completed.exception() if not completed.cancelled() else None
    )
    # A cancelled request must not release the lock while its decoder is still running.
    return await asyncio.shield(task)


def prepare_photo(data: bytes, filename: str) -> bytes:
    return prepare_chat_photo(data, filename).data


def prepare_chat_photo(data: bytes, filename: str) -> PreparedChatPhoto:
    extension = Path(filename).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise ValueError("Unsupported photo type")
    try:
        with ImageService._open_bounded(data, extension) as opened:
            original = ImageOps.exif_transpose(opened)
            fingerprint = ImageService._phash_of(original)
            image = _flatten_to_rgb(original)
            image.thumbnail((MAX_PHOTO_SIDE, MAX_PHOTO_SIDE), Image.Resampling.LANCZOS)
            image.info.clear()
            for quality in (85, 70, 55, 40, 25):
                output = BytesIO()
                image.save(output, format="JPEG", quality=quality, optimize=True)
                if output.tell() <= MAX_PHOTO_BYTES:
                    return PreparedChatPhoto(
                        output.getvalue(),
                        fingerprint,
                        data if len(data) <= MAX_PHOTO_BYTES else None,
                    )
    except ImageTooLargeError as error:
        raise ValueError(str(error)) from None
    except Exception:
        raise ValueError("Invalid photo") from None
    raise ValueError("Photo is too large")
