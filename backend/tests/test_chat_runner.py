import asyncio
import json
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from io import BytesIO
from itertools import count
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from PIL import Image
from redis.asyncio import Redis
from sqlalchemy import func, select

from app.config import get_settings
from app.models.chat import ChatEvent, ChatPhoto, ChatTurn, ConnectionKind, EventKind, TurnStatus
from app.models.chat_connection import ChatConnection as SavedConnection
from app.models.considering import ItemPurchase
from app.models.item import ClothingItem, ItemStatus
from app.models.item_review import ReviewOutcome
from app.models.item_rule import ItemRule
from app.models.outfit import Outfit
from app.models.outfit_record import InspirationImport
from app.models.preference import UserPreference
from app.models.trip import Trip
from app.models.user import User
from app.services import chat_connection, chat_runner, chat_store, chat_tools
from app.services.chat_connection import ScriptedConnection
from app.services.chat_runner import ChatRunner
from app.services.chat_store import ChatStore
from app.services.clear_out_service import ClearOutService
from app.services.image_service import ImageService
from app.services.item_service import ItemService
from app.services.own_key_connection import HISTORY_BYTES, history_messages, wire
from app.services.weather_service import WeatherService
from app.utils.piece_rules import leg_length
from app.utils.rate_limit import build_key
from app.utils.timezone import get_user_today
from tests.test_outfit_read_api import suggest, wardrobe
from tests.test_trips import capture
from tests.test_wear_undo_feedback import record, worn

HANG_TIMEOUT = 20


async def test_trip_lookup_includes_past_trips_and_excludes_other_users(
    db_session, session_maker, test_user
):
    other = User(external_id=str(uuid4()), email=f"{uuid4()}@example.com", display_name="Other")
    db_session.add(other)
    await db_session.flush()
    past = get_user_today(test_user) - timedelta(days=30)
    trips = [
        Trip(
            user_id=owner.id,
            destination=destination,
            start_date=past,
            end_date=past,
            occasions=["casual"],
            days=[],
            packing=[],
        )
        for owner, destination in ((test_user, "Paris"), (other, "Private"))
    ]
    db_session.add_all(trips)
    await db_session.commit()
    tools = chat_tools.bind_tools(session_maker, test_user.id)
    result = await tools["find_trips"].run({})
    assert [trip["id"] for trip in result["data"]["trips"]] == [str(trips[0].id)]
    assert str(trips[1].id) not in str(result)


async def test_chat_offers_only_one_trip_deletion(db_session, session_maker, test_user):
    today = get_user_today(test_user)
    trips = [
        Trip(
            user_id=test_user.id,
            destination=destination,
            start_date=today,
            end_date=today,
            occasions=["casual"],
            days=[],
            packing=[],
        )
        for destination in ("Paris", "Rome")
    ]
    db_session.add_all(trips)
    await db_session.commit()
    cards = []

    async def emit(payload, state):
        cards.append(payload)

    tools = chat_tools.bind_tools(session_maker, test_user.id, emit)
    await tools["find_trips"].run({})
    first = await tools["offer_trip_delete"].run({"trip_id": str(trips[0].id)})
    second = await tools["offer_trip_delete"].run({"trip_id": str(trips[1].id)})
    assert first["data"]["shown"]
    assert second["reason"] == "delete_limit"
    assert len(cards) == 1


async def test_wishlist_lookup_keeps_private_fields_and_other_users_out(
    db_session, session_maker, test_user
):
    other = User(external_id=str(uuid4()), email=f"{uuid4()}@example.com", display_name="Other")
    db_session.add(other)
    await db_session.flush()
    pieces = [
        ClothingItem(
            user_id=test_user.id,
            name="Coat",
            brand="Maker",
            type="coat",
            notes="private note",
            image_path="test/coat.jpg",
            status=ItemStatus.ready,
        ),
        ClothingItem(
            user_id=other.id,
            name="Other coat",
            type="coat",
            image_path="test/other.jpg",
            status=ItemStatus.ready,
        ),
    ]
    db_session.add_all(pieces)
    await db_session.flush()
    db_session.add_all(
        [
            ItemPurchase(
                item_id=pieces[0].id,
                state="passed",
                price=Decimal("12.00"),
                currency="USD",
                planned_size="private size",
                passed_reason="private reason",
            ),
            ItemPurchase(item_id=pieces[1].id, state="considering"),
        ]
    )
    await db_session.commit()

    tools = chat_tools.bind_tools(session_maker, test_user.id)
    result = await tools["wishlist"].run({})

    assert result["data"]["total"] == 1
    assert result["data"]["pieces"][0]["id"] == str(pieces[0].id)
    assert result["data"]["pieces"][0]["state"] == "passed"
    assert "private" not in str(result)
    assert str(pieces[1].id) not in str(result)


@pytest.mark.parametrize(
    "action",
    [
        {"kind": "passed"},
        {"kind": "passed", "reason": None},
        {"kind": "passed", "reason": ""},
        {"kind": "passed", "reason": "   "},
        {"kind": "bought", "reason": "Not now"},
        {"kind": "bought", "reason": None},
        {"kind": "restore", "reason": "Not now"},
        {"kind": "restore", "reason": None},
    ],
)
async def test_wishlist_actions_require_a_reason_only_for_passing(session_maker, test_user, action):
    tools = chat_tools.bind_tools(session_maker, test_user.id)
    result = await tools["offer_wishlist_action"].run(
        {"action": {**action, "piece_id": str(uuid4())}}
    )
    assert result == {"error": "invalid_arguments"}


async def test_harborwall_can_offer_inspiration_deletion(db_session, session_maker, test_user):
    look = InspirationImport(user_id=test_user.id, payload={"items": [], "slots": []})
    db_session.add(look)
    await db_session.commit()
    offered = []

    async def emit(event, _):
        offered.append(event)

    tools = chat_tools.bind_tools(
        session_maker, test_user.id, emit, connection_kind=ConnectionKind.HARBORWALL
    )
    assert "offer_piece_from_photo" not in tools
    assert "offer_wishlist_from_photo" not in tools
    assert "offer_photo_for_piece" not in tools
    result = await tools["offer_inspiration_delete"].run({"import_id": str(look.id)})
    assert result["data"]["shown"] is True
    assert offered[0]["card"]["import_id"] == str(look.id)


@pytest.mark.parametrize("failure", ["unavailable", "timed_out"])
@pytest.mark.parametrize(
    "name",
    [
        "chat_photos",
        "inspiration_looks",
        "offer_inspiration_add",
        "offer_piece_from_photo",
        "offer_wishlist_from_photo",
        "offer_photo_for_piece",
        "offer_inspiration_delete",
        "offer_picture",
        "offer_day_suggestions",
        "offer_buy_check",
    ],
)
async def test_photo_tools_report_database_failure(
    session_maker, test_user, monkeypatch, name, failure
):
    @asynccontextmanager
    async def unavailable(_self):
        if failure == "timed_out":
            raise TimeoutError
        raise RuntimeError("database failed")
        yield

    async def emit(_event, _state):
        pass

    monkeypatch.setattr(chat_tools.Lookups, "read", unavailable)
    tools = chat_tools.bind_tools(
        session_maker, test_user.id, emit, chat_id=uuid4(), connection_kind=ConnectionKind.OWN_KEY
    )
    arguments = (
        {"photo_id": str(uuid4()), "item_id": str(uuid4()), "purpose": "extra"}
        if name == "offer_photo_for_piece"
        else {"photo_id": str(uuid4())}
        if name in ("offer_inspiration_add", "offer_piece_from_photo", "offer_wishlist_from_photo")
        else {"import_id": str(uuid4())}
        if name == "offer_inspiration_delete"
        else {"item_id": str(uuid4())}
        if name == "offer_buy_check"
        else {"piece_ids": [str(uuid4())]}
        if name == "offer_picture"
        else {"day": get_user_today(test_user).isoformat(), "mode": "new"}
        if name == "offer_day_suggestions"
        else {}
    )
    assert await tools[name].run(arguments) == {"error": failure}


async def test_inspiration_lookup_pages_large_looks(db_session, session_maker, test_user):
    slots = [
        {
            "type": "shirt",
            "color": "blue",
            "fit": "regular",
            "pattern": "solid",
            "item_id": None,
            "match_strength": 0,
            "no_match": True,
        }
        for _ in range(20)
    ]
    looks = [
        InspirationImport(user_id=test_user.id, payload={"items": [], "slots": slots})
        for _ in range(12)
    ]
    oversized = [
        {**slot, "color": "衣" * 50, "fit": "衣" * 50, "pattern": "衣" * 50} for slot in slots
    ]
    looks.append(InspirationImport(user_id=test_user.id, payload={"items": [], "slots": oversized}))
    db_session.add_all(looks)
    await db_session.commit()
    expected = {str(look.id) for look in looks}
    tools = chat_tools.bind_tools(session_maker, test_user.id)
    seen = []
    offset = 0
    while True:
        result = await tools["inspiration_looks"].run({"offset": offset})
        assert chat_tools.encoded_size(result) <= chat_tools.MAX_RESULT_BYTES
        data = result["data"]
        seen.extend(data["looks"])
        if "next_offset" not in data:
            break
        assert data["next_offset"] > offset
        offset = data["next_offset"]
    assert {look["id"] for look in seen} == expected
    assert len(seen) == len(expected)
    assert any(look.get("left_out", 0) > 0 for look in seen)


