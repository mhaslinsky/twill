import asyncio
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


async def prepare_photo_limited(
    data: bytes, filename: str, *, max_bytes: int = MAX_PHOTO_BYTES, output_format: str = "JPEG"
) -> bytes:
    async def decode() -> bytes:
        async with photo_decode_lock:
            return await asyncio.to_thread(
                prepare_photo, data, filename, max_bytes=max_bytes, output_format=output_format
            )

    task = asyncio.create_task(decode())
    task.add_done_callback(
        lambda completed: completed.exception() if not completed.cancelled() else None
    )
    # A cancelled request must not release the lock while its decoder is still running.
    return await asyncio.shield(task)


def prepare_photo(
    data: bytes, filename: str, *, max_bytes: int = MAX_PHOTO_BYTES, output_format: str = "JPEG"
) -> bytes:
    extension = Path(filename).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise ValueError("Unsupported photo type")
    try:
        with ImageService._open_bounded(data, extension) as opened:
            image = _flatten_to_rgb(ImageOps.exif_transpose(opened))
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
    except ImageTooLargeError as error:
        raise ValueError(str(error)) from None
    except Exception:
        raise ValueError("Invalid photo") from None
    raise ValueError("Photo is too large")
