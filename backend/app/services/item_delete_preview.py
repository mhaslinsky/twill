import json
from hashlib import sha256

from sqlalchemy import select

from app.models.item import ItemHistory, ItemImage, WashHistory
from app.models.outfit import Outfit, OutfitItem
from app.models.outfit_record import OutfitWear
from app.services.item_delete_service import _archive_reasons


def snapshot_token(snapshot):
    return sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def deletion_snapshot(db, item):
    holding = select(OutfitItem.outfit_id).where(OutfitItem.item_id == item.id)
    outfits = (
        await db.execute(
            select(Outfit.id, Outfit.name, Outfit.updated_at)
            .where(Outfit.user_id == item.user_id, Outfit.id.in_(holding))
            .order_by(Outfit.id)
        )
    ).all()
    members = (
        await db.execute(
            select(OutfitItem.outfit_id, OutfitItem.item_id)
            .where(OutfitItem.outfit_id.in_([row.id for row in outfits]))
            .order_by(OutfitItem.outfit_id, OutfitItem.item_id)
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
    return {
        "outfits": [
            {"id": str(row.id), "name": row.name, "updated_at": row.updated_at.isoformat()}
            for row in outfits
        ],
        "members": [[str(outfit_id), str(piece_id)] for outfit_id, piece_id in members],
        "images": [str(image.id) for image in images],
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