def test_inspiration_running_uses_the_claim_deadline(monkeypatch):
    from app.services import chat_inspiration

    started = datetime(2027, 1, 1, tzinfo=UTC)
    deadline = started + timedelta(hours=2)
    claim = {
        "status": "running",
        "started_at": started.isoformat(),
        "deadline_at": deadline.isoformat(),
    }

    class Clock(datetime):
        now_value = started + timedelta(minutes=16)

        @classmethod
        def now(cls, tz=None):
            return cls.now_value

    monkeypatch.setattr(chat_inspiration, "datetime", Clock)
    assert chat_inspiration.inspiration_result(claim)["status"] == "running"
    Clock.now_value = deadline + timedelta(seconds=1)
    assert chat_inspiration.inspiration_result(claim)["status"] == "failed"


@pytest.mark.parametrize("other_owner", [False, True])
@pytest.mark.parametrize(
    "tool_name",
    [
        "offer_inspiration_add",
        "offer_piece_from_photo",
        "offer_photo_for_piece",
        "offer_wishlist_from_photo",
    ],
)
async def test_inspiration_card_refuses_photo_from_another_chat(
    db_session, session_maker, test_user, other_owner, tool_name
):
    store = ChatStore(session_maker)
    other = await another_user(db_session) if other_owner else test_user
    source = await store.create(other.id, ConnectionKind.OWN_KEY, "https://example.com")
    await store.accept(other.id, source, uuid4(), "Photo", (b"photo",))
    _latest, events = await store.poll(other.id, source)
    photo_id = events[0].payload["photo_ids"][0]
    chat = await store.create(test_user.id, ConnectionKind.OWN_KEY, "https://example.com")
    offered = []

    async def emit(event, _):
        offered.append(event)

    tools = chat_tools.bind_tools(
        session_maker, test_user.id, emit, chat_id=chat, connection_kind=ConnectionKind.OWN_KEY
    )
    arguments = {"photo_id": photo_id}
    if tool_name == "offer_photo_for_piece":
        arguments.update(item_id=str(uuid4()), purpose="extra")
    result = await tools[tool_name].run(arguments)
    assert result["reason"] == "photo_unavailable"
    assert offered == []


async def test_piece_photo_offers_share_the_card_limit(session_maker, test_user):
    store = ChatStore(session_maker)
    chat_id = await store.create(test_user.id, ConnectionKind.OWN_KEY, "https://example.com")
    turn, _ = await store.accept(test_user.id, chat_id, uuid4(), "Photos", (b"photo",) * 4)
    async with session_maker() as db:
        row = await db.get(ChatTurn, turn.turn_id)
        row.status = TurnStatus.FINISHED
        row.finished_at = datetime.now(UTC)
        await db.commit()
    await store.accept(test_user.id, chat_id, uuid4(), "Another photo", (b"photo",))
    _, events = await store.poll(test_user.id, chat_id)
    photo_ids = [
        photo_id
        for event in events
        if event.kind == EventKind.USER_MESSAGE
        for photo_id in event.payload["photo_ids"]
    ]
    cards = []

    async def emit(payload, state):
        cards.append(payload)

    tools = chat_tools.bind_tools(
        session_maker, test_user.id, emit, chat_id=chat_id, connection_kind=ConnectionKind.OWN_KEY
    )
    offer = tools["offer_piece_from_photo"]
    assert (await offer.run({"photo_id": photo_ids[0]}))["data"]["shown"]
    assert (await offer.run({"photo_id": photo_ids[0]}))["reason"] == "already_answered"
    assert (await tools["offer_inspiration_add"].run({"photo_id": photo_ids[1]}))["data"]["shown"]
    wishlist = tools["offer_wishlist_from_photo"]
    assert (await wishlist.run({"photo_id": photo_ids[0]}))["reason"] == "already_answered"
    assert (await wishlist.run({"photo_id": photo_ids[2]}))["data"]["shown"]
    assert (await offer.run({"photo_id": photo_ids[3]}))["data"]["shown"]
    assert (await offer.run({"photo_id": photo_ids[4]}))["reason"] == "card_limit"
    assert (
        await tools["offer_photo_for_piece"].run(
            {"photo_id": photo_ids[4], "item_id": str(uuid4()), "purpose": "extra"}
        )
    )["reason"] == "card_limit"
    assert len(cards) == 4


@pytest.mark.parametrize("offer", ["offer_photo_for_piece", "offer_photo_edit"])
async def test_piece_photo_cannot_be_changed_on_another_persons_piece(
    db_session, session_maker, test_user, offer
):
    other = await another_user(db_session)
    piece = (await wardrobe(db_session, other.id, "t-shirt"))["t-shirt"]
    image = BytesIO()
    Image.new("RGB", (30, 40), "blue").save(image, format="JPEG")
    paths = await ImageService().process_and_store(other.id, image.getvalue(), "shirt.jpg")
    piece.image_path = paths["image_path"]
    await db_session.commit()
    store = ChatStore(session_maker)
    chat_id = await store.create(test_user.id, ConnectionKind.OWN_KEY, "https://example.com")
    await store.accept(test_user.id, chat_id, uuid4(), "Photo", (b"photo",))
    _, events = await store.poll(test_user.id, chat_id)
    cards = []

    async def emit(payload, state):
        cards.append(payload)

    tools = chat_tools.bind_tools(
        session_maker, test_user.id, emit, chat_id=chat_id, connection_kind=ConnectionKind.OWN_KEY
    )
    if offer == "offer_photo_edit":
        await tools["search_closet"].run({})
        arguments = {"item_id": str(piece.id), "action": "rotate_left"}
    else:
        arguments = {
            "photo_id": events[0].payload["photo_ids"][0],
            "item_id": str(piece.id),
            "purpose": "extra",
        }
    result = await tools[offer].run(arguments)
    assert result["reason"] == "piece_unavailable"
    assert not cards


@pytest.mark.parametrize(
    ("field", "value", "reason", "list_key"),
    [
        ("type", "trainers", "invalid_piece_type", "valid_types"),
        ("color", "ultraviolet", "invalid_color", "valid_colors"),
    ],
)
async def test_piece_photo_refuses_unknown_details(
    session_maker, test_user, field, value, reason, list_key
):
    store = ChatStore(session_maker)
    chat_id = await store.create(test_user.id, ConnectionKind.OWN_KEY, "https://example.com")
    await store.accept(test_user.id, chat_id, uuid4(), "Photo", (b"photo",))
    _, events = await store.poll(test_user.id, chat_id)
    tools = chat_tools.bind_tools(
        session_maker,
        test_user.id,
        AsyncMock(),
        chat_id=chat_id,
        connection_kind=ConnectionKind.OWN_KEY,
    )
    result = await tools["offer_piece_from_photo"].run(
        {"photo_id": events[0].payload["photo_ids"][0], field: value}
    )
    assert result["reason"] == reason
    assert result[list_key]


@pytest.mark.parametrize(
    "details",
    [
        {"source_url": "ftp://shop.example/jacket"},
        {"price": "-1"},
        {"currency": "usd"},
        {"planned_size": "M" * 101},
        {"photo_id": None, "source_url": "https://shop.example/jacket"},
    ],
)
async def test_wishlist_photo_refuses_invalid_purchase_fields(session_maker, test_user, details):
    emit = AsyncMock()
    tools = chat_tools.bind_tools(
        session_maker, test_user.id, emit, chat_id=uuid4(), connection_kind=ConnectionKind.OWN_KEY
    )
    result = await tools["offer_wishlist_from_photo"].run({"photo_id": str(uuid4()), **details})
    assert result == {"error": "invalid_arguments"}
    emit.assert_not_awaited()


async def test_piece_photo_refuses_an_oversized_card(session_maker, test_user):
    store = ChatStore(session_maker)
    chat_id = await store.create(test_user.id, ConnectionKind.OWN_KEY, "https://example.com")
    await store.accept(test_user.id, chat_id, uuid4(), "Photo", (b"photo",))
    _, events = await store.poll(test_user.id, chat_id)
    emit = AsyncMock()
    tools = chat_tools.bind_tools(
        session_maker, test_user.id, emit, chat_id=chat_id, connection_kind=ConnectionKind.OWN_KEY
    )
    result = await tools["offer_piece_from_photo"].run(
        {"photo_id": events[0].payload["photo_ids"][0], "notes": "é" * 9000}
    )
    assert result["reason"] == "bad_text"
    emit.assert_not_awaited()


@pytest.mark.parametrize("kind", [ConnectionKind.OWN_KEY, ConnectionKind.HARBORWALL])
async def test_chat_photos_are_private_deleted_and_not_duplicated(
    session_maker, db_session, test_user, kind
):
    store = ChatStore(session_maker)
    client_id = uuid4()
    chat_id = await store.create(test_user.id, kind, "https://example.com", client_id=client_id)
    message_id = uuid4()
    first, created = await store.accept(
        test_user.id, chat_id, message_id, "Hello", (b"made-up jpeg",)
    )
    again, repeated = await store.accept(
        test_user.id, chat_id, message_id, "Hello", (b"made-up jpeg",)
    )
    assert first == again and created and not repeated
    _latest, events = await store.poll(test_user.id, chat_id)
    photo_ids = events[0].payload["photo_ids"]
    assert len(photo_ids) == 1
    photo_id = UUID(photo_ids[0])
    async with session_maker() as db:
        assert (
            await db.scalar(
                select(func.count())
                .select_from(ChatPhoto)
                .where(ChatPhoto.turn_id == first.turn_id)
            )
            == 1
        )
    assert await store.photo(test_user.id, client_id, photo_id) == b"made-up jpeg"
    other = await another_user(db_session)
    with pytest.raises(HTTPException) as denied:
        await store.photo(other.id, client_id, photo_id)
    assert denied.value.status_code == 404
    if kind == ConnectionKind.HARBORWALL:
        with pytest.raises(HTTPException) as refused:
            await store.accept(test_user.id, chat_id, message_id, "Hello", (b"different photo",))
        assert refused.value.status_code == 409
    await store.delete(test_user.id, chat_id)
    async with session_maker() as db:
        assert (
            await db.scalar(
                select(func.count()).select_from(ChatPhoto).where(ChatPhoto.id == photo_id)
            )
            == 0
        )


