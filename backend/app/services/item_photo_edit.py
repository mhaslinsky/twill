import asyncio
import logging

from fastapi import HTTPException, status

from app.models.item import ClothingItem, ItemStatus, ProcessingKind
from app.services import photo_redraw_service as photos
from app.services.image_service import ImageService, owned_backup
from app.services.item_service import ItemService
from app.workers.queues import IMAGE_PROCESSING_KINDS, IMAGE_QUEUE
from app.workers.settings import get_redis_settings

logger = logging.getLogger(__name__)
IMAGE_JOB_BUSY = "Item has a background job in progress"
REDRAW_BUSY = "Photo redraw in progress"
NO_IMAGE = "Item has no image"
NO_BACKUP = "No original image to restore"


def refuse_archived(item: ClothingItem) -> None:
    if item.is_archived:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Item is archived")


def refuse_during_image_job(item: ClothingItem) -> None:
    """The caller holds the row lock, so a job cannot start between this check and the edit."""
    if item.status == ItemStatus.processing and item.processing_kind in IMAGE_PROCESSING_KINDS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=IMAGE_JOB_BUSY,
        )


def refuse_during_redraw(item):
    redraw = item.photo_redraw or {}
    if redraw.get("status") == "generating" and not photos.stale_claim(redraw):
        raise HTTPException(409, REDRAW_BUSY)


def require_image(item):
    if not item.image_path:
        raise HTTPException(400, NO_IMAGE)


def require_backup(item):
    if not owned_backup(item):
        raise HTTPException(400, NO_BACKUP)


async def claim_background_removal(db, item, user_id):
    claim = await ItemService(db).claim_for_image_job(
        item.id, user_id, ProcessingKind.background_removal
    )
    if claim is None:
        raise HTTPException(409, IMAGE_JOB_BUSY)
    return claim


async def enqueue_background_removal(pool_factory, item_id, bg_color, claim, **job_args):
    redis = None
    try:
        redis = await pool_factory(get_redis_settings())
        job = await redis.enqueue_job(
            "remove_item_background_job",
            str(item_id),
            bg_color,
            _job_id=claim.job_id,
            _queue_name=IMAGE_QUEUE,
            final_status=claim.final_status.value,
            **job_args,
        )
        if job is None:
            raise RuntimeError("enqueue_job returned None")
    except Exception as error:
        logger.error("Failed to queue background removal for %s: %s", item_id, error)
        raise HTTPException(500, "Failed to queue background removal") from None
    finally:
        if redis is not None:
            try:
                await redis.aclose()
            except Exception:
                logger.warning("Could not close the background removal queue connection")


async def rotate_photo(db, item, direction):
    try:
        image_service = ImageService()
        async with photos.edit_photo(db, item, fresh_copy=True) as created:
            await asyncio.to_thread(
                image_service.rotate_image,
                item.image_path,
                direction,
                {field: getattr(item, field) for field in photos.PHOTO_FIELDS},
            )
            photos.retain_backup(item)
            await photos.rotate_redraw_source(item, direction, created)
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        ) from None
    except Exception as error:
        logger.error("Failed to rotate image: %s", error)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to rotate image",
        ) from None


async def restore_photo(db, item, *, fresh_copy=False):
    require_backup(item)
    try:
        image_service = ImageService()
        async with photos.edit_photo(db, item, fresh_copy=fresh_copy) as created:
            backup_path = item.original_image_path
            photos.retain_backup(item)
            restored = await asyncio.to_thread(
                image_service.restore_original,
                item.image_path,
                item.original_image_path,
                {field: getattr(item, field) for field in photos.PHOTO_FIELDS},
            )
            photos.swap_photo(item, restored, created)
            item.original_image_path = None
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        ) from None
    except Exception as error:
        logger.error("Failed to restore original image: %s", error)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to restore original image",
        ) from None

    item = await photos.lock_photo(db, item)
    if backup_path not in photos.retained_paths(item).values():
        try:
            image_service.delete_images({"backup": backup_path})
        except OSError:
            logger.exception("Could not remove restored backup for item %s", item.id)


async def choose_photo(db, item, choice):
    refuse_during_image_job(item)
    refuse_during_redraw(item)
    if (item.photo_redraw or {}).get("status") == "generating":
        item.photo_redraw = {**item.photo_redraw, "status": "failed"}
    item_id = item.id
    old_live = photos.live_paths(item)
    paths = await asyncio.to_thread(photos.select_photo, item, choice)
    obsolete = {}
    try:
        if paths and old_live:
            redraw = item.photo_redraw
            protected = {
                *redraw.get("original", {}).values(),
                *redraw.get("redrawn", {}).values(),
                *redraw.get("live", {}).values(),
                *redraw.get("retained", []),
                *(
                    getattr(image, field)
                    for image in item.additional_images
                    for field in photos.PHOTO_FIELDS
                ),
            }
            obsolete = await photos.obsolete_photo_paths(db, item, old_live, protected)
            item.photo_redraw = {
                **redraw,
                **{
                    field: [path for path in redraw[field] if path not in obsolete.values()]
                    for field in ("files", "photo_files", "drawing_files")
                    if field in redraw
                },
            }
        await db.commit()
    except BaseException:
        await db.rollback()
        current = await photos.lock_photo(db, item_id, missing_ok=True)
        owned = set(photos.retained_paths(current).values()) if current is not None else set()
        ImageService().delete_images(
            {field: path for field, path in paths.items() if path not in owned}
        )
        raise
    if obsolete:
        current = await photos.lock_photo(db, item_id, missing_ok=True)
        protected = set(photos.retained_paths(current).values()) if current else set()
        if current is not None:
            protected.update(
                getattr(image, field)
                for image in current.additional_images
                for field in photos.PHOTO_FIELDS
            )
        ImageService().delete_images(
            {field: path for field, path in obsolete.items() if path not in protected}
        )
