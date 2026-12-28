"""What an outfit's card shows once its chosen preview is gone."""

from sqlalchemy import select

from app.models.outfit import Outfit
from app.models.outfit_record import OutfitPhoto


async def newest_photo_paths(db, outfit_id):
    return await db.scalar(
        select(OutfitPhoto.paths)
        .where(OutfitPhoto.outfit_id == outfit_id)
        .order_by(OutfitPhoto.created_at.desc(), OutfitPhoto.id.desc())
        .limit(1)
    )


async def leave_preview_choice(db, outfit_ids):
    """Outfits that chose a preview which is gone go back to automatic, with a stored photo."""
    # That package imports most services, this module's callers among them.
    from app.services.outfit_migration.rows import update_outfits

    chosen = (
        await db.execute(
            select(Outfit.id, Outfit.selfie_paths).where(
                Outfit.id.in_(outfit_ids), Outfit.card_image_choice == "preview"
            )
        )
    ).all()
    await update_outfits(db, "card_image_choice", {row.id: "automatic" for row in chosen})
    restored = {
        row.id: paths
        for row in chosen
        if not row.selfie_paths and (paths := await newest_photo_paths(db, row.id))
    }
    await update_outfits(db, "selfie_paths", restored)
