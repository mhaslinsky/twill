from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from app.services.image_service import (
    ALLOWED_EXTENSIONS,
    ImageService,
    ImageTooLargeError,
    _flatten_to_rgb,
)

MAX_PHOTOS = 4
MAX_PHOTO_BYTES = 1024 * 1024
MAX_PHOTO_SIDE = 1568


def prepare_photo(data: bytes, filename: str) -> bytes:
    extension = Path(filename).suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise ValueError("Unsupported photo type")
    try:
        with ImageService._open_bounded(data, extension) as opened:
            image = _flatten_to_rgb(ImageOps.exif_transpose(opened))
            image.thumbnail((MAX_PHOTO_SIDE, MAX_PHOTO_SIDE), Image.Resampling.LANCZOS)
            for quality in (85, 70, 55, 40, 25):
                output = BytesIO()
                image.save(output, format="JPEG", quality=quality, optimize=True)
                if output.tell() <= MAX_PHOTO_BYTES:
                    return output.getvalue()
    except ImageTooLargeError as error:
        raise ValueError(str(error)) from None
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        raise ValueError("Invalid photo") from None
    raise ValueError("Photo is too large")