def lookup(call_id, tool_name, **arguments):
    return {
        "kind": EventKind.TOOL_CALL,
        "call_id": call_id,
        "name": tool_name,
        "arguments": arguments,
    }


async def run_script(
    session_maker, user, events, *, message="Look it up", connection_type=ScriptedConnection
):
    store = ChatStore(session_maker)
    connection = connection_type(enabled=True, events=events)
    runner = ChatRunner(store, {ConnectionKind.SCRIPTED: connection})
    await runner.start()
    try:
        chat = await store.create(user.id, ConnectionKind.SCRIPTED)
        turn = await runner.send(user.id, chat, uuid4(), message)
        async with asyncio.timeout(HANG_TIMEOUT):
            await runner.wait_idle()
        latest, events = await store.poll(user.id, chat)
        assert latest is not None
        assert (latest.id, latest.status) == (turn.turn_id, TurnStatus.FINISHED)
        results = {
            event.payload["call_id"]: event.payload["result"]
            for event in events
            if event.kind == EventKind.TOOL_RESULT
        }
        return results, [event.payload["text"] for event in events if event.kind == EventKind.TEXT]
    finally:
        await runner.close()


async def another_user(db):
    user = User(email=f"{uuid4()}@example.com", display_name="Other")
    db.add(user)
    await db.commit()
    return user


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("foreign", "piece_unavailable"),
        ("missing", "piece_unavailable"),
        ("dirty", "piece_unavailable"),
        ("never", "never_outfit"),
        ("two_tops", None),
        ("two_tees", "incomplete_outfit"),
        ("sweater_over_shirt", None),
        ("overshirt_over_tee", None),
        ("shirt_with_suit", None),
        ("suit_and_jeans", "incomplete_outfit"),
        ("dress_and_jeans", "incomplete_outfit"),
        ("jeans_and_shorts", "incomplete_outfit"),
        ("sneakers_and_boots", "incomplete_outfit"),
        ("underwear", "incomplete_outfit"),
        ("glasses", "incomplete_outfit"),
        ("robe", "incomplete_outfit"),
        ("dress_and_tights", None),
        ("top_only", "incomplete_outfit"),
        ("avoid", "avoided_color"),
        ("indoor", "indoor_only"),
        ("excluded", "excluded_piece"),
        ("clash", "pieces_clash"),
        ("past", "day_out_of_range"),
        ("duplicate", "repeated_piece"),
        ("bad_text", "bad_text"),
        ("empty_text", "bad_text"),
        ("long_text", "bad_text"),
        ("answered", "already_answered"),
        ("limit", "card_limit"),
        ("full_body_limit", "card_limit"),
    ],
)
async def test_chat_refuses_ineligible_outfit_offers(
    db_session, session_maker, test_user, case, expected_reason
):
    pieces = await wardrobe(db_session, test_user.id, "t-shirt", "jeans", "shirt")
    shirt, jeans, extra = pieces["t-shirt"], pieces["jeans"], pieces["shirt"]
    offered = [shirt, jeans]
    missing_id = None
    day = get_user_today(test_user)
    name = "A look"
    if case == "foreign":
        other = await another_user(db_session)
        offered[1] = (await wardrobe(db_session, other.id, "jeans"))["jeans"]
    elif case == "missing":
        offered.pop()
        missing_id = uuid4()
    elif case == "dirty":
        shirt.needs_wash = True
    elif case == "never":
        suggestion = await suggest(db_session, test_user, offered, get_user_today(test_user))
        outfit = await db_session.get(Outfit, suggestion.outfit_id)
        outfit.never_at = datetime.now(UTC)
    elif case == "two_tops":
        offered.append(extra)
    elif case == "two_tees":
        second_tee = ClothingItem(
            id=uuid4(),
            user_id=test_user.id,
            type="t-shirt",
            name="Second tee",
            image_path="test/second-tee.jpg",
            status=ItemStatus.ready,
        )
        db_session.add(second_tee)
        offered.append(second_tee)
    elif case == "sweater_over_shirt":
        sweater = (await wardrobe(db_session, test_user.id, "sweater"))["sweater"]
        offered = [extra, jeans, sweater]
    elif case == "overshirt_over_tee":
        extra.subtype = "overshirt"
        offered.append(extra)
    elif case == "shirt_with_suit":
        suit = (await wardrobe(db_session, test_user.id, "suit"))["suit"]
        offered = [extra, suit]
    elif case in {
        "suit_and_jeans",
        "dress_and_jeans",
        "jeans_and_shorts",
        "sneakers_and_boots",
        "underwear",
        "glasses",
        "robe",
        "dress_and_tights",
    }:
        kinds = {
            "suit_and_jeans": ("shirt", "suit", "jeans"),
            "dress_and_jeans": ("dress", "jeans"),
            "jeans_and_shorts": ("t-shirt", "jeans", "shorts"),
            "sneakers_and_boots": ("t-shirt", "jeans", "sneakers", "boots"),
            "underwear": ("t-shirt", "jeans", "underwear"),
            "glasses": ("t-shirt", "jeans", "glasses"),
            "robe": ("t-shirt", "jeans", "robe"),
            "dress_and_tights": ("dress", "tights"),
        }[case]
        existing = {piece.type: piece for piece in (shirt, jeans, extra)}
        missing = [kind for kind in kinds if kind not in existing]
        existing.update(await wardrobe(db_session, test_user.id, *missing))
        offered = [existing[kind] for kind in kinds]
    elif case == "top_only":
        offered.pop()
    elif case == "avoid":
        jeans.primary_color = "black"
        db_session.add(UserPreference(user_id=test_user.id, color_avoid=["blue"], style_profile={}))
    elif case == "indoor":
        shirt.indoor_only = True
    elif case == "excluded":
        db_session.add(UserPreference(user_id=test_user.id, excluded_item_ids=[shirt.id]))
    elif case == "clash":
        offered.append((await wardrobe(db_session, test_user.id, "boots"))["boots"])
        db_session.add(ItemRule(item_id=shirt.id, kind="never", target_item_id=jeans.id))
    elif case == "past":
        day -= timedelta(days=1)
    elif case == "duplicate":
        offered.append(shirt)
    elif case == "bad_text":
        name = "Bad\ntext"
    elif case == "empty_text":
        name = " "
    elif case == "long_text":
        name = "a" * 101
    elif case == "answered":
        suggestion = await suggest(db_session, test_user, offered, day)
        suggestion.status = "not_today"
    elif case == "full_body_limit":
        offered = [(await wardrobe(db_session, test_user.id, "dress"))["dress"]]
    await db_session.commit()
    piece_ids = [str(piece.id) for piece in offered]
    if missing_id is not None:
        piece_ids.append(str(missing_id))
    fault_ids = piece_ids
    if case in ("foreign", "missing"):
        fault_ids = [piece_ids[-1]]
    elif case in ("dirty", "avoid", "indoor", "excluded"):
        fault_ids = [str(shirt.id)]
    elif case == "clash":
        fault_ids = [str(shirt.id), str(jeans.id)]
    calls = [
        lookup(
            f"offer-{index}",
            "offer_outfit",
            day=day.isoformat(),
            piece_ids=piece_ids,
            name="" if case == "limit" and index == 4 else name,
            reason="For today",
        )
        for index in range(5 if case in ("limit", "full_body_limit") else 1)
    ]
    results, _ = await run_script(
        session_maker,
        test_user,
        tuple(calls),
    )
    result = results["offer-4" if case in ("limit", "full_body_limit") else "offer-0"]
    if expected_reason is None:
        assert result["data"]["shown"]
        return
    assert result["error"] == "outfit_refused"
    assert result["reason"] == expected_reason
    assert set(result["piece_ids"]) == set(fault_ids)
    if case in ("limit", "full_body_limit"):
        assert all(results[f"offer-{index}"]["data"]["shown"] for index in range(4))


