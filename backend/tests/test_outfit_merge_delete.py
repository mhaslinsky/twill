"""Merged outfit deletion and lookup after live merges."""

from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.models.ai_call import AICall
from app.models.considering import ItemPurchase
from app.models.item import ClothingItem
from app.models.outfit import Outfit
from app.models.outfit_record import (
    OutfitIdMap,
    OutfitWear,
)
from app.services.ai_call_query_service import AICallQueryService
from app.services.outfit_repoint import delete_merged_outfits
from tests.outfit_migration_helpers import (
    CREATED,
    empty_database,  # noqa: F401
    seed_outfit,
    seed_user,
    write_file,
)

DAY = date(2026, 3, 10)


async def _merged_pair(db_session):
    """A survivor and the row mapped into it, with nothing left pointing at the latter."""
    user = await seed_user(db_session)
    survivor = await seed_outfit(db_session, user)
    merged = await seed_outfit(db_session, user, day=1)
    for old in (survivor, merged):
        db_session.add(
            OutfitIdMap(old_outfit_id=old.id, new_outfit_id=survivor.id, user_id=user.id)
        )
    await db_session.commit()
    return user, survivor, merged


@pytest.mark.parametrize("column", ["replaces_outfit_id", "cloned_from_outfit_id", "wear"])
async def test_a_row_still_pointing_at_a_merged_outfit_stops_the_delete(db_session, column):
    user, survivor, merged = await _merged_pair(db_session)
    if column == "wear":
        holder = OutfitWear(outfit_id=merged.id, user_id=user.id, local_date=DAY)
        db_session.add(holder)
        await db_session.flush()
    else:
        holder = survivor
        setattr(survivor, column, merged.id)
        await db_session.flush()

    with pytest.raises(ValueError, match=f"still point.*{holder.id}"):
        await delete_merged_outfits(db_session, user.id, [merged.id])

    assert await db_session.scalar(select(Outfit.id).where(Outfit.id == merged.id))


async def test_a_photo_the_survivor_took_over_stays_on_disk(db_session, storage_root):
    user, survivor, merged = await _merged_pair(db_session)
    path = f"{user.id}/worn.jpg"
    photo = write_file(Path(storage_root), path)
    survivor.selfie_paths = merged.selfie_paths = {"image_path": path}
    await db_session.commit()

    await delete_merged_outfits(db_session, user.id, [merged.id])
    await db_session.commit()

    assert photo.is_file()


async def test_links_among_the_deleted_rows_do_not_count(db_session):
    user, survivor, merged = await _merged_pair(db_session)
    third = await seed_outfit(db_session, user, day=2, replaces_outfit_id=merged.id)
    merged.cloned_from_outfit_id = third.id
    db_session.add(OutfitIdMap(old_outfit_id=third.id, new_outfit_id=survivor.id, user_id=user.id))
    await db_session.commit()
    survivor_id = survivor.id

    assert await delete_merged_outfits(db_session, user.id, [merged.id, third.id]) == 2
    assert list(await db_session.scalars(select(Outfit.id))) == [survivor_id]


@pytest.mark.parametrize("case", ["survivor", "other_user"])
async def test_a_survivor_or_another_users_outfit_is_refused(db_session, case):
    user, survivor, merged = await _merged_pair(db_session)
    owner, target, message = user, survivor, "Survivors"
    if case == "other_user":
        owner, target, message = await seed_user(db_session), merged, "Not outfits of user"

    with pytest.raises(ValueError, match=f"{message}.*{target.id}"):
        await delete_merged_outfits(db_session, owner.id, [target.id])


async def test_old_call_ids_still_find_the_merged_outfit(db_session):
    user, survivor, merged = await _merged_pair(db_session)
    shirt = ClothingItem(user_id=user.id, type="shirt", image_path="item.jpg")
    db_session.add(shirt)
    await db_session.flush()
    survivor.source_item_id = shirt.id
    call = AICall(
        id=uuid4(),
        user_id=user.id,
        feature="considering_preview",
        resource_type="outfit",
        resource_id=merged.id,
        provider="local",
        requested_model="vision",
        request_bytes=1,
        request_sha256="hash",
        prompt_bytes=1,
        prompt_sha256="hash",
        images=[],
        latency_ms=1,
        outcome="success",
        created_at=CREATED,
    )
    db_session.add_all([call, ItemPurchase(item_id=shirt.id, state="considering")])
    await delete_merged_outfits(db_session, user.id, [merged.id])
    await db_session.commit()

    read = await AICallQueryService(db_session).get(user.id, call.id)

    assert [one.kind for one in read.feedback] == ["purchase"]


async def test_an_outfit_the_map_does_not_merge_is_refused(db_session):
    user = await seed_user(db_session)
    outfit = await seed_outfit(db_session, user)
    await db_session.commit()

    with pytest.raises(ValueError, match=f"Not merged.*{outfit.id}"):
        await delete_merged_outfits(db_session, user.id, [outfit.id])

    assert await db_session.scalar(select(Outfit.id).where(Outfit.id == outfit.id))
