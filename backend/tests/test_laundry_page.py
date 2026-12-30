import asyncio
from uuid import uuid4

import pytest
from sqlalchemy import select

from app.main import app
from app.models.item import WashHistory
from app.models.user import User
from app.utils.auth import get_current_user
from tests.test_ha_actions import _held_at_first_write, _item
from tests.test_ha_actions import racing_client as shared_racing_client

racing_client = shared_racing_client

ITEMS = "/api/v1/items"
WASH = f"{ITEMS}/laundry-done"


@pytest.fixture(autouse=True)
def signed_in(test_user):
    app.dependency_overrides[get_current_user] = lambda: test_user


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