@pytest.mark.parametrize(
    ("tool", "case", "reason"),
    [
        ("offer_wear", "foreign", "piece_unavailable"),
        ("offer_wear", "duplicate", "repeated_piece"),
        ("offer_wear", "future", "day_out_of_range"),
        ("offer_wear", "archived", None),
        ("offer_wash", "foreign", "piece_unavailable"),
        ("offer_wash", "duplicate", "repeated_piece"),
        ("offer_wash", "clean", "nothing_to_wash"),
        ("offer_wash", "dirty", None),
        ("offer_wash", "limit", "card_limit"),
        ("offer_outfit_action", "missing_outfit", "outfit_unavailable"),
        ("offer_outfit_action", "missing_suggestion", "suggestion_unavailable"),
        ("offer_outfit_action", "limit", "card_limit"),
        ("offer_preference_change", "limit", "card_limit"),
        ("offer_piece_action", "limit", "card_limit"),
        ("offer_piece_action", "mixed_limit", "card_limit"),
        ("offer_piece_action", "quantity_before_in_the_wash", "combine_actions"),
        ("offer_piece_action", "in_the_wash_before_quantity", "combine_actions"),
        ("offer_piece_action", "quantity_before_still_clean", "combine_actions"),
        ("offer_piece_action", "still_clean_before_quantity", "combine_actions"),
        ("offer_piece_action", "name_before_in_the_wash", None),
        ("offer_piece_action", "still_clean_before_name", None),
        ("offer_piece_action", "delete_before_delete", "delete_limit"),
        ("offer_piece_action", "name_before_delete", "combine_actions"),
        ("offer_piece_action", "archive_archived", "already_archived"),
        ("offer_piece_action", "restore_active", "not_archived"),
        ("offer_piece_action", "invalid_piece_type", "invalid_piece_type"),
        ("offer_piece_action", "invalid_rule_type", "invalid_piece_type"),
        ("offer_clear_out", "limit", "card_limit"),
        ("offer_inspiration_add", "limit", "card_limit"),
        ("offer_inspiration_delete", "limit", "card_limit"),
        ("offer_picture", "limit", "card_limit"),
        ("offer_picture", "no_picture_photo", "no_photo"),
        ("offer_picture", "unseen_outfit", "outfit_unavailable"),
        ("offer_day_suggestions", "limit", "card_limit"),
        ("offer_day_suggestions", "no_location", "no_location"),
        ("offer_day_suggestions", "ai_off", "ai_off"),
        ("offer_trip_delete", "limit", "card_limit"),
        ("offer_trip_plan", "limit", "card_limit"),
        ("offer_trip_plan", "ai_off", "ai_off"),
        ("offer_trip_plan", "past", "day_out_of_range"),
        ("offer_trip_plan", "too_long", "invalid_trip"),
        ("offer_trip_plan", "unknown_occasion", "invalid_trip"),
        ("offer_trip_plan", "overlap", "trip_overlap"),
        ("offer_clear_out", "mixed_limit", "card_limit"),
        ("offer_clear_out", "manual_archived", "piece_unavailable"),
        ("offer_clear_out", "manual_archived_answered", "piece_unavailable"),
        ("offer_clear_out", "answer_archived", None),
    ],
)
async def test_chat_refuses_ineligible_log_offers(
    db_session, session_maker, test_user, tool, case, reason, monkeypatch
):
    shirt = (await wardrobe(db_session, test_user.id, "t-shirt"))["t-shirt"]
    if case == "mixed_limit":
        jeans = (await wardrobe(db_session, test_user.id, "jeans"))["jeans"]
    if case == "foreign":
        other = await another_user(db_session)
        shirt = (await wardrobe(db_session, other.id, "t-shirt"))["t-shirt"]
    if case in ("archived", "archive_archived"):
        shirt.is_archived = True
    if case in ("manual_archived_answered", "answer_archived"):
        outcome = ReviewOutcome.keep if case == "manual_archived_answered" else ReviewOutcome.sell
        await ClearOutService(db_session).answer(test_user, shirt.id, outcome, None)
    if case in ("manual_archived", "manual_archived_answered"):
        await ItemService(db_session).archive(shirt, "sell")
    if case in ("dirty", "limit"):
        shirt.needs_wash = True
    await db_session.commit()
    piece_ids = [str(shirt.id)]
    if case == "duplicate":
        piece_ids.append(piece_ids[0])
    arguments = {"piece_ids": piece_ids}
    if tool == "offer_outfit_action":
        arguments = (
            {"action": {"kind": "never", "suggestion_id": str(uuid4())}}
            if case == "missing_suggestion"
            else {"action": {"kind": "rate", "outfit_id": str(uuid4()), "rating": 4}}
        )
    if tool == "offer_preference_change":
        arguments = {"change": {"kind": "temperature_sensitivity", "value": "high"}}
    if tool == "offer_piece_action":
        arguments = {"action": {"kind": "archive", "piece_id": piece_ids[0]}}
        if case == "restore_active":
            arguments["action"]["kind"] = "restore"
        elif case == "invalid_piece_type":
            arguments = {
                "action": {"kind": "edit", "piece_id": piece_ids[0], "changes": {"type": "jumper"}}
            }
        elif case == "invalid_rule_type":
            arguments = {
                "action": {
                    "kind": "add_rule",
                    "piece_id": piece_ids[0],
                    "rule_kind": "never",
                    "target_type": "jumper",
                }
            }
    if tool == "offer_clear_out":
        arguments = {"item_id": str(shirt.id), "outcome": "keep"}
    if tool == "offer_inspiration_add":
        arguments = {"photo_id": str(uuid4())}
    if tool == "offer_inspiration_delete":
        arguments = {"import_id": str(uuid4())}
    if tool == "offer_picture":
        monkeypatch.setattr(get_settings(), "ai_image_model", "test-image-model")
        monkeypatch.setattr(get_settings(), "ai_api_key", "fake")
        if case == "unseen_outfit":
            arguments = {"outfit_id": str(uuid4())}
    if tool == "offer_trip_delete":
        arguments = {"trip_id": str(uuid4())}
    if tool == "offer_trip_plan":
        day = get_user_today(test_user)
        start = day - timedelta(days=1) if case == "past" else day
        end = start + timedelta(days=14) if case == "too_long" else start
        arguments = {
            "destination": "Lisbon",
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "occasions": ["volcano" if case == "unknown_occasion" else "dinner"],
        }
        if case == "ai_off":
            monkeypatch.setattr(get_settings(), "ai_text_enabled", False)
        if case == "overlap":
            db_session.add(
                Trip(
                    user_id=test_user.id,
                    destination="Porto",
                    start_date=day,
                    end_date=day,
                    occasions=["casual"],
                    days=[],
                    packing=[],
                )
            )
            await db_session.commit()
    if tool == "offer_day_suggestions":
        arguments = {"day": get_user_today(test_user).isoformat(), "mode": "new"}
        if case == "ai_off":
            test_user.location_lat = 40
            test_user.location_lon = -74
            await db_session.commit()
            monkeypatch.setattr(get_settings(), "ai_text_enabled", False)
    if tool == "offer_wear":
        day = get_user_today(test_user) + timedelta(days=1 if case == "future" else -1)
        arguments["day"] = day.isoformat()
    earlier = tuple(
        lookup(
            f"earlier-{index}",
            "offer_wear",
            piece_ids=piece_ids,
            day=get_user_today(test_user).isoformat(),
        )
        for index in range(4 if case == "limit" else 0)
    )
    if "_before_" in case:
        first, second = case.split("_before_")

        def piece_action(kind):
            action = {"kind": kind, "piece_id": piece_ids[0]}
            if kind in ("quantity", "name"):
                action = {
                    "kind": "edit",
                    "piece_id": piece_ids[0],
                    "changes": {kind: 2 if kind == "quantity" else "Renamed"},
                }
            return {"action": action}

        earlier = (
            lookup("find", "search_closet", type="t-shirt"),
            lookup("earlier", "offer_piece_action", **piece_action(first)),
        )
        arguments = piece_action(second)
    elif case == "mixed_limit":
        earlier = (
            lookup("find", "search_closet"),
            lookup("mixed-0", "offer_clear_out", item_id=str(jeans.id), outcome="keep"),
            lookup(
                "mixed-1",
                "offer_piece_action",
                action={"kind": "favorite", "piece_id": piece_ids[0], "value": True},
            ),
            lookup(
                "mixed-2",
                "offer_preference_change",
                change={"kind": "temperature_sensitivity", "value": "high"},
            ),
            lookup(
                "mixed-3",
                "offer_wear",
                piece_ids=piece_ids,
                day=get_user_today(test_user).isoformat(),
            ),
        )
    elif case in ("archive_archived", "restore_active", "invalid_piece_type", "invalid_rule_type"):
        earlier = (lookup("find", "search_closet", archived=case == "archive_archived"),)
    results, _ = await run_script(
        session_maker, test_user, (*earlier, lookup("offer", tool, **arguments))
    )
    if "_before_" in case:
        assert results["earlier"]["data"]["shown"]
    if case == "mixed_limit":
        assert all(results[f"mixed-{index}"]["data"]["shown"] for index in range(4))
    result = results["offer"]
    if reason is None:
        assert result["data"]["shown"]
    else:
        assert result["error"] == "outfit_refused"
        assert result["reason"] == reason
        assert set(result["piece_ids"]) == (
            set()
            if tool in ("offer_inspiration_add", "offer_inspiration_delete", "offer_trip_delete")
            or tool in ("offer_outfit_action", "offer_preference_change", "offer_piece_action")
            and "_before_" not in case
            and case
            not in ("archive_archived", "restore_active", "invalid_piece_type", "invalid_rule_type")
            or (tool == "offer_clear_out" and case in ("limit", "mixed_limit"))
            or (tool == "offer_picture" and case in ("limit", "unseen_outfit"))
            or tool in ("offer_day_suggestions", "offer_trip_plan")
            else set(piece_ids)
        )


async def test_clear_out_lookup_pages_through_screen_pieces(
    db_session, session_maker, test_user, monkeypatch
):
    now = datetime(2026, 7, 15, 12, tzinfo=UTC)
    monkeypatch.setattr("app.services.clear_out_service.get_user_now", lambda user: now)
    added = now - timedelta(days=60)
    db_session.add_all(
        [
            ClothingItem(
                id=uuid4(),
                user_id=test_user.id,
                type="shirt",
                image_path="test/shirt.jpg",
                status=ItemStatus.ready,
                created_at=added,
                colors=["blue"],
            )
            for index in range(31)
        ]
    )
    await db_session.commit()
    tools = chat_tools.bind_tools(session_maker, test_user.id)
    first = (await tools["clear_out"].run({}))["data"]
    second = (await tools["clear_out"].run({"offset": first["next_offset"]}))["data"]
    pieces = first["pieces"] + second["pieces"]
    assert len(pieces) == 31
    assert len({piece["piece"]["id"] for piece in pieces}) == 31
    assert {piece["no_wear_since"] for piece in pieces} == {added.date().isoformat()}
    assert {piece["piece"]["color"] for piece in pieces} == {"blue"}


