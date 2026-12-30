from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, select, update

from app.models.considering import ItemPurchase
from app.models.item import ClothingItem, ItemHistory, ItemStatus
from app.models.learning import ItemPairScore, UserLearningProfile
from app.models.outfit import Outfit, OutfitItem, OutfitSource, OutfitStatus, UserFeedback
from app.models.outfit_record import OutfitWear
from app.models.user import User
from app.services.learning_service import LearningService

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
async def cleanup_account(db_session, test_user):
    user_id = test_user.id
    yield
    await db_session.rollback()
    await db_session.execute(delete(User).where(User.id == user_id))
    await db_session.commit()


async def seed_outfit(db_session, user_id):
    items = [
        ClothingItem(
            user_id=user_id,
            type=item_type,
            image_path="fixture.png",
            status=ItemStatus.ready,
            primary_color=color,
            style=["casual"],
        )
        for item_type, color in (("shirt", "navy"), ("pants", "black"))
    ]
    outfit = Outfit(
        user_id=user_id,
        occasion="work",
        status=OutfitStatus.accepted,
        source=OutfitSource.on_demand,
        weather_data={"temperature": 20},
        rating=4,
    )
    db_session.add_all([*items, outfit])
    await db_session.flush()
    db_session.add_all(
        OutfitItem(outfit_id=outfit.id, item_id=item.id, position=position)
        for position, item in enumerate(items)
    )
    db_session.add(
        UserFeedback(
            outfit_id=outfit.id,
            accepted=True,
            rating=4,
            comfort_rating=3,
            style_rating=5,
            worn_at=date(2026, 10, 1),
        )
    )
    wear = OutfitWear(
        outfit_id=outfit.id,
        user_id=user_id,
        local_date=date(2026, 10, 1),
        comfort_rating=3,
        style_rating=5,
    )
    db_session.add(wear)
    await db_session.flush()
    db_session.add_all(
        ItemHistory(
            item_id=item.id, outfit_id=outfit.id, outfit_wear_id=wear.id, worn_at=wear.local_date
        )
        for item in items
    )
    await db_session.commit()
    return outfit, items


def snapshot(profile):
    return {
        field: getattr(profile, field)
        for field in (
            "learned_color_scores",
            "learned_style_scores",
            "learned_occasion_patterns",
            "learned_weather_preferences",
            "learned_temporal_patterns",
            "feedback_count",
            "outfits_rated",
            "overall_acceptance_rate",
            "average_overall_rating",
            "average_comfort_rating",
            "average_style_rating",
        )
    }


EMPTY_PROFILE = {
    "learned_color_scores": {},
    "learned_style_scores": {},
    "learned_occasion_patterns": {},
    "learned_weather_preferences": {},
    "learned_temporal_patterns": {},
    "feedback_count": 0,
    "outfits_rated": 0,
    "overall_acceptance_rate": None,
    "average_overall_rating": None,
    "average_comfort_rating": None,
    "average_style_rating": None,
}


@pytest.mark.parametrize("removal", ["deleted", "unowned", "no_signal"])
async def test_recompute_resets_stale_profile_and_pairs(db_session, test_user, removal):
    user_id = test_user.id
    outfit, items = await seed_outfit(db_session, user_id)
    service = LearningService(db_session)
    profile = await service.recompute_learning_profile(user_id)
    profile.learned_temporal_patterns = {"friday": {"occasion_override": "casual"}}
    profile.last_computed_at = datetime(2020, 1, 1, tzinfo=UTC)
    await db_session.commit()
    assert profile.feedback_count == 1
    assert await db_session.scalar(select(ItemPairScore).where(ItemPairScore.user_id == user_id))

    if removal != "unowned":
        await db_session.execute(delete(ItemHistory).where(ItemHistory.outfit_id == outfit.id))
        await db_session.execute(delete(OutfitWear).where(OutfitWear.outfit_id == outfit.id))
        await db_session.execute(update(Outfit).where(Outfit.id == outfit.id).values(rating=None))
    if removal == "deleted":
        await db_session.execute(delete(Outfit).where(Outfit.id == outfit.id))
    elif removal == "unowned":
        db_session.add(ItemPurchase(item_id=items[0].id))
    else:
        outfit.status = OutfitStatus.pending
        await db_session.execute(delete(UserFeedback).where(UserFeedback.outfit_id == outfit.id))
    await db_session.commit()

    profile = await service.recompute_learning_profile(user_id)
    await db_session.refresh(profile)
    assert snapshot(profile) == EMPTY_PROFILE
    assert profile.last_computed_at > datetime(2020, 1, 1, tzinfo=UTC)
    assert not await db_session.scalar(
        select(ItemPairScore).where(ItemPairScore.user_id == user_id)
    )
    assert snapshot(await service.recompute_learning_profile(user_id)) == EMPTY_PROFILE


@pytest.mark.parametrize("stored", ["missing", "malformed"])
async def test_recompute_empty_account_creates_or_replaces_profile(db_session, test_user, stored):
    user_id = test_user.id
    if stored == "malformed":
        db_session.add(
            UserLearningProfile(
                user_id=user_id,
                learned_color_scores={"navy": "high"},
                learned_style_scores=["casual"],
                learned_occasion_patterns={"work": "often"},
                learned_weather_preferences={"mild": []},
                learned_temporal_patterns={"friday": "often"},
                feedback_count=9,
                outfits_rated=9,
                overall_acceptance_rate=Decimal("0.9"),
                average_overall_rating=Decimal("4"),
                average_comfort_rating=Decimal("4"),
                average_style_rating=Decimal("4"),
            )
        )
        await db_session.commit()
    profile = await LearningService(db_session).recompute_learning_profile(user_id)
    await db_session.refresh(profile)
    assert snapshot(profile) == EMPTY_PROFILE
    assert profile.last_computed_at is not None
