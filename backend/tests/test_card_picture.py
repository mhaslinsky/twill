"""Which picture Automatic shows, and whether it was drawn (WAR-335)."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event

from app.api.auth import create_access_token
from app.models.outfit_record import OutfitPhoto
from app.models.preview import OutfitPreview
from app.utils.timezone import get_user_today
from tests.test_outfit_read_api import suggest
from tests.test_wear_list import closet, get, relative_of
from tests.test_wear_undo_feedback import record, worn


def paths(name):
    return {"image_path": f"photos/{name}.jpg", "medium_path": f"photos/{name}_medium.jpg"}


async def outfit_with(db, user, *, own=False, drawing=None, choice="automatic", day=None):
    """A saved outfit worn on the day, with the named pictures."""
    day = day or get_user_today(user)
    pieces = (await closet(db, user))[:3]
    outfit = await record(db, user, pieces, scheduled_for=day)
    outfit.card_image_choice = choice
    if own:
        outfit.selfie_paths = paths("own")
    if drawing is not None:
        db.add(OutfitPreview(outfit_id=outfit.id, user_id=user.id, paths=drawing))
    wear = await worn(db, outfit, day, pieces)
    if own:
        db.add(
            OutfitPhoto(outfit_id=outfit.id, user_id=user.id, wear_id=wear.id, paths=paths("own"))
        )
    await db.commit()
    return outfit


async def shown(client, headers, outfit_id):
    """The card picture and whether it was drawn, as each read gives them."""
    single = await get(client, headers, f"/outfits/{outfit_id}")
    listed = await get(client, headers, "/outfits")
    records = await get(client, headers, "/outfit-records", view="all")
    entries = await get(client, headers, "/wears")
    replies = [
        single,
        next(one for one in listed["outfits"] if one["id"] == str(outfit_id)),
        next(one for one in records["outfits"] if one["id"] == str(outfit_id)),
        next(one["outfit"] for one in entries["wears"] if one["outfit"]["id"] == str(outfit_id)),
    ]
    found = {(reply["card_image_url"], reply["card_image_drawn"]) for reply in replies}
    assert len(found) == 1, found
    url, drawn = found.pop()
    return url and url.rsplit("/", 1)[-1], drawn


@pytest.mark.parametrize(
    ("own", "drawing", "choice", "expected"),
    [
        (True, paths("ai"), "automatic", ("own_medium.jpg", False)),
        (False, paths("ai"), "automatic", ("ai_medium.jpg", True)),
        (False, None, "automatic", (None, False)),
        (False, {}, "automatic", (None, False)),
        (False, paths("ai"), "photo", (None, False)),
        (True, paths("ai"), "preview", ("ai_medium.jpg", True)),
        (True, {}, "preview", (None, False)),
    ],
)
async def test_which_picture_the_card_shows(
    client, db_session, test_user, auth_headers, own, drawing, choice, expected
):
    outfit = await outfit_with(db_session, test_user, own=own, drawing=drawing, choice=choice)

    assert await shown(client, auth_headers, outfit.id) == expected


async def test_another_days_photo_stays_apart_from_the_drawn_picture(
    client, db_session, test_user, auth_headers
):
    today = get_user_today(test_user)
    pieces = (await closet(db_session, test_user))[:3]
    outfit = await record(db_session, test_user, pieces)
    db_session.add(OutfitPreview(outfit_id=outfit.id, user_id=test_user.id, paths=paths("ai")))
    earlier = await worn(db_session, outfit, today - timedelta(days=2), pieces)
    await worn(db_session, outfit, today, pieces)
    db_session.add(
        OutfitPhoto(
            outfit_id=outfit.id, user_id=test_user.id, wear_id=earlier.id, paths=paths("then")
        )
    )
    await db_session.commit()

    now, then = (await get(client, auth_headers, "/wears"))["wears"]
    listed = await get(client, auth_headers, "/outfit-records", view="all")

    assert now["outfit"]["card_image_url"].endswith("ai_medium.jpg")
    assert now["outfit"]["card_image_drawn"] is True
    assert now["outfit"]["other_day_photo_url"].endswith("then_medium.jpg")
    assert then["outfit"]["card_image_url"].endswith("then_medium.jpg")
    assert then["outfit"]["card_image_drawn"] is False
    # The outfit list has no day, so any stored photo of theirs beats the drawn one.
    (row,) = listed["outfits"]
    assert row["card_image_url"].endswith("then_medium.jpg")
    assert row["card_image_drawn"] is False


async def test_another_person_never_gets_the_drawn_picture(client, db_session, test_user):
    outfit = await outfit_with(db_session, test_user, drawing=paths("ai"))
    relative, identity = await relative_of(db_session, test_user)
    theirs = {"Authorization": f"Bearer {create_access_token(relative.id, identity.id)}"}

    (seen,) = (await get(client, theirs, "/outfits", family_member_id=test_user.id))["outfits"]

    assert seen["id"] == str(outfit.id)
    assert (seen["card_image_url"], seen["card_image_drawn"]) == (None, False)


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/outfits", {}),
        ("/outfit-records", {"view": "all"}),
        ("/wears", {}),
    ],
)
async def test_a_longer_list_reads_the_previews_in_one_query(
    client, db_session, test_user, auth_headers, path, params
):
    for offset in range(3):
        day = get_user_today(test_user) - timedelta(days=offset)
        await outfit_with(db_session, test_user, drawing=paths(f"ai-{uuid4().hex}"), day=day)
    db_session.expunge_all()
    statements = []

    def observe(_connection, _cursor, statement, *_rest):
        statements.append(statement)

    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", observe)
    try:
        await get(client, auth_headers, path, **params)
    finally:
        event.remove(engine, "before_cursor_execute", observe)

    assert len([one for one in statements if "FROM outfit_previews" in one]) == 1


async def test_the_daily_suggestions_show_the_drawn_picture(
    client, db_session, test_user, auth_headers
):
    pieces = (await closet(db_session, test_user))[:3]
    today = get_user_today(test_user)
    suggestion = await suggest(db_session, test_user, pieces, today)
    db_session.add(
        OutfitPreview(outfit_id=suggestion.outfit_id, user_id=test_user.id, paths=paths("ai"))
    )
    await db_session.commit()

    (row,) = await get(client, auth_headers, "/suggestions", date=str(today), with_outfits=True)

    assert row["outfit"]["card_image_url"].endswith("ai_medium.jpg")
    assert row["outfit"]["card_image_drawn"] is True


async def test_automatic_brings_back_a_photo_removed_while_the_preview_was_chosen(
    client, db_session, test_user, auth_headers
):
    outfit = await outfit_with(db_session, test_user, drawing=paths("ai"))
    for offset, name in ((2, "older"), (1, "shown")):
        db_session.add(
            OutfitPhoto(
                outfit_id=outfit.id,
                user_id=test_user.id,
                paths=paths(name),
                created_at=datetime.now(UTC) - timedelta(days=offset),
            )
        )
    outfit.selfie_paths = paths("shown")
    await db_session.commit()
    url = f"/api/v1/outfits/{outfit.id}/photo"

    async def choose(choice):
        reply = await client.patch(url + "-choice", headers=auth_headers, json={"choice": choice})
        assert reply.status_code == 200, reply.text
        return reply.json()

    await choose("preview")
    assert (
        await client.delete(url, params={"shown": "shown.jpg"}, headers=auth_headers)
    ).status_code == 204
    chosen = await choose("automatic")

    assert chosen["card_image_url"].endswith("older_medium.jpg")
    assert chosen["card_image_drawn"] is False
    single = await get(client, auth_headers, f"/outfits/{outfit.id}")
    records = await get(client, auth_headers, "/outfit-records", view="all")
    assert single["card_image_url"] == chosen["card_image_url"]
    assert records["outfits"][0]["card_image_url"] == chosen["card_image_url"]


async def test_record_wear_previews_are_batched_when_outfits_have_other_day_photos(
    client, db_session, test_user, auth_headers
):
    from app.models.outfit import Outfit
    from app.models.outfit_record import OutfitWear

    today = get_user_today(test_user)
    for offset in range(3):
        outfit = Outfit(user_id=test_user.id, identity_key=str(uuid4()), occasion="casual")
        db_session.add(outfit)
        await db_session.flush()
        earlier = OutfitWear(
            user_id=test_user.id, outfit_id=outfit.id, local_date=today - timedelta(days=offset + 1)
        )
        db_session.add_all(
            [
                earlier,
                OutfitWear(user_id=test_user.id, outfit_id=outfit.id, local_date=today),
                OutfitPreview(outfit_id=outfit.id, user_id=test_user.id, paths=paths("ai")),
            ]
        )
        await db_session.flush()
        db_session.add(
            OutfitPhoto(
                user_id=test_user.id, outfit_id=outfit.id, wear_id=earlier.id, paths=paths("own")
            )
        )
    await db_session.commit()

    statements = []

    def observe(_connection, _cursor, statement, *_rest):
        statements.append(statement)

    engine = db_session.bind.sync_engine
    event.listen(engine, "before_cursor_execute", observe)
    try:
        await get(client, auth_headers, "/outfit-records", page_size=1)
        single = len(statements)
        statements.clear()
        page = await get(client, auth_headers, "/outfit-records", page_size=3)
    finally:
        event.remove(engine, "before_cursor_execute", observe)

    assert len(page["outfits"]) == 3
    assert sum("FROM outfit_previews" in statement for statement in statements) == 1
    assert len(statements) == single