def trip_for(user, outfit, day, **extra_day_data):
    return Trip(
        user_id=user.id,
        destination="Paris",
        start_date=day,
        end_date=day,
        occasions=["casual"],
        days=[{"date": day.isoformat(), "outfit_id": str(outfit.id), **extra_day_data}],
        packing=[],
    )


async def test_chat_searches_own_clean_blue_closet(db_session, session_maker, test_user):
    class ClosetAnswer(ScriptedConnection):
        async def run(self, context, tools):
            async def answer(event, state=None):
                await context.emit(event, state)
                if event["kind"] == EventKind.TOOL_RESULT and event["call_id"] == "clean":
                    pieces = event["result"].get("data", {}).get("pieces", [])
                    names = [item["untrusted_text"]["name"] for item in pieces]
                    await context.emit({"kind": EventKind.TEXT, "text": ", ".join(names)}, None)

            await super().run(replace(context, emit=answer), tools)

    person = await another_user(db_session)
    await wardrobe(db_session, person.id, "t-shirt")
    items = await wardrobe(db_session, test_user.id, "jeans", "t-shirt", "jacket", "socks")
    jeans, shirt, jacket, socks = items.values()
    jeans.primary_color = "navy"
    jeans.quantity = 3
    jeans.clean_count = 1
    shirt.needs_wash = True
    jacket.primary_color = "red"
    jacket.notes = "blue hiddenword"
    db_session.add(ItemPurchase(item_id=socks.id, state="considering"))
    await db_session.commit()

    results, answer = await run_script(
        session_maker,
        test_user,
        (
            lookup("clean", "search_closet", words="blue", wash="clean"),
            lookup("wash", "search_closet", words="blue", wash="in_wash"),
            lookup("notes", "search_closet", words="hiddenword"),
            lookup("end", "search_closet", words="blue", wash="clean", offset=1),
        ),
        message="What is clean and blue?",
        connection_type=ClosetAnswer,
    )
    assert answer == ["jeans"]
    clean = results["clean"]["data"]
    assert clean["total"] == 1
    assert [(item["id"], item["color"]) for item in clean["pieces"]] == [(str(jeans.id), "navy")]
    assert {item["id"] for item in results["wash"]["data"]["pieces"]} == {
        str(jeans.id),
        str(shirt.id),
    }
    assert results["notes"] == {"data": {"pieces": [], "total": 0}}
    assert results["end"] == {"data": {"pieces": [], "total": 1}}


async def test_chat_finds_archived_pieces_and_their_rules(db_session, session_maker, test_user):
    items = await wardrobe(db_session, test_user.id, "jeans", "t-shirt")
    jeans, shirt = items.values()
    jeans.is_archived = True
    jeans.status = ItemStatus.archived
    rule = ItemRule(item_id=shirt.id, kind="never", target_item_id=jeans.id)
    db_session.add(rule)
    await db_session.commit()

    results, _ = await run_script(
        session_maker,
        test_user,
        (
            lookup("archived", "search_closet", archived=True),
            lookup("rules", "piece_rules", piece_id=str(jeans.id)),
        ),
    )

    assert [piece["id"] for piece in results["archived"]["data"]["pieces"]] == [str(jeans.id)]
    assert results["rules"]["data"]["rules"][0]["id"] == str(rule.id)


@pytest.mark.parametrize("kind", ["in_the_wash", "still_clean"])
async def test_chat_does_not_offer_washing_for_glasses(db_session, session_maker, test_user, kind):
    glasses = (await wardrobe(db_session, test_user.id, "glasses"))["glasses"]
    results, _ = await run_script(
        session_maker,
        test_user,
        (
            lookup("find", "search_closet", type="glasses"),
            lookup(
                "offer", "offer_piece_action", action={"kind": kind, "piece_id": str(glasses.id)}
            ),
        ),
    )
    assert results["offer"]["reason"] == "never_washed"


@pytest.mark.parametrize(
    ("piece_type", "changes", "allowed"),
    [
        ("glasses", {"quantity": 2}, False),
        ("glasses", {"wash_interval": 3}, False),
        ("t-shirt", {"always_in_preview": False}, False),
        ("t-shirt", {"tags": {"leg_length": "short"}}, False),
        ("t-shirt", {"tags": {"sock_height": "crew"}}, False),
        ("jeans", {"tags": {"leg_length": "short"}}, True),
    ],
)
async def test_chat_offers_only_fields_the_piece_page_can_edit(
    db_session, session_maker, test_user, piece_type, changes, allowed
):
    piece = (await wardrobe(db_session, test_user.id, piece_type))[piece_type]
    results, _ = await run_script(
        session_maker,
        test_user,
        (
            lookup("find", "search_closet", type=piece_type),
            lookup(
                "offer",
                "offer_piece_action",
                action={"kind": "edit", "piece_id": str(piece.id), "changes": changes},
            ),
        ),
    )
    if allowed:
        assert results["offer"]["data"]["shown"]
    else:
        assert results["offer"]["reason"] == "field_unavailable"


async def test_chat_cannot_resolve_another_users_ids(db_session, session_maker, test_user):
    person = await another_user(db_session)
    pieces = list((await wardrobe(db_session, person.id, "jeans")).values())
    day = get_user_today(person)
    suggestion = await suggest(db_session, person, pieces, day)
    outfit = await db_session.get(Outfit, suggestion.outfit_id)
    wear = await worn(db_session, outfit, day, pieces)
    trip = trip_for(person, outfit, day)
    db_session.add(trip)
    await db_session.commit()

    foreign_ids = (
        ("recent_wears", "wear_id", wear.id),
        ("suggestions_for_day", "suggestion_id", suggestion.id),
        ("trips", "trip_id", trip.id),
    )
    calls = [
        lookup(f"{name}-{suffix}", name, **{field: str(value)})
        for name, field, foreign_id in foreign_ids
        for suffix, value in (("foreign", foreign_id), ("missing", uuid4()))
    ]
    calls.append(lookup("user", "search_closet", user_id=str(person.id)))
    results, _answer = await run_script(session_maker, test_user, tuple(calls))
    for name, _, _ in foreign_ids:
        assert results[f"{name}-foreign"] == results[f"{name}-missing"] == {"error": "not_found"}
    assert results["user"] == {"error": "invalid_arguments"}
    own, _answer = await run_script(
        session_maker,
        person,
        (
            *(lookup(name, name, **{field: str(value)}) for name, field, value in foreign_ids),
            lookup("defaults", "my_rules"),
        ),
    )
    assert all("data" in result for result in own.values())
    assert await db_session.get(UserPreference, person.id) is None


