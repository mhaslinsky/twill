"""Reads wears from outfit_wears and their item history, a page at a time."""

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from uuid import UUID

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only, selectinload

from app.models.item import ClothingItem, ItemHistory
from app.models.outfit import FamilyOutfitRating, Outfit, OutfitItem
from app.models.outfit_record import OutfitPhoto, OutfitWear
from app.models.preview import OutfitPreview
from app.services.outfit_photo_service import shows_preview, wear_photo_paths
from app.utils.timezone import resolve_timezone


@dataclass
class WornPiece:
    item: ClothingItem
    layer_type: str | None


@dataclass
class WearEntry:
    wear: OutfitWear
    outfit: Outfit
    pieces: list[WornPiece]
    occasion: str
    photo_paths: dict | None
    other_day_paths: dict | None
    preview_paths: dict | None


async def latest_wears(db: AsyncSession, outfit_ids: Sequence[UUID]) -> dict[UUID, OutfitWear]:
    """The latest wear of each outfit."""
    newest = (OutfitWear.local_date.desc(), OutfitWear.id.desc())
    return {
        wear.outfit_id: wear
        for wear in await db.scalars(
            select(OutfitWear)
            .where(OutfitWear.outfit_id.in_(outfit_ids))
            .distinct(OutfitWear.outfit_id)
            .order_by(OutfitWear.outfit_id, *newest)
        )
    }


async def wear_occasions(db: AsyncSession, wear_ids: list[UUID]) -> dict[UUID, str]:
    """A wear's occasion is that of its newest history row, by created_at and then ID."""
    occasions: dict[UUID, str] = {}
    for wear_id, occasion in await db.execute(
        select(ItemHistory.outfit_wear_id, ItemHistory.occasion)
        .where(ItemHistory.outfit_wear_id.in_(wear_ids), ItemHistory.occasion.is_not(None))
        .order_by(ItemHistory.created_at.desc(), ItemHistory.id.desc())
    ):
        occasions.setdefault(wear_id, occasion)
    return occasions


class WearListService:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def get_page(
        self,
        user_id: UUID,
        *,
        date_from: date | None,
        date_to: date | None,
        before: date | None,
        timezone: str | None,
        page: int,
        page_size: int,
        wear_id: UUID | None = None,
        include_details: bool = True,
        offset: int | None = None,
    ) -> tuple[list[WearEntry], int]:
        conditions = [OutfitWear.user_id == user_id]
        if wear_id is not None:
            conditions.append(OutfitWear.id == wear_id)
        if date_from is not None:
            conditions.append(OutfitWear.local_date >= date_from)
        if date_to is not None:
            conditions.append(OutfitWear.local_date <= date_to)
        if before is not None:
            conditions.append(OutfitWear.local_date < before)
        total = await self.db.scalar(
            select(func.count()).select_from(OutfitWear).where(*conditions)
        )
        wears = list(
            await self.db.scalars(
                select(OutfitWear)
                .where(*conditions)
                .order_by(OutfitWear.local_date.desc(), OutfitWear.id.desc())
                .offset((page - 1) * page_size if offset is None else offset)
                .limit(page_size)
            )
        )
        return await self._load(user_id, timezone, wears, include_details), total or 0

    async def _load(
        self, user_id: UUID, timezone: str | None, wears: list[OutfitWear], include_details: bool
    ) -> list[WearEntry]:
        if not wears:
            return []
        outfit_ids = {wear.outfit_id for wear in wears}
        wear_ids = [wear.id for wear in wears]
        links = selectinload(Outfit.items)
        options = (
            (
                links.selectinload(OutfitItem.item),
                selectinload(Outfit.feedback),
                selectinload(Outfit.family_ratings).selectinload(FamilyOutfitRating.user),
            )
            if include_details
            else (load_only(Outfit.id, Outfit.occasion), links)
        )
        outfits = {
            outfit.id: outfit
            for outfit in await self.db.scalars(
                select(Outfit).where(Outfit.id.in_(outfit_ids)).options(*options)
            )
        }
        worn: dict[UUID, dict[UUID, ClothingItem]] = defaultdict(dict)
        occasions = await wear_occasions(self.db, wear_ids) if include_details else {}
        for wear_id, item in await self.db.execute(
            select(ItemHistory.outfit_wear_id, ClothingItem)
            .join(ClothingItem, ClothingItem.id == ItemHistory.item_id)
            .where(ItemHistory.outfit_wear_id.in_(wear_ids))
            .order_by(ItemHistory.created_at.desc(), ItemHistory.id.desc())
        ):
            worn[wear_id][item.id] = item
        photos = (
            list(
                await self.db.scalars(
                    select(OutfitPhoto)
                    .where(
                        OutfitPhoto.user_id == user_id,
                        or_(
                            OutfitPhoto.wear_id.in_(wear_ids), OutfitPhoto.outfit_id.in_(outfit_ids)
                        ),
                    )
                    .order_by(OutfitPhoto.created_at.desc(), OutfitPhoto.id.desc())
                )
            )
            if include_details
            else []
        )
        day_photos = wear_photo_paths(wears, photos, resolve_timezone(timezone))
        newest_photos: dict[UUID, dict] = {}
        for photo in photos:
            newest_photos.setdefault(photo.outfit_id, photo.paths)
        preview_ids = {
            wear.outfit_id
            for wear in wears
            if include_details
            and shows_preview(outfits[wear.outfit_id].card_image_choice, day_photos[wear.id])
        }
        previews = dict(
            (
                await self.db.execute(
                    select(OutfitPreview.outfit_id, OutfitPreview.paths).where(
                        OutfitPreview.outfit_id.in_(preview_ids)
                    )
                )
            )
            .tuples()
            .all()
        )

        entries = []
        for wear in wears:
            outfit = outfits[wear.outfit_id]
            links = {link.item_id: link for link in outfit.items}
            after_pieces = max((link.position for link in outfit.items), default=-1) + 1
            ordered = sorted(
                worn[wear.id].values(),
                key=lambda item: (
                    links[item.id].position if item.id in links else after_pieces,
                    item.type,
                    str(item.id),
                ),
            )
            entries.append(
                WearEntry(
                    wear=wear,
                    outfit=outfit,
                    pieces=[
                        WornPiece(item, links[item.id].layer_type if item.id in links else None)
                        for item in ordered
                    ],
                    occasion=occasions.get(wear.id) or outfit.occasion,
                    photo_paths=day_photos[wear.id],
                    other_day_paths=(
                        outfit.selfie_paths
                        if include_details and outfit.user_id == user_id
                        else None
                    )
                    or newest_photos.get(outfit.id),
                    preview_paths=previews.get(outfit.id),
                )
            )
        return entries
