import asyncio
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from io import BytesIO
from pathlib import Path
from typing import TypeVar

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


async def prepare_photo_limited(
    data: bytes, filename: str, *, max_bytes: int = MAX_PHOTO_BYTES, output_format: str = "JPEG"
) -> bytes:
    return await decode_photo_limited(
        partial(prepare_photo, data, filename, max_bytes=max_bytes, output_format=output_format)
    )


async def prepare_chat_photo_limited(data: bytes, filename: str) -> PreparedChatPhoto:
    return await decode_photo_limited(partial(prepare_chat_photo, data, filename))


PhotoResult = TypeVar("PhotoResult", bytes, PreparedChatPhoto)


async def decode_photo_limited(decode_photo: Callable[[], PhotoResult]) -> PhotoResult:
    async def decode() -> PhotoResult:
        async with photo_decode_lock:
            return await asyncio.to_thread(decode_photo)

    task = asyncio.create_task(decode())
    task.add_done_callback(
        lambda completed: completed.exception() if not completed.cancelled() else None
    )
    # A cancelled request must not release the lock while its decoder is still running.
    return await asyncio.shield(task)


def prepare_photo(
    data: bytes, filename: str, *, max_bytes: int = MAX_PHOTO_BYTES, output_format: str = "JPEG"
) -> bytes:
    with open_photo(data, filename) as original:
        encoded = encode_photo(original, max_bytes=max_bytes, output_format=output_format)
    if encoded is None:
        raise ValueError("Photo is too large")
    return encoded


def prepare_chat_photo(data: bytes, filename: str) -> PreparedChatPhoto:
    with open_photo(data, filename) as original:
        fingerprint = ImageService._phash_of(original)
        encoded = encode_photo(original, max_bytes=MAX_PHOTO_BYTES, output_format="JPEG")
    if encoded is None:
        raise ValueError("Photo is too large")
    return PreparedChatPhoto(encoded, fingerprint, data if len(data) <= MAX_PHOTO_BYTES else None)


@contextmanager
def open_photo(data: bytes, filename: str):
    extension = Path(filename).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise ValueError("Unsupported photo type")
    try:
        with ImageService._open_bounded(data, extension) as opened:
            yield ImageOps.exif_transpose(opened)
    except ImageTooLargeError as error:
        raise ValueError(str(error)) from None
    except Exception:
        raise ValueError("Invalid photo") from None


def encode_photo(original: Image.Image, *, max_bytes: int, output_format: str) -> bytes | None:
    image = _flatten_to_rgb(original)
    image.thumbnail((MAX_PHOTO_SIDE, MAX_PHOTO_SIDE), Image.Resampling.LANCZOS)
    image.info.clear()
    while True:
        for quality in (85, 70, 55, 40, 25) if output_format == "JPEG" else (85,):
            output = BytesIO()
            image.save(output, format=output_format, quality=quality, optimize=True)
            if output.tell() <= max_bytes:
                return output.getvalue()
        if image.size == (1, 1):
            break
        image.thumbnail(
            tuple(max(1, side * 3 // 4) for side in image.size), Image.Resampling.LANCZOS
        )
    return None