async def test_chat_lookup_results_omit_private_data(
    db_session, session_maker, test_user, monkeypatch
):
    marker = "private-field-marker"
    day = get_user_today(test_user)
    test_user.body_measurements = {"inseam": 109.876, "note": marker}
    test_user.location_lat, test_user.location_lon = Decimal("45.67891234"), Decimal("12.34567891")
    jeans, shirt, boots = (
        await wardrobe(db_session, test_user.id, "jeans", "shirt", "boots")
    ).values()
    jeans.tags = {"size": f"W32 L30 {marker}"}
    jeans.notes = marker
    jeans.purchase_price = Decimal("54321.89")
    jeans.image_path = f"images/{marker}.jpg"
    jeans.ai_description = marker
    jeans.brand = "Test brand"
    jeans.colors = ["blue", "white"]
    jeans.pattern = "striped"
    jeans.material = "cotton"
    jeans.formality = "casual"
    jeans.season = ["spring"]
    jeans.indoor_only = True
    jeans.ai_raw_response = {"reasoning": marker}
    db_session.add(
        ItemPurchase(item_id=jeans.id, state="bought", source_url=f"https://{marker}.invalid")
    )
    suggestion = await suggest(db_session, test_user, [jeans], day, origin="manual")
    suggestion.reasoning = suggestion.dismiss_comment = marker
    suggestion.ai_raw_response = {"reasoning": marker}
    outfit = await record(db_session, test_user, [jeans])
    outfit.notes = outfit.reasoning = outfit.style_notes = marker
    outfit.selfie_paths = {"medium": f"photos/{marker}.jpg"}
    outfit.never_at = datetime.now(UTC)
    wear = await worn(db_session, outfit, day, [jeans])
    wear.note = wear.modification_notes = marker
    await worn(db_session, outfit, day - timedelta(days=1), [boots])
    boots.is_archived = True
    trip = trip_for(test_user, outfit, day, notes=marker, latitude=45.67891234)
    trip.packing = [{"name": marker, "size": marker}]
    db_session.add_all(
        [
            trip,
            UserPreference(
                user_id=test_user.id,
                active_start_hour=10,
                active_end_hour=18,
                standing_rules=["Wear warm layers"],
                color_favorites=["navy"],
                color_avoid=["green"],
                style_profile={"color_avoid_near_face": ["green"], "private_notes": marker},
                excluded_item_ids=[jeans.id],
                ai_endpoints=[{"url": f"https://{marker}.invalid"}],
            ),
            ItemRule(item_id=jeans.id, kind="with", target_item_id=shirt.id),
            SavedConnection(
                user_id=test_user.id,
                kind="own_key",
                address=f"https://{marker}.invalid",
                model="sample",
                revision=uuid4(),
            ),
        ]
    )
    await db_session.commit()
    assert leg_length(jeans, test_user.body_measurements["inseam"]).value == "cropped"

    replies = capture()
    client_type = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json=replies["climate" if "archive" in request.url.host else "forecast"]
            | {"latitude": 45.67891234, "longitude": 12.34567891, "address": marker},
        )
    )
    monkeypatch.setattr(
        "app.services.trip_service.httpx.AsyncClient",
        lambda **options: client_type(transport=transport),
    )
    monkeypatch.setattr(
        WeatherService,
        "geocode_location_name",
        AsyncMock(return_value=(45.67891234, 12.34567891, marker)),
    )
    results, _answer = await run_script(
        session_maker,
        test_user,
        (
            lookup("search", "search_closet"),
            lookup("weather", "weather", place="Paris", start_date="2026-10-24"),
            lookup("climate", "weather", place="Paris", start_date="2030-10-24"),
            lookup("wears", "recent_wears"),
            lookup("suggestions", "suggestions_for_day"),
            lookup("trips", "trips"),
            lookup("rules", "my_rules"),
        ),
    )
    data = {name: result["data"] for name, result in results.items()}
    for forbidden in (marker, "109.876", "54321.89", "cropped", "45.67891234", "12.34567891"):
        assert forbidden not in str(data)
    basic_piece = {
        "id": str(jeans.id),
        "type": "jeans",
        "color": "blue",
        "untrusted_text": {"name": "jeans"},
    }
    closet_jeans, closet_shirt = (
        next(item for item in data["search"]["pieces"] if item["id"] == str(piece.id))
        for piece in (jeans, shirt)
    )
    assert closet_jeans == basic_piece | {
        "colors": ["blue", "white"],
        "pattern": "striped",
        "material": "cotton",
        "formality": "casual",
        "seasons": ["spring"],
        "needs_wash": False,
        "in_wash": False,
        "indoor_only": True,
        "excluded": True,
        "untrusted_text": {"name": "jeans", "brand": "Test brand"},
    }
    assert "pattern" not in closet_shirt and "seasons" not in closet_shirt
    jeans_card = basic_piece | {"archived": False}
    assert data["wears"]["wears"][1]["pieces"][0]["archived"] is True
    assert all(item["id"] != str(boots.id) for item in data["search"]["pieces"])
    assert data["wears"]["wears"][0]["pieces"] == [jeans_card]
    assert data["wears"]["wears"][0]["outfit_id"] == str(outfit.id)
    assert data["suggestions"]["suggestions"] == [
        {
            "id": str(suggestion.id),
            "outfit_id": str(suggestion.outfit_id),
            "is_plan": True,
            "pieces": [jeans_card],
        }
    ]
    assert data["trips"]["trips"][0]["pieces"] == [jeans_card]
    assert data["trips"]["trips"][0]["days"][0]["piece_ids"] == [str(jeans.id)]
    rules = data["rules"]
    assert rules["threshold_unit"] == "C"
    assert rules["excluded_pieces"] == rules["never_outfits"][0]["pieces"] == [jeans_card]
    assert rules["favorite_colors"] == [{"color": "navy", "scope": "everywhere"}]
    assert rules["avoided_colors"] == [{"color": "green", "scope": "near_face"}]
    assert rules["pairing_rules"] == [
        {
            "kind": "with",
            "piece": jeans_card,
            "target_piece": {
                "id": str(shirt.id),
                "type": "shirt",
                "color": "blue",
                "archived": False,
                "untrusted_text": {"name": "shirt"},
            },
        }
    ]
    assert rules["untrusted_text"]["standing_rules"] == ["Wear warm layers"]
    (forecast,) = data["weather"]["days"]
    (climate,) = data["climate"]["days"]
    assert forecast["source"] == "forecast"
    assert climate["source"] == "climate"
    assert set(climate) == {"source", "date", "low_c", "high_c"}
    await db_session.refresh(suggestion)
    assert suggestion.viewed_at is None
    store = ChatStore(session_maker)
    chat = await store.create(test_user.id, ConnectionKind.SCRIPTED)
    ref, _ = await store.accept(test_user.id, chat, uuid4(), "Add a note")
    run_id = uuid4()
    await store.claim(ref, run_id)
    await store.append(
        ref,
        run_id,
        EventKind.CARD,
        {
            "card": {
                "version": 1,
                "kind": "piece_photo_attach",
                "piece_image_url": "/photos/images/private/piece.jpg",
            }
        },
        None,
    )
    await store.append(
        ref,
        run_id,
        EventKind.CARD,
        {
            "card": {
                "version": 1,
                "kind": "outfit_action",
                "action": {"kind": "note", "outfit_id": str(outfit.id), "text": "New note"},
                "outfit_id": str(outfit.id),
                "piece_ids": [str(jeans.id)],
                "old_note": marker,
            }
        },
        None,
    )
    await store.append(
        ref,
        run_id,
        EventKind.CARD,
        {
            "card": {
                "version": 1,
                "kind": "preference_change",
                "change": {
                    "kind": "body_measurement",
                    "name": "height",
                    "value": 180,
                    "unit": "cm",
                },
                "old_value": 184.31,
            }
        },
        None,
    )
    await store.settle(ref, run_id, TurnStatus.FINISHED)
    next_ref, _ = await store.accept(test_user.id, chat, uuid4(), "Continue")
    _kind, _saved, history = await store.claim(next_ref, uuid4())
    assert marker not in str(history)
    assert "184.31" not in str(history)
    assert "/photos/images/private/piece.jpg" not in str(history)
    assert "Offered the requested action" in str(history)
    assert "Offered a preference change" in str(history)


async def test_chat_weather_uses_saved_home_and_hours(
    db_session, session_maker, test_user, monkeypatch
):
    other = await another_user(db_session)
    test_user.location_lat = Decimal("48.8566")
    test_user.location_lon = Decimal("2.3522")
    db_session.add(UserPreference(user_id=test_user.id, active_start_hour=12, active_end_hour=15))
    await db_session.commit()
    forecast = capture()["forecast"]
    requested = []

    def weather_reply(request):
        requested.append(dict(request.url.params))
        return httpx.Response(200, json=forecast)

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        "app.services.trip_service.httpx.AsyncClient",
        lambda **options: client_type(transport=httpx.MockTransport(weather_reply)),
    )
    calls = (lookup("home", "weather", start_date="2026-10-24"),)
    results, _answer = await run_script(session_maker, test_user, calls)
    no_home, _answer = await run_script(session_maker, other, calls)

    assert no_home == {"home": {"error": "no_home_place"}}
    (request,) = requested
    assert (request["latitude"], request["longitude"]) == ("48.8566", "2.3522")
    assert request["past_days"] == "1"
    (day,) = results["home"]["data"]["days"]
    hourly = forecast["hourly"]
    temps = [
        temp
        for slot, temp in zip(hourly["time"], hourly["temperature_2m"], strict=True)
        if slot[:10] == "2026-10-24" and 12 <= int(slot[11:13]) <= 15
    ]
    assert (day["low_c"], day["high_c"]) == (min(temps), max(temps))
    assert "48.8566" not in str(results) and "2.3522" not in str(results)


async def test_chat_closet_continues_at_the_byte_budget(db_session, session_maker, test_user):
    items = [
        ClothingItem(
            id=uuid4(),
            user_id=test_user.id,
            name=f"{index:02d} " + "衣" * 97,
            brand="衣" * 100,
            type="shirt",
            primary_color="navy",
            image_path="test/shirt.jpg",
            status=ItemStatus.ready,
        )
        for index in range(60)
    ]
    db_session.add_all(items)
    await db_session.commit()

    seen = []
    offset = 0
    for _page in range(len(items)):
        results, _answer = await run_script(
            session_maker, test_user, (lookup("closet", "search_closet", offset=offset),)
        )
        result = results["closet"]
        assert len(json.dumps(result, ensure_ascii=False).encode()) <= 8192
        page = result["data"]
        assert page["total"] == 60
        assert 0 < len(page["pieces"]) <= 30
        seen.extend(piece["id"] for piece in page["pieces"])
        if "next_offset" not in page:
            break
        assert page["next_offset"] == len(seen)
        offset = page["next_offset"]
    assert seen == sorted(str(item.id) for item in items)


async def test_chat_never_outfits_keep_rules_within_budget(db_session, session_maker, test_user):
    items = list((await wardrobe(db_session, test_user.id, "jeans", "shirt", "boots")).values())
    for item in items:
        item.name = "衣" * 100
    for _index in range(31):
        outfit = await record(db_session, test_user, items)
        outfit.never_at = datetime.now(UTC)
    db_session.add(
        UserPreference(
            user_id=test_user.id,
            standing_rules=["Wear warm layers"],
            color_avoid=["green"],
        )
    )
    await db_session.commit()

    results, _answer = await run_script(session_maker, test_user, (lookup("rules", "my_rules"),))
    result = results["rules"]
    assert len(json.dumps(result, ensure_ascii=False).encode()) <= 8192
    rules = result["data"]
    assert 0 < rules["left_out"] < 30
    assert len(rules["never_outfits"]) + rules["left_out"] == 31
    assert rules["untrusted_text"]["standing_rules"] == ["Wear warm layers"]
    assert rules["avoided_colors"] == [{"color": "green", "scope": "everywhere"}]


