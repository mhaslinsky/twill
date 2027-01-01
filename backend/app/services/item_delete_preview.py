import json
from hashlib import sha256

from sqlalchemy import select

from app.models.item import ItemHistory, ItemImage, WashHistory
from app.models.item_review import ItemReview
from app.models.outfit import Outfit, OutfitItem
from app.models.outfit_record import OutfitPhoto, OutfitWear
from app.models.preview import OutfitPreview
from app.services.chat_clear_out import answer_snapshot
from app.services.item_delete_service import _archive_reasons, outfits_after_removing
from app.services.outfit_tries import tries_among

MAX_SHOWN_OUTFITS = 20


def snapshot_token(snapshot):
    return sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def deletion_summary(item, snapshot):
    tries = set(snapshot["tries"])
    nonempty = {
        outfit_id for outfit_id, piece_id in snapshot["members"] if piece_id != str(item.id)
    }
    outfits = [
        {"name": outfit["name"], "effect": "change" if outfit["id"] in nonempty else "delete"}
        for outfit in snapshot["outfits"]
        if outfit["id"] not in tries
    ]
    return {
        "token": snapshot_token(snapshot),
        "outfits": outfits[:MAX_SHOWN_OUTFITS],
        "more_outfits": max(0, len(outfits) - MAX_SHOWN_OUTFITS),
        "photo_count": len(snapshot["images"])
        + 1
        + sum(photo["removed"] for photo in snapshot["outfit_photos"])
        + len(snapshot["legacy_photos"]),
        "history_count": len(snapshot["history"]) + len(snapshot["washes"]),
    }


async def deletion_snapshot(db, item):
    holding = select(OutfitItem.outfit_id).where(OutfitItem.item_id == item.id)
    outfits = (
        await db.execute(
            select(Outfit.id, Outfit.name, Outfit.updated_at, Outfit.selfie_paths)
            .where(Outfit.user_id == item.user_id, Outfit.id.in_(holding))
            .order_by(Outfit.id)
        )
    ).all()
    holders = {
        row.id: row
        for row in await db.execute(
            select(Outfit.__table__).where(Outfit.id.in_([outfit.id for outfit in outfits]))
        )
    }
    _, _, matches = await outfits_after_removing(db, item.user_id, item.id, holders)
    matching_tries = await tries_among(db, matches.values())
    tries = await tries_among(db, [row.id for row in outfits])
    members = (
        await db.execute(
            select(OutfitItem.outfit_id, OutfitItem.item_id)
            .where(OutfitItem.outfit_id.in_([row.id for row in outfits]))
            .order_by(OutfitItem.outfit_id, OutfitItem.item_id)
        )
    ).all()
    nonempty = {outfit_id for outfit_id, piece_id in members if piece_id != item.id}
    emptied = [row.id for row in outfits if row.id not in nonempty]
    photos = (
        await db.execute(
            select(OutfitPhoto.id, OutfitPhoto.outfit_id, OutfitPhoto.paths)
            .where(OutfitPhoto.outfit_id.in_([row.id for row in outfits]))
            .order_by(OutfitPhoto.id)
        )
    ).all()
    other_selfies = (
        list(
            await db.scalars(
                select(Outfit.selfie_paths).where(
                    Outfit.user_id == item.user_id,
                    Outfit.id.not_in(emptied),
                    Outfit.selfie_paths.is_not(None),
                )
            )
        )
        if photos or any(row.selfie_paths for row in outfits if row.id in emptied)
        else []
    )
    legacy_photos = []
    for outfit in outfits:
        paths = outfit.selfie_paths
        if (
            outfit.id in emptied
            and paths
            and paths not in other_selfies
            and paths not in [photo.paths for photo in photos]
            and paths not in legacy_photos
        ):
            legacy_photos.append(paths)
    previews = (
        await db.execute(
            select(
                OutfitPreview.outfit_id,
                OutfitPreview.paths,
                OutfitPreview.created_at,
                OutfitPreview.claim_id,
                OutfitPreview.started_at,
            )
            .where(OutfitPreview.outfit_id.in_([*holders, *matches.values()]))
            .order_by(OutfitPreview.outfit_id)
        )
    ).all()
    images = (
        await db.execute(
            select(
                ItemImage.id, ItemImage.image_path, ItemImage.thumbnail_path, ItemImage.medium_path
            )
            .where(ItemImage.item_id == item.id)
            .order_by(ItemImage.id)
        )
    ).all()
    washes = list(await db.scalars(select(WashHistory.id).where(WashHistory.item_id == item.id)))
    history = list(await db.scalars(select(ItemHistory.id).where(ItemHistory.item_id == item.id)))
    wears = list(await db.scalars(select(OutfitWear.id).where(OutfitWear.outfit_id.in_(holding))))
    review = await db.get(ItemReview, item.id, populate_existing=True)
    return {
        "outfits": [
            {"id": str(row.id), "name": row.name, "updated_at": row.updated_at.isoformat()}
            for row in outfits
        ],
        "tries": sorted(str(outfit_id) for outfit_id in tries),
        "matching_outfits": sorted(str(outfit_id) for outfit_id in matches.values()),
        "matching_tries": sorted(str(outfit_id) for outfit_id in matching_tries),
        "members": [[str(outfit_id), str(piece_id)] for outfit_id, piece_id in members],
        "images": [str(image.id) for image in images],
        "outfit_photos": [
            {
                "id": str(photo.id),
                "outfit_id": str(photo.outfit_id),
                "paths": photo.paths,
                "removed": photo.outfit_id in emptied and photo.paths not in other_selfies,
            }
            for photo in photos
        ],
        "legacy_photos": legacy_photos,
        "outfit_previews": [
            [
                str(preview.outfit_id),
                preview.paths,
                preview.created_at.isoformat(),
                preview.claim_id,
                preview.started_at.isoformat() if preview.started_at else None,
            ]
            for preview in previews
        ],
        "clear_out_answer": answer_snapshot(review),
        "photo_version": sha256(
            json.dumps(
                [
                    item.image_path,
                    item.thumbnail_path,
                    item.medium_path,
                    item.original_image_path,
                    item.photo_redraw,
                    [list(image) for image in images],
                ],
                default=str,
                sort_keys=True,
            ).encode()
        ).hexdigest(),
        "washes": sorted(str(wash_id) for wash_id in washes),
        "history": sorted(str(history_id) for history_id in history),
        "wears": sorted(str(wear_id) for wear_id in wears),
        "updated_at": item.updated_at.isoformat(),
        "archive_reasons": await _archive_reasons(db, item.id),
    }
