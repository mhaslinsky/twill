from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from PIL import Image, UnidentifiedImageError
from pydantic import ValidationError
from sqlalchemy import literal_column, select

from app.database import DbSession
from app.models.outfit import Outfit
from app.models.outfit_record import InspirationImport
from app.models.user import User
from app.services.ai_service import AIDisabledError
from app.services.image_service import ImageService
from app.services.inspiration_service import InspirationService
from app.services.pinned_ai import AddressNotAllowed
from app.services.suggestion_service import OutfitHasWearsError, SuggestionService
from app.services.wear_service import WearService
from app.services.weather_service import WeatherServiceError
from app.utils.auth import get_current_user
from app.utils.rate_limit import rate_limit_by_user

router = APIRouter(prefix="/inspiration", tags=["Inspiration"])
CurrentUser = Annotated[User, Depends(get_current_user)]


def inspiration_error(error: Exception) -> HTTPException | None:
    if isinstance(error, AddressNotAllowed):
        return HTTPException(503, "Image analysis unavailable")
    if isinstance(error, AIDisabledError):
        return HTTPException(503, "Image analysis is disabled")
    if isinstance(error, (ValidationError, RuntimeError, TimeoutError, WeatherServiceError)):
        return HTTPException(502, "Image analysis failed")
    if isinstance(
        error, (ValueError, OSError, UnidentifiedImageError, Image.DecompressionBombError)
    ):
        return HTTPException(422, "Use a valid image and set your location")
    return None


@router.post("", status_code=201)
async def create_inspiration(db: DbSession, user: CurrentUser, image: UploadFile = File(...)):
    await rate_limit_by_user(str(user.id), "inspiration", max_requests=5, window_seconds=60)
    if image.content_type not in {"image/jpeg", "image/png", "image/webp"}:
        raise HTTPException(415, "Use JPEG, PNG or WebP")
    image_bytes = await image.read(10 * 1024 * 1024 + 1)
    if len(image_bytes) > 10 * 1024 * 1024:
        raise HTTPException(413, "Image exceeds 10 MB")
    try:
        return await InspirationService(db).create(user, image_bytes)
    except Exception as error:
        mapped = inspiration_error(error)
        if mapped is None:
            raise
        raise mapped from error


@router.get("")
async def list_inspiration(db: DbSession, user: CurrentUser):
    return await InspirationService(db).list_looks(user.id)


@router.get("/{import_id}/image")
async def inspiration_image(
    import_id: UUID,
    db: DbSession,
    user: CurrentUser,
):
    look = await db.get(InspirationImport, import_id)
    if look is not None:
        if user.id != look.user_id:
            raise HTTPException(401, "Access denied")
        if not look.image_path:
            raise HTTPException(404, "Image not found")
        path = ImageService().get_image_path(look.image_path)
    else:
        outfit = await InspirationService(db).find(None, import_id)
        if outfit is None:
            raise HTTPException(404, "Look not found")
        if user.id != outfit.user_id:
            raise HTTPException(401, "Access denied")
        path = InspirationService(db).image_path(outfit.user_id, outfit.id)
    if not path.is_file():
        raise HTTPException(404, "Image not found")
    return FileResponse(
        path, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"}
    )


def _forget_inspiration(outfit: Outfit) -> None:
    response = outfit.ai_raw_response
    if isinstance(response, dict) and "inspiration" in response:
        outfit.ai_raw_response = {
            key: value for key, value in response.items() if key != "inspiration"
        }


async def prepare_inspiration_delete(import_id: UUID, db: DbSession, user: User, expected=None):
    from app.services.chat_inspiration import look_hash

    await WearService(db).begin(user)
    await db.scalar(select(User).where(User.id == user.id).with_for_update(key_share=True))
    look = await db.scalar(
        select(InspirationImport)
        .where(InspirationImport.id == import_id, InspirationImport.user_id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if look is not None:
        if expected is not None:
            revision = await db.scalar(
                select(literal_column("xmin::text"))
                .select_from(InspirationImport)
                .where(InspirationImport.id == import_id)
            )
            if (
                look_hash(InspirationService(db).response(look)),
                revision,
                look.outfit_id is not None,
            ) != expected:
                raise HTTPException(409, "This has changed. Ask again.")
        image_path = look.image_path
        await db.delete(look)
        outfit = await db.scalar(
            select(Outfit)
            .where(Outfit.id == import_id, Outfit.user_id == user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        # A migrated legacy look keeps its payload, which would list it again.
        if outfit is not None:
            _forget_inspiration(outfit)
        path = ImageService().get_image_path(image_path) if image_path else None
        return path, look.outfit_id is not None

    service = InspirationService(db)
    outfit = await service.find(user.id, import_id, for_update=True)
    if outfit is None:
        raise HTTPException(404, "Look not found")
    if expected is not None:
        revision = await db.scalar(
            select(literal_column("xmin::text")).select_from(Outfit).where(Outfit.id == import_id)
        )
        kept = await SuggestionService(db).outfit_has_wears(outfit.id)
        if (look_hash(service.response(outfit)), revision, kept) != expected:
            raise HTTPException(409, "This has changed. Ask again.")
    path = service.image_path(outfit.user_id, outfit.id)
    kept = False
    try:
        await SuggestionService(db).delete_outfit(outfit)
    except OutfitHasWearsError:
        _forget_inspiration(outfit)
        kept = True
    return path, kept


@router.delete("/{import_id}", status_code=204)
async def delete_inspiration(import_id: UUID, db: DbSession, user: CurrentUser):
    path, _kept = await prepare_inspiration_delete(import_id, db, user)
    await db.commit()
    if path:
        path.unlink(missing_ok=True)