@pytest.mark.parametrize(
    ("tool", "field", "limit"), [("trips", "trips", 5), ("my_rules", "never_outfits", 30)]
)
async def test_chat_counts_rows_over_lookup_limit(
    db_session, session_maker, test_user, tool, field, limit
):
    day = get_user_today(test_user)
    items = list((await wardrobe(db_session, test_user.id, "jeans")).values())
    for offset in range(limit + 2):
        outfit = await record(db_session, test_user, items)
        if tool == "trips":
            db_session.add(trip_for(test_user, outfit, day + timedelta(days=offset)))
        else:
            outfit.never_at = datetime.now(UTC)
    await db_session.commit()
    results, _answer = await run_script(session_maker, test_user, (lookup("lookup", tool),))
    data = results["lookup"]["data"]
    assert len(data[field]) == limit
    assert data["left_out"] == 2


async def test_chat_omits_past_day_suggestions(db_session, session_maker, test_user):
    yesterday = get_user_today(test_user) - timedelta(days=1)
    pieces = list((await wardrobe(db_session, test_user.id, "jeans")).values())
    await suggest(db_session, test_user, pieces, yesterday, origin="manual")
    results, _answer = await run_script(
        session_maker,
        test_user,
        (lookup("past", "suggestions_for_day", day=yesterday.isoformat()),),
    )
    assert results["past"]["data"]["suggestions"] == []


@pytest.mark.parametrize("large", [False, True], ids=["full-outfits", "oversized"])
async def test_chat_shows_two_week_trip(db_session, session_maker, test_user, large):
    today = get_user_today(test_user)
    items = list(
        (
            await wardrobe(
                db_session,
                test_user.id,
                "jeans",
                "shirt",
                "socks",
                "boots",
                "jacket",
                "hat",
                "sweater",
            )
        ).values()
    )
    for item in items:
        item.name = "衣" * 100
    outfit = await record(db_session, test_user, items)
    trip = trip_for(test_user, outfit, today)
    trip.end_date = today + timedelta(days=13)
    pieces_by_day = []
    days = []
    for offset in range(14):
        day = today + timedelta(days=offset)
        if large:
            changed = await wardrobe(db_session, test_user.id, "socks", "jacket")
            for item in changed.values():
                item.name = "衣" * 100
            outfit = await record(db_session, test_user, [*items[:-3], *changed.values()])
        days.append({"date": day.isoformat(), "outfit_id": str(outfit.id)})
        pieces_by_day.append(
            {"date": day.isoformat(), "piece_ids": [str(item.id) for item in items]}
        )
    trip.days = days
    db_session.add(trip)
    await db_session.commit()
    results, _answer = await run_script(
        session_maker,
        test_user,
        (lookup("trip", "trips", trip_id=str(trip.id)),),
    )
    (shown,) = results["trip"]["data"]["trips"]
    assert shown["untrusted_text"]["destination"] == "Paris"
    assert (shown["start_date"], shown["end_date"]) == (
        today.isoformat(),
        trip.end_date.isoformat(),
    )
    if large:
        assert shown["too_long_to_show"] is True and "days" not in shown
    else:
        assert shown["days"] == pieces_by_day
        assert [piece["id"] for piece in shown["pieces"]] == pieces_by_day[0]["piece_ids"]


