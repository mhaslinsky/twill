"""An outside agent's outfit is refused when a "never with" rule keeps two pieces apart."""

from sqlalchemy import func, select

from app.models.item_rule import ItemRule
from app.models.outfit import Outfit
from app.models.outfit_record import OutfitSuggestion
from tests.test_external_never import suggest
from tests.test_item_rules import JEANS
from tests.test_sock_suggestions import SNEAKERS, TEE, _save


async def _stored(db_session, user):
    return [
        await db_session.scalar(select(func.count()).where(model.user_id == user.id))
        for model in (Outfit, OutfitSuggestion)
    ]


async def test_external_outfits_obey_never_rules_without_requiring_with_items(
    client, db_session, test_user, auth_headers
):
    tee, jeans, shoes, belt = await _save(
        db_session, test_user, {**TEE, "name": "Navy tee"}, JEANS, SNEAKERS, {"type": "belt"}
    )
    rule = ItemRule(item_id=tee.id, kind="never", target_type="jeans")
    db_session.add(rule)
    await db_session.commit()
    refused = await suggest(client, auth_headers, [str(item.id) for item in (jeans, tee, shoes)])
    assert (refused.status_code, refused.json()["detail"]) == (
        409,
        {
            "error_code": "OUTFIT_BREAKS_RULE",
            "message": '"Navy tee" is never worn with jeans',
            "item_ids": [str(tee.id), str(jeans.id)],
        },
    )
    assert await _stored(db_session, test_user) == [0, 0]
    rule.target_type = "hat"
    db_session.add_all(
        [
            ItemRule(item_id=jeans.id, kind="never", target_item_id=belt.id),
            ItemRule(item_id=tee.id, kind="with", target_item_id=belt.id),
        ]
    )
    await db_session.commit()
    saved = await suggest(client, auth_headers, [str(tee.id), str(jeans.id)])
    assert saved.status_code == 201, saved.text
    assert {item["id"] for item in saved.json()["items"]} == {str(tee.id), str(jeans.id)}
    assert await _stored(db_session, test_user) == [1, 1]
