from fastapi import HTTPException


def image_url(path: str) -> str:
    return f"/photos/images/{path}"


def optional_image_url(path: str | None, fallback: str | None = None) -> str | None:
    target = path or fallback
    return image_url(target) if target else None


def require_shown_photo(image_path: str | None, shown: str) -> None:
    if not image_path or image_path.rsplit("/", 1)[-1] != shown:
        raise HTTPException(409, detail={"error_code": "PHOTO_CHANGED"})