async def test_chat_recovers_from_invalid_large_and_timed_out_lookups(
    session_maker, test_user, monkeypatch
):
    async def timed_out(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(chat_tools.TripWeather, "for_dates", timed_out)
    monkeypatch.setattr(chat_tools, "offer_snapshot", timed_out)
    async with session_maker.begin() as db:
        db.add(UserPreference(user_id=test_user.id, standing_rules=["x" * 300] * 30))
    results, _answer = await run_script(
        session_maker,
        test_user,
        (
            lookup("invalid", "weather", place=" ", days=15),
            lookup("over", "my_rules"),
            lookup("timeout", "weather", place="Paris"),
            lookup("timeout-offer", "offer_clear_out", item_id=str(uuid4()), outcome="keep"),
            lookup("after", "search_closet"),
        ),
    )
    assert results == {
        "invalid": {"error": "invalid_arguments"},
        "over": {"error": "result_too_large"},
        "timeout": {"error": "timed_out"},
        "timeout-offer": {"error": "timed_out"},
        "after": {"data": {"pieces": [], "total": 0}},
    }


class PausedConnection(ScriptedConnection):
    def __init__(self):
        super().__init__(enabled=True, events=({"kind": EventKind.TEXT, "text": "Reply"},))
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.histories = []
        self.stopped = []
        self.stops_at_run = []

    async def run(self, context, tools):
        self.histories.append(context.history)
        self.stops_at_run.append(len(self.stopped))
        await context.emit({"kind": EventKind.STATUS, "text": "Working"}, {"remote": "test"})
        self.started.set()
        await context.wait_for_person(self.release.wait())
        await super().run(context, tools)

    async def stop(self, turn):
        self.stopped.append(turn.state)


@pytest_asyncio.fixture
async def chat_lane(session_maker, test_user):
    store = ChatStore(session_maker)
    connection = PausedConnection()
    runner = ChatRunner(store, {ConnectionKind.SCRIPTED: connection})
    await runner.start()
    chat_id = await store.create(test_user.id, ConnectionKind.SCRIPTED)
    try:
        yield runner, connection, test_user.id, chat_id
    finally:
        await runner.close()


async def test_retry_runs_the_message_once(chat_lane):
    runner, connection, user_id, chat_id = chat_lane
    message_id = uuid4()
    async with asyncio.timeout(HANG_TIMEOUT):
        first, retry = await asyncio.gather(
            runner.send(user_id, chat_id, message_id, "Hello"),
            runner.send(user_id, chat_id, message_id, "Hello"),
        )
        assert first == retry
        with pytest.raises(HTTPException) as reused:
            await runner.send(user_id, chat_id, message_id, "Different")
        assert reused.value.status_code == 409
        with pytest.raises(HTTPException) as conflict:
            await runner.send(user_id, chat_id, uuid4(), "Next")
        assert conflict.value.status_code == 409
        connection.release.set()
        await runner.wait_idle()
    latest, events = await runner.store.poll(user_id, chat_id)
    assert (latest.id, latest.status) == (first.turn_id, TurnStatus.FINISHED)
    assert connection.histories == [[("user", "Hello")]]
    assert [event.payload["text"] for event in events if event.kind == EventKind.TEXT] == ["Reply"]


@pytest.mark.parametrize("stopped", [False, True])
async def test_chat_remembers_offered_card_on_the_next_turn(
    chat_lane, db_session, test_user, monkeypatch, stopped
):
    runner, connection, user_id, chat_id = chat_lane
    pieces = await wardrobe(db_session, user_id, "t-shirt", "jeans")
    ids = [str(item.id) for item in pieces.values()]
    day = get_user_today(test_user).isoformat()
    connection.events = (
        lookup("offer", "offer_outfit", day=day, piece_ids=ids, name="A look", reason="Today"),
    )
    if stopped:
        run = connection.run

        async def stop_after_card(context, tools):
            await run(context, tools)
            if context.history[-1][1] == "Suggest an outfit":
                await runner.store.request_stop(
                    user_id, chat_store.TurnRef(chat_id, context.turn.turn_id)
                )

        monkeypatch.setattr(connection, "run", stop_after_card)
    connection.release.set()
    await runner.send(user_id, chat_id, uuid4(), "Suggest an outfit")
    await runner.wait_idle()
    latest, _events = await runner.store.poll(user_id, chat_id)
    assert latest.status == (TurnStatus.STOPPED if stopped else TurnStatus.FINISHED)
    connection.events = ()
    await runner.send(user_id, chat_id, uuid4(), "Swap the shoes")
    await runner.wait_idle()
    history = connection.histories[-1]
    assert [role for role, _ in history] == ["user", "assistant", "user"]
    answers = [text for role, text in history if role == "assistant"]
    assert len(answers) == 1
    assert all(value in answers[0] for value in (day, "A look", *ids))
    long_history = [
        (role, text)
        for _turn in range(250)
        for role, text in (("user", "Suggest an outfit"), ("assistant", answers[0]))
    ] + [("user", "Swap the shoes")]
    bounded = history_messages(long_history)
    assert len(bounded) < 500
    assert len(wire(bounded)) <= HISTORY_BYTES


@pytest.mark.parametrize("refusal", ["quota", "redis_unavailable", "redis_silent"])
async def test_message_quota_refuses_new_turns(chat_lane, monkeypatch, tmp_path, refusal):
    runner, connection, user_id, chat_id = chat_lane
    settings = get_settings()
    message_id = uuid4()
    if refusal == "quota":
        async with Redis.from_url(settings.redis_url) as redis:
            await redis.set(build_key(f"rate_limit:chat-messages:user:{user_id}"), 99, ex=86400)
    ref = await runner.send(user_id, chat_id, message_id, "Last message")
    async with asyncio.timeout(HANG_TIMEOUT):
        connection.release.set()
        await runner.wait_idle()
    if refusal == "redis_silent":
        deadline = None
        peer_closed = asyncio.Event()

        def stepped_timeout(delay):
            nonlocal deadline
            assert delay == 0.01
            deadline = asyncio.timeout(None)
            return deadline

        async def silent_redis(reader, writer):
            try:
                if await reader.read(4096) and deadline is not None:
                    deadline.reschedule(asyncio.get_running_loop().time())
                    await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()
                peer_closed.set()

        server = await asyncio.start_server(silent_redis, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with asyncio.timeout(HANG_TIMEOUT):
            with monkeypatch.context() as outage:
                outage.setattr(chat_store, "CHAT_QUOTA_TIMEOUT", 0.01)
                outage.setattr(chat_store, "timeout", stepped_timeout)
                outage.setattr(settings, "redis_url", f"redis://127.0.0.1:{port}/0")
                async with server:
                    assert await runner.send(user_id, chat_id, message_id, "Last message") == ref
                    assert deadline is None
                    with pytest.raises(HTTPException) as refused:
                        await runner.send(user_id, chat_id, uuid4(), "Next message")
                    assert deadline is not None and deadline.expired()
                    assert (refused.value.status_code, refused.value.detail) == (
                        503,
                        "rate_limit_unavailable",
                    )
                    await peer_closed.wait()
            other_chat = await runner.store.create(user_id, ConnectionKind.SCRIPTED)
            recovered = await runner.send(user_id, other_chat, uuid4(), "Recovered")
            await runner.wait_idle()
        latest, _events = await runner.store.poll(user_id, other_chat)
        assert (latest.id, latest.status) == (recovered.turn_id, TurnStatus.FINISHED)
        assert connection.histories == [[("user", "Last message")], [("user", "Recovered")]]
        return
    if refusal == "redis_unavailable":
        monkeypatch.setattr(settings, "redis_url", f"unix://{tmp_path.as_posix()}/missing.sock")
    assert await runner.send(user_id, chat_id, message_id, "Last message") == ref
    with pytest.raises(HTTPException) as refused:
        await runner.send(user_id, chat_id, uuid4(), "Next message")
    assert refused.value.status_code == (429 if refusal == "quota" else 503)
    assert connection.histories == [[("user", "Last message")]]


@pytest.mark.parametrize("recovery", ["poll", "send", "startup", "shutdown"])
async def test_interrupted_turn_allows_next_message(chat_lane, recovery):
    runner, connection, user_id, chat_id = chat_lane
    store = runner.store
    if recovery == "startup":
        await runner.close()
    if recovery == "shutdown":
        previous = await runner.send(user_id, chat_id, uuid4(), "Old")
        async with asyncio.timeout(HANG_TIMEOUT):
            await connection.started.wait()
        await runner.close()
        latest, _events = await store.poll(user_id, chat_id)
        assert (latest.id, latest.status) == (previous.turn_id, TurnStatus.INTERRUPTED)
        await runner.start()
    else:
        previous, _created = await store.accept(user_id, chat_id, uuid4(), "Old")
    if recovery != "shutdown":
        run_id = uuid4()
        assert await store.claim(previous, run_id) is not None
        assert await store.append(
            previous, run_id, EventKind.STATUS, {"text": "Working"}, {"remote": "test"}
        )
    if recovery in ("poll", "send"):
        async with store.sessions.begin() as db:
            dead = await db.get(ChatTurn, previous.turn_id)
            dead.heartbeat_at = datetime.now(UTC) - timedelta(seconds=31)
        if recovery == "poll":
            latest, _events = await store.poll(user_id, chat_id)
            assert (latest.id, latest.status) == (previous.turn_id, TurnStatus.INTERRUPTED)
    elif recovery == "startup":
        await runner.start()
    connection.release.set()
    current = await runner.send(user_id, chat_id, uuid4(), "New")
    async with asyncio.timeout(HANG_TIMEOUT):
        await runner.wait_idle()
    latest, events = await store.poll(user_id, chat_id)
    assert (latest.id, latest.status) == (current.turn_id, TurnStatus.FINISHED)
    assert [
        (event.turn_id, event.payload["status"])
        for event in events
        if event.kind == EventKind.TURN_DONE
    ] == [
        (previous.turn_id, TurnStatus.INTERRUPTED),
        (current.turn_id, TurnStatus.FINISHED),
    ]
    earlier_history = [[("user", "Old")]] if recovery == "shutdown" else []
    assert connection.histories == [*earlier_history, [("user", "New")]]
    assert connection.stopped == [{"remote": "test"}]
    assert connection.stops_at_run == ([0, 1] if recovery == "shutdown" else [1])


@pytest.mark.parametrize("stop_wins", [True, False])
async def test_stop_and_finish_write_one_final_event(chat_lane, stop_wins):
    runner, connection, user_id, chat_id = chat_lane
    ref = await runner.send(user_id, chat_id, uuid4(), "Hello")
    async with asyncio.timeout(HANG_TIMEOUT):
        await connection.started.wait()
        if stop_wins:
            await runner.store.request_stop(user_id, ref)
        connection.release.set()
        await runner.wait_idle()
        if not stop_wins:
            await runner.store.request_stop(user_id, ref)
    latest, events = await runner.store.poll(user_id, chat_id)
    expected = TurnStatus.STOPPED if stop_wins else TurnStatus.FINISHED
    assert (latest.id, latest.status) == (ref.turn_id, expected)
    assert [event.payload for event in events if event.kind == EventKind.TURN_DONE] == [
        {"status": expected}
    ]
    assert connection.stopped == ([{"remote": "test"}] if stop_wins else [])


async def test_deleted_chat_ends_its_turn(chat_lane):
    runner, connection, user_id, chat_id = chat_lane
    ref = await runner.send(user_id, chat_id, uuid4(), "Hello")
    async with asyncio.timeout(HANG_TIMEOUT):
        await connection.started.wait()
        await runner.store.delete(user_id, chat_id)
        await runner.wait_idle()
    async with runner.store.sessions() as db:
        assert await db.get(ChatTurn, ref.turn_id) is None
        assert not await db.scalar(
            select(func.count()).select_from(ChatEvent).where(ChatEvent.turn_id == ref.turn_id)
        )
    assert connection.stopped == [{"remote": "test"}]


async def test_waiting_turn_releases_and_reacquires_its_place(chat_lane, monkeypatch):
    runner, connection, user_id, chat_id = chat_lane
    monkeypatch.setattr(chat_runner, "MAX_RUNNING", 1)
    other = await runner.store.create(user_id, ConnectionKind.SCRIPTED)
    waiting, second_started, answer, answered, second_release = (
        asyncio.Event() for _index in range(5)
    )

    async def reply():
        waiting.set()
        await answer.wait()
        answered.set()

    async def run(context, tools):
        if context.history[-1][1] == "First":
            await context.wait_for_person(reply())
        else:
            second_started.set()
            await second_release.wait()
        await context.emit({"kind": EventKind.TEXT, "text": "Reply"}, None)

    monkeypatch.setattr(connection, "run", run)
    async with asyncio.timeout(HANG_TIMEOUT):
        first = await runner.send(user_id, chat_id, uuid4(), "First")
        await waiting.wait()
        second = await runner.send(user_id, other, uuid4(), "Second")
        await second_started.wait()
        answer.set()
        await answered.wait()
        latest, events = await runner.store.poll(user_id, chat_id)
        assert (latest.id, latest.status) == (first.turn_id, TurnStatus.RUNNING)
        assert [event.kind for event in events] == [EventKind.USER_MESSAGE]
        second_release.set()
        await runner.wait_idle()
    first_latest, _first_events = await runner.store.poll(user_id, chat_id)
    second_latest, _second_events = await runner.store.poll(user_id, other)
    assert (first_latest.id, first_latest.status) == (first.turn_id, TurnStatus.FINISHED)
    assert (second_latest.id, second_latest.status) == (second.turn_id, TurnStatus.FINISHED)


@pytest.mark.parametrize("error", ["person_wait_expired", "timed_out", "connection_failed"])
async def test_failed_turn_stops_remote(chat_lane, monkeypatch, error):
    runner, connection, user_id, chat_id = chat_lane
    monkeypatch.setattr(chat_connection, "PERSON_WAIT_TIMEOUT", 0)

    async def run(context, tools):
        await context.emit({"kind": EventKind.STATUS, "text": "Working"}, {"remote": "test"})
        if error == "person_wait_expired":
            await context.wait_for_person(asyncio.Event().wait())
        elif error == "timed_out":
            context.deadline.reschedule(asyncio.get_running_loop().time())
            await asyncio.Event().wait()
        else:
            raise RuntimeError("Connection failed")

    monkeypatch.setattr(connection, "run", run)
    ref = await runner.send(user_id, chat_id, uuid4(), "Hello")
    async with asyncio.timeout(HANG_TIMEOUT):
        await runner.wait_idle()
    latest, events = await runner.store.poll(user_id, chat_id)
    assert (latest.id, latest.status) == (ref.turn_id, TurnStatus.FAILED)
    assert events[-1].payload == {"code": error}
    assert connection.stopped == [{"remote": "test"}]


@pytest.mark.parametrize("output", ["text", "tool_result"])
async def test_large_output_finishes_the_turn(chat_lane, monkeypatch, output):
    runner, connection, user_id, chat_id = chat_lane
    ticks = count(step=0.51)
    monkeypatch.setattr(chat_runner, "monotonic", lambda: next(ticks))
    text = "word " * 6000

    async def run(context, tools):
        if output == "text":
            for _index in range(300):
                await context.emit({"kind": EventKind.TEXT, "text": "x"}, None)
        else:
            await context.emit(
                {"kind": EventKind.TOOL_RESULT, "call_id": "call-1", "result": {"text": text}},
                None,
            )

    monkeypatch.setattr(connection, "run", run)
    ref = await runner.send(user_id, chat_id, uuid4(), "Hello")
    async with asyncio.timeout(HANG_TIMEOUT):
        await runner.wait_idle()
    latest, events = await runner.store.poll(user_id, chat_id)
    assert (latest.id, latest.status) == (ref.turn_id, TurnStatus.FINISHED)
    kinds = Counter(event.kind for event in events)
    if output == "text":
        assert kinds[EventKind.TEXT] < 100
        assert (
            "".join(event.payload["text"] for event in events if event.kind == output) == "x" * 300
        )
    else:
        assert kinds[EventKind.TOOL_RESULT] == 1
        payload = next(event.payload for event in events if event.kind == output)
        assert payload["call_id"] == "call-1"
        assert payload["result"]["preview"].endswith("[truncated]")
