import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.main import app
from app.models.item import WashHistory
from app.models.user import User
from app.utils.auth import get_current_user
from app.utils.timezone import get_user_today
from tests.test_ha_actions import LAUNDRY_DONE, TOKEN, _ha_settings, _held_at_first_write, _item
from tests.test_ha_actions import racing_client as shared_racing_client

racing_client = shared_racing_client

ITEMS = "/api/v1/items"
WASH = f"{ITEMS}/laundry-done"


@pytest.fixture(autouse=True)
def signed_in(test_user):
    app.dependency_overrides[get_current_user] = lambda: test_user


async def test_washes_selected_dirty_copies_only(client, db_session, test_user):
    partial = await _item(db_session, test_user, "shirt")
    partial.quantity = 3
    partial.wears_since_wash = 1
    dirty = await _item(db_session, test_user, "jeans", needs_wash=True)
    clean = await _item(db_session, test_user, "coat")
    reply = await client.post(WASH, json={"item_ids": [str(partial.id), str(clean.id)]})
    assert reply.status_code == 200, reply.text
    assert reply.json() == {"washed_ids": [str(partial.id)], "failed": []}
    await db_session.refresh(partial)
    await db_session.refresh(dirty)
    assert (partial.clean_count, partial.wears_since_wash) == (3, 0)
    assert partial.last_washed_at == get_user_today(test_user)
    assert dirty.needs_wash
    washes = await db_session.scalars(
        select(WashHistory.item_id).where(WashHistory.item_id.in_([partial.id, dirty.id, clean.id]))
    )
    assert washes.all() == [partial.id]


async def test_reports_missing_ids_and_skips_ineligible_pieces(client, db_session, test_user):
    other = User(email=f"laundry-{uuid4()}@example.test", display_name="Other")
    db_session.add(other)
    await db_session.flush()
    foreign = await _item(db_session, other, "shirt", needs_wash=True)
    archived = await _item(db_session, test_user, "jeans", needs_wash=True, is_archived=True)
    glasses = await _item(db_session, test_user, "glasses", needs_wash=True)
    missing = uuid4()
    reply = await client.post(
        WASH, json={"item_ids": list(map(str, (foreign.id, missing, archived.id, glasses.id)))}
    )
    assert reply.status_code == 200, reply.text
    assert reply.json()["washed_ids"] == []
    assert {entry["id"] for entry in reply.json()["failed"]} == {str(foreign.id), str(missing)}
    excluded = [foreign.id, missing, archived.id, glasses.id]
    assert (
        await db_session.scalars(
            select(WashHistory.item_id).where(WashHistory.item_id.in_(excluded))
        )
    ).all() == []


async def test_empty_selection_is_invalid(client):
    assert (await client.post(WASH, json={"item_ids": []})).status_code == 422


async def test_laundry_filters_include_partial_copies(client, db_session, test_user):
    partial = await _item(db_session, test_user, "shirt")
    partial.quantity = partial.wears_since_wash = 2
    worn = await _item(db_session, test_user, "jeans")
    worn.wears_since_wash = 1
    await _item(db_session, test_user, "coat")
    footwear = await _item(db_session, test_user, "sneakers")
    footwear.wears_since_wash = 1
    await db_session.commit()
    for query, expected in (("in_wash", partial), ("worn_since_wash", worn)):
        reply = await client.get(ITEMS, params={query: "true"})
        assert reply.status_code == 200, reply.text
        assert [item["id"] for item in reply.json()["items"]] == [str(expected.id)]
    assert (await client.get(ITEMS, params={"needs_wash": "true"})).json()["items"] == []


async def test_concurrent_laundry_requests_write_one_record_each(
    racing_client, session_maker, db_session, test_user
):
    client, backend_pids = racing_client
    pieces = [
        await _item(db_session, test_user, kind, needs_wash=True) for kind in ("shirt", "jeans")
    ]
    ids = [str(piece.id) for piece in pieces]
    with _held_at_first_write("log_wash", session_maker, backend_pids):
        replies = await asyncio.gather(
            client.post(WASH, json={"item_ids": ids}),
            client.post(WASH, json={"item_ids": ids[::-1]}),
        )
    assert [reply.status_code for reply in replies] == [200, 200]
    assert sorted(len(reply.json()["washed_ids"]) for reply in replies) == [0, 2]
    piece_ids = [piece.id for piece in pieces]
    washes = await db_session.scalars(
        select(WashHistory.item_id).where(WashHistory.item_id.in_(piece_ids))
    )
    assert sorted(washes.all()) == sorted(piece_ids)


async def test_page_and_home_assistant_store_same_laundry_state(client, db_session, test_user):
    page_piece, ha_piece = [
        await _item(db_session, test_user, "shirt", needs_wash=True) for label in range(2)
    ]
    reply = await client.post(WASH, json={"item_ids": [str(page_piece.id)]})
    assert reply.status_code == 200, reply.text
    with _ha_settings(test_user):
        reply = await client.post(LAUNDRY_DONE, headers={"X-HA-Token": TOKEN})
    assert reply.json() == {"ok": True, "washed": 1}
    for piece in (page_piece, ha_piece):
        await db_session.refresh(piece)
        assert (piece.clean_count, piece.needs_wash, piece.wears_since_wash) == (1, False, 0)
        assert piece.last_washed_at == get_user_today(test_user)
