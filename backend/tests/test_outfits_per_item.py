from datetime import date
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.item import ClothingItem, ItemStatus
from app.models.outfit import Outfit, OutfitItem, OutfitSource, OutfitStatus
from app.models.user import User


def _item(user_id, item_type: str) -> ClothingItem:
    return ClothingItem(
        user_id=user_id,
        type=item_type,
        image_path=f"test/{uuid4()}.jpg",
        status=ItemStatus.ready,
    )


def _outfit(user_id, items, **kwargs) -> Outfit:
    fields = {
        "occasion": "casual",
        "scheduled_for": date.today(),
        "status": OutfitStatus.pending,
        "source": OutfitSource.manual,
    }
    fields.update(kwargs)
    outfit = Outfit(user_id=user_id, **fields)
    outfit.items = [
        OutfitItem(item_id=item.id, position=position) for position, item in enumerate(items)
    ]
    return outfit


async def _seed(db_session: AsyncSession, user_id) -> tuple[dict[str, ClothingItem], dict]:
    items = {name: _item(user_id, name) for name in ("shirt", "jeans", "sneakers", "skirt")}
    db_session.add_all(items.values())
    await db_session.flush()
    shirt, jeans, sneakers, skirt = (
        items[name] for name in ("shirt", "jeans", "sneakers", "skirt")
    )
    outfits = {
        "dated": _outfit(user_id, [shirt, jeans, sneakers]),
        "lookbook": _outfit(user_id, [shirt, skirt, sneakers], scheduled_for=None, name="Look"),
        "without-shirt": _outfit(user_id, [jeans, sneakers]),
    }
    db_session.add_all(outfits.values())
    await db_session.commit()
    return items, {str(outfit.id): key for key, outfit in outfits.items()}


@pytest.mark.parametrize("entry_point", ["list", "bulk-delete"])
async def test_item_filter_selects_outfits_that_contain_the_item(
    client: AsyncClient,
    db_session: AsyncSession,
    test_user,
    auth_headers,
    entry_point,
):
    user_id = test_user.id
    items, keys_by_id = await _seed(db_session, user_id)
    filters = {"item_id": str(items["shirt"].id)}
    expected = {"dated", "lookbook"}

    if entry_point == "list":
        unused = _item(user_id, "coat")
        db_session.add(unused)
        await db_session.commit()
        empty = await client.get(
            "/api/v1/outfits", params={"item_id": str(unused.id)}, headers=auth_headers
        )
        assert empty.status_code == 200
        assert empty.json()["total"] == 0
        response = await client.get("/api/v1/outfits", params=filters, headers=auth_headers)
        assert response.status_code == 200
        body = response.json()
        matched = {outfit["id"] for outfit in body["outfits"]}
        assert body["total"] == len(expected)
    else:
        response = await client.post(
            "/api/v1/outfits/bulk/delete",
            json={"select_all": True, "filters": filters},
            headers=auth_headers,
        )
        assert response.status_code == 200
        db_session.expire_all()
        remaining = await db_session.scalars(select(Outfit.id).where(Outfit.user_id == user_id))
        matched = set(keys_by_id) - {str(outfit_id) for outfit_id in remaining}

    assert {keys_by_id[outfit_id] for outfit_id in matched} == expected


async def test_another_users_item_lists_none_of_their_outfits(
    client: AsyncClient, db_session: AsyncSession, test_user, auth_headers
):
    other_id = uuid4()
    other = User(
        id=other_id,
        external_id=f"other-{other_id}",
        email=f"other-{other_id}@example.com",
        display_name="Other",
        timezone="UTC",
        is_active=True,
        onboarding_completed=True,
        email_verified=True,
    )
    db_session.add(other)
    await db_session.flush()
    other_items, _ = await _seed(db_session, other.id)
    await _seed(db_session, test_user.id)

    response = await client.get(
        "/api/v1/outfits", params={"item_id": str(other_items["shirt"].id)}, headers=auth_headers
    )

    assert response.status_code == 200
    assert response.json()["total"] == 0


async def test_item_filter_requires_sign_in(client: AsyncClient):
    response = await client.get("/api/v1/outfits", params={"item_id": str(uuid4())})

    assert response.status_code == 401
