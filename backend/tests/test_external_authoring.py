"""External outfit authoring: the agent-facing write surface for suggestions
(POST /outfits/suggestions).

Covers persistence as Outfit(source=external), ownership enforcement, the
authoring attributes (season/formality/palette/notes), and availability with
internal AI off.
"""

from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.models.item import ClothingItem, ItemStatus
from app.models.user import User


def _make_item(user_id, item_type="shirt", **kwargs) -> ClothingItem:
    return ClothingItem(
        user_id=user_id,
        type=item_type,
        image_path=f"test/{uuid4()}.jpg",
        status=ItemStatus.ready,
        **kwargs,
    )


async def _make_wardrobe(
    db_session: AsyncSession, user: User, types: list[str]
) -> list[ClothingItem]:
    items = [_make_item(user.id, item_type=t) for t in types]
    db_session.add_all(items)
    await db_session.commit()
    return items


async def _make_foreign_item(db_session: AsyncSession) -> ClothingItem:
    unique_id = str(uuid4())[:8]
    other = User(
        id=uuid4(),
        external_id=f"other-user-{unique_id}",
        email=f"other-{unique_id}@example.com",
        display_name="Other User",
        timezone="UTC",
        is_active=True,
        onboarding_completed=False,
    )
    db_session.add(other)
    await db_session.flush()
    item = _make_item(other.id)
    db_session.add(item)
    await db_session.commit()
    return item


# --- POST /outfits/suggestions ----------------------------------------------


@pytest.mark.asyncio
async def test_create_suggestion_persists_external_outfit(
    client: AsyncClient, test_user, auth_headers, db_session: AsyncSession
):
    shirt, jeans, sneakers = await _make_wardrobe(
        db_session, test_user, ["shirt", "jeans", "sneakers"]
    )

    resp = await client.post(
        "/api/v1/outfits/suggestions",
        json={
            "items": [str(sneakers.id), str(shirt.id), str(jeans.id)],
            "occasion": "casual",
            "name": "Weekend look",
            "reasoning": "Light layers for a mild day",
            "style_notes": "Roll the sleeves",
            "season": "Summer",
            "formality": "casual",
            "palette": ["Navy", " white ", "Khaki", "tan"],
            "notes": "Pairs well with the canvas tote",
            "scheduled_for": "2026-08-01",
        },
        headers=auth_headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["source"] == "external"
    assert body["status"] == "pending"
    assert body["occasion"] == "casual"
    assert body["name"] == "Weekend look"
    assert body["reasoning"] == "Light layers for a mild day"
    assert body["style_notes"] == "Roll the sleeves"
    assert body["season"] == "summer"
    assert body["formality"] == "casual"
    assert body["palette"] == ["navy", "white", "tan"]
    assert body["notes"] == "Pairs well with the canvas tote"
    assert body["scheduled_for"] == "2026-08-01"
    # Positions follow the request order
    assert [i["id"] for i in body["items"]] == [str(sneakers.id), str(shirt.id), str(jeans.id)]
    listed = await client.get("/api/v1/outfits?source=external", headers=auth_headers)
    assert listed.status_code == 200, listed.text
    assert body["id"] in [outfit["id"] for outfit in listed.json()["outfits"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["plain", "empty-palette", "ai-off"])
async def test_create_suggestion_defaults_and_pending_state(
    client: AsyncClient, test_user, auth_headers, db_session: AsyncSession, monkeypatch, variant
):
    if variant == "ai-off":
        monkeypatch.setattr(
            "app.services.ai_service.get_settings", lambda: Settings(ai_internal_enabled=False)
        )
    shirt, jeans = await _make_wardrobe(db_session, test_user, ["shirt", "jeans"])

    resp = await client.post(
        "/api/v1/outfits/suggestions",
        json={
            "items": [str(shirt.id), str(jeans.id)],
            "occasion": "office" if variant == "empty-palette" else "casual",
            **({"palette": []} if variant == "empty-palette" else {}),
        },
        headers=auth_headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["season"] is None
    assert body["formality"] is None
    # palette=[] collapses to null
    assert body["palette"] is None
    assert body["notes"] is None
    assert body["name"] is None
    assert body["status"] == "pending"
    assert body["feedback"] is None
    assert body["scheduled_for"] is not None
    assert body["source"] == "external"


@pytest.mark.asyncio
async def test_create_suggestion_rejects_foreign_item(
    client: AsyncClient, test_user, auth_headers, db_session: AsyncSession
):
    (shirt,) = await _make_wardrobe(db_session, test_user, ["shirt"])
    foreign = await _make_foreign_item(db_session)

    resp = await client.post(
        "/api/v1/outfits/suggestions",
        json={"items": [str(shirt.id), str(foreign.id)], "occasion": "casual"},
        headers=auth_headers,
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["error_code"] == "OUTFIT_ITEM_OWNERSHIP"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"occasion": "space-walk"},
        {"occasion": "casual", "source": "manual"},
        {"occasion": "casual", "palette": [f"color-{index}" for index in range(11)]},
        {"occasion": "casual", "notes": "x" * 2001},
    ],
    ids=["occasion", "source", "palette-size", "notes-size"],
)
async def test_create_suggestion_rejects_invalid_attributes(
    client: AsyncClient, test_user, auth_headers, db_session: AsyncSession, fields
):
    (shirt,) = await _make_wardrobe(db_session, test_user, ["shirt"])

    resp = await client.post(
        "/api/v1/outfits/suggestions",
        json={"items": [str(shirt.id)], **fields},
        headers=auth_headers,
    )
    assert resp.status_code == 422, resp.text


# --- POST /outfits/studio ----------------------------------------------------


@pytest.mark.asyncio
async def test_studio_accepts_authoring_attributes(
    client: AsyncClient, test_user, auth_headers, db_session: AsyncSession
):
    shirt, jeans = await _make_wardrobe(db_session, test_user, ["shirt", "jeans"])

    resp = await client.post(
        "/api/v1/outfits/studio",
        json={
            "items": [str(shirt.id), str(jeans.id)],
            "occasion": "casual",
            "season": "spring",
            "formality": "casual",
            "palette": ["green"],
            "notes": "Studio compose with attributes",
        },
        headers=auth_headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["source"] == "manual"
    assert body["season"] == "spring"
    assert body["formality"] == "casual"
    assert body["palette"] == ["green"]
    assert body["notes"] == "Studio compose with attributes"
