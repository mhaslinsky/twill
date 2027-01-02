import asyncio
import json
from base64 import b64decode
from contextlib import contextmanager
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import numpy as np
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from PIL import Image, ImageDraw
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.main import app
from app.models.chat import (
    Chat,
    ChatEvent,
    ChatPhoto,
    ChatTurn,
    ConnectionKind,
    EventKind,
    TurnStatus,
)
from app.models.considering import ItemPurchase
from app.models.item import ClothingItem, ItemHistory, ItemImage, ItemStatus, WashHistory
from app.models.item_review import ItemReview
from app.models.item_rule import ItemRule
from app.models.learning import ItemPairScore, OutfitPerformance
from app.models.outfit import Outfit, OutfitItem, OutfitSource, OutfitStatus, UserFeedback
from app.models.outfit_record import (
    InspirationImport,
    OutfitIdMap,
    OutfitPhoto,
    OutfitSuggestion,
    OutfitWear,
)
from app.models.preview import OutfitPreview, PreviewFeedback, PreviewRequest
from app.models.trip import Trip
from app.models.user import User
from app.schemas.fit_profile import FitProfile
from app.services.ai_service import AIService
from app.services.chat_store import ChatStore, TurnRef
from app.services.chat_tools import bind_tools
from app.services.chat_wishlist import wishlist_snapshot
from app.services.fit_profile_service import FitProfileService
from app.services.harborwall_connection import HarborwallConnection
from app.services.image_service import ImageService
from app.services.inspiration_service import InspirationService
from app.services.learning_service import LearningService
from app.services.pinned_ai import AddressNotAllowed
from app.services.preference_service import PreferenceService
from app.services.suggestion_service import SuggestionService
from app.services.trip_service import TripService, TripWeather
from app.services.wear_service import WearService
from app.services.weather_service import WeatherService
from app.utils.timezone import get_user_today
from app.workers.worker import expire_old_suggestions
from tests.test_buy_check import FIXTURE as BUY_CHECK_ANSWER
from tests.test_buy_check import shelf as shelf
from tests.test_day_options import TEST_HANG_CEILING_SECONDS, prepare, seed_day_option
from tests.test_day_options import day_generation as day_generation
from tests.test_day_options import forecast as forecast
from tests.test_day_options import http_ai as http_ai
from tests.test_day_options import scheduled_batch as scheduled_batch
from tests.test_harborwall_connection import HANG_TIMEOUT, MESSAGE, PHOTO_EXAMPLES
from tests.test_harborwall_connection import harborwall as harborwall
from tests.test_inspiration import inspiration as inspiration
from tests.test_inspiration import slot
from tests.test_item_type_regroup import two_outfits_apart_by_a_jacket
from tests.test_outfit_preview import configure_layers, upload
from tests.test_outfit_preview import preview_setup as preview_setup
from tests.test_outfit_preview import provider as provider
from tests.test_outfit_regroup_purchase import belt_pair
from tests.test_suggestion_eligibility import generate, previous_outfit
from tests.test_suggestion_eligibility import items as items
from tests.test_trip_delete import seed_suggested_trip
from tests.test_trip_delete_key_move import adopted as adopted
from tests.test_trips import capture


@pytest.mark.parametrize(
    ("scenario", "reason", "calls"),
    [
        ("two_taps", None, 2),
        ("overlapping_cards", None, 2),
        ("overlap", "trip_overlap", 2),
        ("first_attempt_times_out", None, 2),
        ("second_day_retries", None, 3),
        ("second_day_fails", "failed", 3),
        ("restart_after_call", "interrupted", 1),
        ("restart_before_call", "interrupted", 0),
    ],
)
async def test_chat_trip_plan_saves_once_after_all_days(
    api, db_session, session_maker, test_user, http_ai, monkeypatch, scenario, reason, calls
):
    from app.services.chat_paid_card import PaidCardRunner, interrupt_paid_cards
    from app.services.chat_trip_plan import KIND

    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    monkeypatch.setattr(get_settings(), "ai_max_retries", 2)
    runner = PaidCardRunner(session_maker)
    monkeypatch.setattr(app.state, "day_suggestions_runner", runner, raising=False)
    start = get_user_today(test_user)
    day_count = 1 if scenario == "first_attempt_times_out" else 2
    end = start + timedelta(days=day_count - 1)
    user_id = test_user.id
    db_session.add(
        ClothingItem(user_id=user_id, type="shirt", image_path="test.jpg", status=ItemStatus.ready)
    )
    await db_session.commit()

    cards = []

    async def emit(event, _state):
        cards.append(event["card"])

    offer = bind_tools(session_maker, user_id, emit)["offer_trip_plan"]
    assert (
        await offer.run(
            {
                "destination": "Lisbon",
                "start_date": start.isoformat(),
                "end_date": end.isoformat(),
                "occasions": ["casual", "date"],
            }
        )
    )["data"]["shown"]
    (card,) = cards
    event_id = await log_card(db_session, test_user, KIND, [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": card}
    second_path = None
    if scenario == "overlapping_cards":
        second_id = await log_card(db_session, test_user, KIND, [])
        second = await db_session.get(ChatEvent, second_id)
        second.payload = {"card": card}
        second_path = f"/api/v1/chats/cards/{second_id}"
    await db_session.commit()

    entered, release = asyncio.Event(), asyncio.Event()
    weather = TripWeather.climate_normal(
        start.replace(month=10, day=24), capture()["climate"]["daily"]
    )

    async def weather_reply(*_args, **_kwargs):
        if scenario == "restart_before_call":
            entered.set()
            await release.wait()
        return [(weather, "forecast")] * day_count

    if scenario == "first_attempt_times_out":
        monkeypatch.setattr(get_settings(), "ai_timeout", 1)
        monkeypatch.setattr("app.services.chat_trip_plan.OTHER_STEPS_SECONDS", 0)

    async def provider(url, body):
        if len(http_ai["prompts"]) == 1:
            entered.set()
            await release.wait()
            if scenario == "first_attempt_times_out":
                loop = asyncio.get_running_loop()
                real_time = loop.time
                advance = get_settings().ai_timeout
                monkeypatch.setattr(loop, "time", lambda: real_time() + advance)
                deadline_reached = asyncio.Event()
                loop.call_at(loop.time(), deadline_reached.set)
                await deadline_reached.wait()
                raise httpx.ReadTimeout("Provider timed out", request=httpx.Request("POST", url))
        calls_so_far = len(http_ai["prompts"])
        if (calls_so_far >= 2 and scenario == "second_day_fails") or (
            calls_so_far == 2 and scenario == "second_day_retries"
        ):
            return httpx.Response(503, request=httpx.Request("POST", url))
        lines = [
            line for line in body["messages"][-1]["content"].splitlines() if line.startswith("[")
        ]
        numbers = [
            next(int(line[1:].split("]", 1)[0]) for line in lines if f"] {kind} |" in line)
            for kind in ("shirt", "pants")
        ]
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"choices": [{"message": {"content": json.dumps({"items": numbers})}}]},
        )

    monkeypatch.setattr(TripWeather, "for_dates", weather_reply)
    http_ai["before_response"] = provider
    path = f"/api/v1/chats/cards/{event_id}"
    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        try:
            posted = await api.post(f"{path}/log")
            assert posted.status_code == 200 and posted.json()["status"] == "running", posted.text
            job = runner.tasks[event_id]
            waiting = asyncio.create_task(entered.wait())
            try:
                await asyncio.wait((job, waiting), return_when=asyncio.FIRST_COMPLETED)
            finally:
                waiting.cancel()
            assert entered.is_set(), (await api.get(f"{path}/result")).json()
            repeated = (await api.post(f"{path}/log")).json()
            assert repeated["status"] == "running"
            assert repeated["may_have_paid"] is (scenario != "restart_before_call")
            if second_path:
                refused = (await api.post(f"{second_path}/log")).json()
                assert refused["status"] == "failed" and refused["reason"] == "trip_overlap", (
                    refused
                )
                assert not refused["may_have_paid"]
                assert (await api.get(f"{second_path}/result")).json() == refused
            if scenario.startswith("restart_"):
                async with session_maker.begin() as db:
                    await interrupt_paid_cards(db, KIND)
            if scenario == "overlap":
                async with session_maker.begin() as db:
                    person = await db.get(User, user_id)
                    await WearService(db).begin(person)
                    db.add(
                        Trip(
                            user_id=user_id,
                            destination="Porto",
                            start_date=end,
                            end_date=end,
                            occasions=["casual"],
                            days=[],
                            packing=[],
                        )
                    )
            release.set()
            await asyncio.gather(job, return_exceptions=True)
        finally:
            await runner.close()

    result = (await api.get(f"{path}/result")).json()
    assert (await api.post(f"{path}/log")).json() == result
    assert len(http_ai["prompts"]) == calls
    trips = (await api.get("/api/v1/trips")).json()
    if reason is None:
        assert result["status"] == "ready"
        (trip,) = trips
        assert trip["destination"] == "Lisbon"
        assert len(result["days"]) == day_count and all(day["outfit_id"] for day in result["days"])
        assert result["days"] == [
            {"date": day["date"], "outfit_id": day["outfit_id"]} for day in trip["days"]
        ]
    else:
        assert result["status"] == "failed" and result["reason"] == reason, result
        assert result["may_have_paid"] is bool(calls)
        assert [trip["destination"] for trip in trips] == (
            ["Porto"] if scenario == "overlap" else []
        )
        assert not await db_session.scalar(
            select(OutfitSuggestion.id).where(OutfitSuggestion.user_id == user_id)
        )


@pytest.mark.parametrize("changed", [False, True])
async def test_trip_card_deletes_once_and_refuses_changed_days(
    api, db_session, session_maker, test_user, monkeypatch, changed
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    today = get_user_today(test_user)
    trip = Trip(
        user_id=test_user.id,
        destination="Paris",
        start_date=today,
        end_date=today,
        occasions=["casual"],
        days=[{"date": today.isoformat()}],
        packing=[],
    )
    db_session.add(trip)
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["find_trips"].run({})
    assert (await tools["offer_trip_delete"].run({"trip_id": str(trip.id)}))["data"]["shown"]
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    if changed:
        trip.days = [{"date": today.isoformat(), "occasion": "work"}]
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event_id}/log"
    response = await api.post(path)
    assert response.status_code == (409 if changed else 200), response.text
    if not changed:
        assert (await api.post(path)).json() == response.json()
    remaining = await db_session.scalar(select(Trip.id).where(Trip.id == trip.id))
    assert (remaining is not None) == changed


async def test_trip_card_keeps_worn_outfit(api, db_session, session_maker, test_user, monkeypatch):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    trip, outfit, legacy_id, suggestion = await seed_suggested_trip(db_session, test_user.id)
    db_session.add(
        OutfitWear(
            user_id=test_user.id,
            outfit_id=outfit.id,
            local_date=trip.start_date,
            suggestion_id=suggestion.id,
        )
    )
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["find_trips"].run({})
    assert (await tools["offer_trip_delete"].run({"trip_id": str(trip.id)}))["data"]["shown"]
    assert offered[0]["card"]["unused_outfits"] == 1
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    assert response.status_code == 200, response.text
    assert await db_session.scalar(select(Outfit.id).where(Outfit.id == outfit.id)) == outfit.id
    assert await db_session.scalar(select(Outfit.id).where(Outfit.id == legacy_id)) is None


async def test_trip_delete_preview_keeps_outfit_pictures_after_commit(
    api, db_session, test_user, monkeypatch, tmp_path
):
    monkeypatch.setattr(get_settings(), "storage_path", str(tmp_path))
    trip, drawn_outfit, unused_outfit_id, _suggestion = await seed_suggested_trip(
        db_session, test_user.id
    )
    unused_outfit = await db_session.get(Outfit, unused_outfit_id)
    unused_outfit.image_path = "unused-outfit.jpg"
    db_session.add(
        OutfitPreview(
            outfit_id=drawn_outfit.id,
            user_id=test_user.id,
            paths={"image_path": "drawn-outfit.jpg"},
        )
    )
    await db_session.commit()
    picture_paths = [tmp_path / "drawn-outfit.jpg", tmp_path / "unused-outfit.jpg"]
    for picture_path in picture_paths:
        Image.new("RGB", (1, 1), "red").save(picture_path)

    response = await api.get(f"/api/v1/trips/{trip.id}/delete-preview")

    assert response.status_code == 200, response.text
    assert response.json()["unused_outfits"] == 1
    assert picture_paths[0].is_file()
    assert picture_paths[1].is_file()
    assert await db_session.get(Outfit, unused_outfit_id, populate_existing=True) is not None
    assert await db_session.get(OutfitPreview, drawn_outfit.id, populate_existing=True) is not None


async def test_trip_card_refuses_outfit_changed_back_to_same_values(
    api, db_session, session_maker, test_user, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    trip, outfit, _legacy_id, _suggestion = await seed_suggested_trip(db_session, test_user.id)
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["find_trips"].run({})
    assert (await tools["offer_trip_delete"].run({"trip_id": str(trip.id)}))["data"]["shown"]
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    outfit.name = "Changed"
    await db_session.commit()
    outfit.name = None
    await db_session.commit()
    response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    assert response.status_code == 409
    assert await db_session.scalar(select(Trip.id).where(Trip.id == trip.id)) == trip.id


@pytest.mark.usefixtures("before_cutover")
async def test_trip_card_moves_shared_outfit_to_the_next_trip(
    api, db_session, session_maker, test_user, monkeypatch, adopted
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    heir = await adopted.dated_outfit(adopted.next_date)
    remaining = await adopted.suggest(adopted.next_date)
    other_trip = await adopted.plan(remaining, legacy=heir)
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["find_trips"].run({})
    assert (await tools["offer_trip_delete"].run({"trip_id": str(adopted.trip.id)}))["data"][
        "shown"
    ]
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    assert response.status_code == 200, response.text
    await db_session.refresh(other_trip)
    assert other_trip.days[0]["outfit_id"] == str(heir.id)


async def test_trip_screen_refuses_stale_deletion(api, db_session, test_user):
    trip, _outfit, _legacy_id, _suggestion = await seed_suggested_trip(db_session, test_user.id)
    preview = await api.get(f"/api/v1/trips/{trip.id}/delete-preview")
    assert preview.status_code == 200
    trip.days = [{"date": trip.start_date.isoformat()}]
    await db_session.commit()
    response = await api.delete(
        f"/api/v1/trips/{trip.id}",
        params={
            "revision": preview.json()["revision"],
            "outfits_hash": preview.json()["outfits_hash"],
        },
    )
    assert response.status_code == 409
    assert await db_session.scalar(select(Trip.id).where(Trip.id == trip.id)) == trip.id


@pytest.mark.parametrize("entry", ["card", "screen"])
async def test_trip_delete_accepts_a_viewed_suggestion(
    api, db_session, session_maker, test_user, monkeypatch, entry
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    trip, _outfit, _legacy_id, suggestion = await seed_suggested_trip(db_session, test_user.id)
    if entry == "card":
        offered = []

        async def emit(payload, state):
            offered.append(payload)

        tools = bind_tools(session_maker, test_user.id, emit)
        await tools["find_trips"].run({})
        assert (await tools["offer_trip_delete"].run({"trip_id": str(trip.id)}))["data"]["shown"]
        event_id = await log_card(db_session, test_user, "wear", [])
        event = await db_session.get(ChatEvent, event_id)
        event.payload = {"card": offered[0]["card"]}
        await db_session.commit()
    else:
        preview = (await api.get(f"/api/v1/trips/{trip.id}/delete-preview")).json()

    await SuggestionService(db_session).mark_viewed(test_user.id, [suggestion.id])
    await db_session.commit()
    await db_session.refresh(suggestion)
    assert suggestion.status == "viewed"
    if entry == "card":
        response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    else:
        response = await api.delete(
            f"/api/v1/trips/{trip.id}",
            params={"revision": preview["revision"], "outfits_hash": preview["outfits_hash"]},
        )
    assert response.status_code == (200 if entry == "card" else 204), response.text
    assert await db_session.scalar(select(Trip.id).where(Trip.id == trip.id)) is None


@pytest.mark.parametrize("entry", ["card", "screen"])
@pytest.mark.parametrize("change", ["rating", "suggestion"])
async def test_trip_delete_rolls_back_if_actual_deletion_changes(
    api, db_session, session_maker, test_user, monkeypatch, tmp_path, entry, change
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    monkeypatch.setattr(get_settings(), "storage_path", str(tmp_path))
    trip, outfit, kept_id, suggestion = await seed_suggested_trip(db_session, test_user.id)
    kept = await db_session.get(Outfit, kept_id)
    kept.rating = 4
    outfit.image_path = "trip-outfit.jpg"
    await db_session.commit()
    picture = tmp_path / outfit.image_path
    Image.new("RGB", (1, 1), "red").save(picture)
    trip_id, outfit_id, suggestion_id = trip.id, outfit.id, suggestion.id
    if entry == "card":
        offered = []

        async def emit(payload, state):
            offered.append(payload)

        tools = bind_tools(session_maker, test_user.id, emit)
        await tools["find_trips"].run({})
        assert (await tools["offer_trip_delete"].run({"trip_id": str(trip_id)}))["data"]["shown"]
        event_id = await log_card(db_session, test_user, "wear", [])
        event = await db_session.get(ChatEvent, event_id)
        event.payload = {"card": offered[0]["card"]}
        await db_session.commit()
    else:
        preview = (await api.get(f"/api/v1/trips/{trip_id}/delete-preview")).json()
    original_delete = TripService.delete
    updated = False

    async def change_before_real_delete(service, user, requested_id, *, commit=True):
        nonlocal updated
        if not service.db.in_nested_transaction() and not updated:
            async with session_maker() as other_session:
                if change == "rating":
                    statement = update(Outfit).where(Outfit.id == kept_id).values(rating=None)
                else:
                    statement = (
                        update(OutfitSuggestion)
                        .where(OutfitSuggestion.id == suggestion_id)
                        .values(outfit_id=kept_id)
                    )
                await other_session.execute(statement)
                await other_session.commit()
            updated = True
        return await original_delete(service, user, requested_id, commit=commit)

    monkeypatch.setattr(TripService, "delete", change_before_real_delete)
    if entry == "card":
        response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    else:
        response = await api.delete(
            f"/api/v1/trips/{trip_id}",
            params={"revision": preview["revision"], "outfits_hash": preview["outfits_hash"]},
        )
    assert updated
    assert response.status_code == 409, response.text
    assert await db_session.scalar(select(Trip.id).where(Trip.id == trip_id)) == trip_id
    assert await db_session.scalar(select(Outfit.id).where(Outfit.id == outfit_id)) == outfit_id
    assert await db_session.scalar(select(Outfit.id).where(Outfit.id == kept_id)) == kept_id
    assert (
        await db_session.scalar(
            select(OutfitSuggestion.id).where(OutfitSuggestion.id == suggestion_id)
        )
        == suggestion_id
    )
    expected_suggestion_outfit = kept_id if change == "suggestion" else outfit_id
    assert (
        await db_session.scalar(
            select(OutfitSuggestion.outfit_id).where(OutfitSuggestion.id == suggestion_id)
        )
        == expected_suggestion_outfit
    )
    assert picture.is_file()


async def test_trip_card_cannot_delete_another_users_trip(
    api, db_session, session_maker, test_user, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    other = User(external_id=str(uuid4()), email=f"{uuid4()}@example.com", display_name="Other")
    db_session.add(other)
    await db_session.flush()
    trip, _outfit, _legacy_id, _suggestion = await seed_suggested_trip(db_session, other.id)
    owned, _outfit, _legacy_id, _suggestion = await seed_suggested_trip(db_session, test_user.id)
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["find_trips"].run({})
    assert (await tools["offer_trip_delete"].run({"trip_id": str(owned.id)}))["data"]["shown"]
    own_event_id = await log_card(db_session, test_user, "wear", [])
    own_event = await db_session.get(ChatEvent, own_event_id)
    own_event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    assert (await api.post(f"/api/v1/chats/cards/{own_event_id}/log")).status_code == 200
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": {"version": 1, "kind": "trip_delete", "trip_id": str(trip.id)}}
    await db_session.commit()
    response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    assert response.status_code == 404
    assert await db_session.scalar(select(Trip.id).where(Trip.id == trip.id)) == trip.id


SUGGESTIONS = "/api/v1/suggestions"
PLAN = f"{SUGGESTIONS}/plan"


@pytest_asyncio.fixture
async def api(session_maker, auth_headers):
    """Each request gets its own session that commits or rolls back, as in the app."""

    async def per_request_db():
        async with session_maker() as session:
            session.info["pid"] = await session.scalar(text("SELECT pg_backend_pid()"))
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    app.dependency_overrides[get_db] = per_request_db
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test", headers=auth_headers
    ) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.mark.parametrize(
    ("scenario", "refusal"),
    [
        ("disabled", "harborwall_photos_disabled"),
        ("old_chat", "harborwall_photo_chat_old"),
        ("lost_then_expired", None),
        ("invalid", "harborwall_photo_rejected"),
        ("too_large", "harborwall_photo_size"),
        ("busy", "harborwall_photo_busy"),
        ("photo_quota", "quota_reached"),
        ("full_chat", "harborwall_photo_chat_full"),
        ("expired_full_chat", None),
        ("revoked", "key_refused"),
        ("setup_missing", "setup_missing"),
        ("quota", "quota_reached"),
        ("text_body_limit", "harborwall_photo_size"),
        ("turn_body_limit", "harborwall_photo_size"),
        ("convert_photo", None),
        ("upload", None),
        ("newer_definition", None),
    ],
)
async def test_harborwall_chat_attachments(
    api, harborwall, test_user, db_session, monkeypatch, scenario, refusal
):
    peer, make_runner, chat_id, _settings = harborwall
    runner = make_runner()
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    monkeypatch.setattr(app.state, "chat_runner", runner, raising=False)
    peer.photos = scenario not in {"disabled", "old_chat"}
    first_photo_version = 24
    if peer.photos:
        peer.version = first_photo_version

    async def before_start(_message):
        pass

    peer.before_start = before_start
    images = PHOTO_EXAMPLES["createTurnRequest"][0]["images"]
    photos = tuple(b64decode(image["data"]) for image in images)
    if scenario == "text_body_limit":
        peer.limit_overrides = {"maxBodyBytes": 40}
    if scenario in {"turn_body_limit", "convert_photo"}:
        limits = PHOTO_EXAMPLES["capabilities"][0]["limits"]["images"]
        overrides = (
            {"maxTurnBodyBytes": 160}
            if scenario == "turn_body_limit"
            else {"mediaTypes": ["image/jpeg"]}
        )
        peer.limit_overrides = {"images": {**limits, **overrides}}
    path = f"/api/v1/chats/{chat_id}"
    async with asyncio.timeout(HANG_TIMEOUT):
        await runner.start()
        try:
            if scenario == "old_chat":
                await runner.send(test_user.id, chat_id, uuid4(), MESSAGE)
                await runner.wait_idle()
                peer.photos, peer.version = True, first_photo_version

            request = {
                "data": {"client_message_id": str(uuid4()), "message": MESSAGE},
                "files": {"photos": ("attachment.png", photos[0], "image/png")},
            }
            if scenario in {"revoked", "setup_missing", "quota"}:
                peer.scenario = scenario
                response = await api.post(f"{path}/messages", **request)
                assert response.status_code == (429 if scenario == "quota" else 422)
                assert response.json() == {"detail": refusal}
                assert (await api.get(f"{path}/events")).json()["events"] == []
                return

            capabilities = await api.get("/api/v1/chats/harborwall-capabilities")
            assert capabilities.json() == {"images": scenario != "disabled"}
            if scenario in {"disabled", "old_chat"}:
                response = await api.post(f"{path}/messages", **request)
                assert (response.status_code, response.json()) == (422, {"detail": refusal})
                await runner.send(test_user.id, chat_id, uuid4(), MESSAGE)
                await runner.wait_idle()
                assert (await runner.store.poll(test_user.id, chat_id))[
                    0
                ].status == TurnStatus.FINISHED
                return

            if scenario == "upload":
                original = transparent_jacket_photo()
                request["files"]["photos"] = ("jacket.png", original, "image/png")
                accepted = await api.post(f"{path}/messages", **request)
                assert accepted.status_code == 202, accepted.text
                repeated = await api.post(f"{path}/messages", **request)
                assert repeated.status_code == 202, repeated.text
                assert repeated.json() == accepted.json()
                await runner.wait_idle()
                repeated = await api.post(f"{path}/messages", **request)
                assert repeated.status_code == 202, repeated.text
                assert repeated.json() == accepted.json()
                latest, events = await runner.store.poll(test_user.id, chat_id)
                assert latest.status == TurnStatus.FINISHED
                assert len(peer.turns) == 1
                photo_id = events[0].payload["photo_ids"][0]
                saved = (await api.get(f"{path}/photos/{photo_id}")).content
                sent = json.loads(next(iter(peer.turns.values()))[0])["images"][0]
                assert sent["mediaType"] == "image/jpeg" and b64decode(sent["data"]) == saved

                monkeypatch.setattr(get_settings(), "ai_vision_enabled", False)
                piece = await api.post(
                    "/api/v1/items",
                    files={"image": request["files"]["photos"]},
                    data={"skip_ai": "true"},
                )
                assert piece.status_code == 201, piece.text
                own_chat = Chat(
                    user_id=test_user.id, client_id=uuid4(), connection_kind=ConnectionKind.OWN_KEY
                )
                db_session.add(own_chat)
                await db_session.commit()
                resent = await api.post(
                    f"/api/v1/chats/{own_chat.client_id}/messages",
                    data={**request["data"], "client_message_id": str(uuid4())},
                    files={"photos": ("chat.jpg", saved, "image/jpeg")},
                )
                assert resent.status_code == 202, resent.text
                await runner.wait_idle()
                turn_id = UUID(resent.json()["turn_id"])
                photo_id = await db_session.scalar(
                    select(ChatPhoto.id).where(ChatPhoto.turn_id == turn_id)
                )
                card = ChatEvent(
                    turn_id=turn_id,
                    kind=EventKind.CARD,
                    payload={
                        "card": {
                            "version": 1,
                            "kind": "piece_photo_create",
                            "photo_id": str(photo_id),
                        }
                    },
                )
                db_session.add(card)
                await db_session.commit()
                result = await api.post(f"/api/v1/chats/cards/{card.id}/log")
                assert result.status_code == 200, result.text
                assert result.json()["status"] == "duplicate"
                assert result.json()["item_id"] == piece.json()["id"]
                return
            if scenario == "newer_definition":
                await runner.send(test_user.id, chat_id, uuid4(), MESSAGE)
                await runner.wait_idle()
                peer.version += 1
                await runner.send(test_user.id, chat_id, uuid4(), MESSAGE, photos)
                await runner.wait_idle()
                latest, _events = await runner.store.poll(test_user.id, chat_id)
                assert latest.status == TurnStatus.FINISHED
                sent = json.loads(next(reversed(peer.turns.values()))[0])
                assert sent["expectedDefinitionVersion"] == first_photo_version
                assert sent["images"] == images
                return
            if scenario == "lost_then_expired":
                peer.scenario = "lost"
            errors = {
                "invalid": (400, "validation_failed"),
                "too_large": (413, "payload_too_large"),
                "busy": (429, None),
                "photo_quota": (429, "rate_limited"),
            }
            peer.photo_error = errors.get(scenario)
            if scenario in {"full_chat", "expired_full_chat"}:
                for _batch in range(5):
                    await runner.send(test_user.id, chat_id, uuid4(), MESSAGE, photos * 2)
                    await runner.wait_idle()
                before = (await api.get(f"{path}/events")).json()
                if scenario == "expired_full_chat":
                    peer.conversation, peer.conversation_id = False, "replacement"
                response = await api.post(f"{path}/messages", **request)
                if scenario == "full_chat":
                    assert (response.status_code, response.json()) == (422, {"detail": refusal})
                    assert (await api.get(f"{path}/events")).json() == before
                    assert len(peer.turns) == 5
                else:
                    assert response.status_code == 202
                    await runner.wait_idle()
                    latest, _events = await runner.store.poll(test_user.id, chat_id)
                    assert latest.status == TurnStatus.FINISHED
                    assert latest.connection_state["conversation_id"] == "replacement"
                    assert latest.connection_state["photos_sent"] == 1
                return
            first = await runner.send(test_user.id, chat_id, uuid4(), MESSAGE, photos)
            await runner.wait_idle()
            page = (await api.get(f"{path}/events")).json()
            if refusal:
                assert page["latest_turn"]["status"] == "failed"
                assert page["events"][-1]["payload"] == {"code": refusal}
                if scenario in errors:
                    assert peer.records[-1]["http_status"] == errors[scenario][0]
                else:
                    assert not peer.turns
                return

            turn_requests = [
                body
                for method, target, body in peer.requests
                if method == "POST" and target.endswith("/turns")
            ]
            body = json.loads(turn_requests[0])
            if scenario == "convert_photo":
                assert page["latest_turn"]["status"] == "finished"
                assert body["images"][0]["mediaType"] == "image/jpeg"
                with Image.open(BytesIO(b64decode(body["images"][0]["data"]))) as converted:
                    assert converted.format == "JPEG"
                assert body["images"][1] == images[1]
                return
            assert body == {
                "clientMessageId": str(first.turn_id),
                "text": MESSAGE,
                "expectedDefinitionVersion": first_photo_version,
                "contextNote": body["contextNote"],
                "images": images,
            }
            assert turn_requests == [turn_requests[0], turn_requests[0]]
            assert len(peer.turns) == 1
            assert page["latest_turn"]["status"] == "finished"
            assert peer.records[0]["images"] == []
            assert all(
                image["data"] not in json.dumps(peer.records, default=str) for image in images
            )

            peer.conversation, peer.conversation_id, peer.scenario = False, "replacement", ""
            await runner.send(test_user.id, chat_id, uuid4(), "Follow up")
            await runner.wait_idle()
            page = (await api.get(f"{path}/events")).json()
            assert page["latest_turn"]["status"] == "finished"
            assert any(
                event["kind"] == "text" and event["turn_id"] == page["latest_turn"]["id"]
                for event in page["events"]
            )
            saved = next(
                event["payload"] for event in page["events"] if event["kind"] == "user_message"
            )
            assert (await api.get(f"{path}/photos/{saved['photo_ids'][0]}")).content == photos[0]
            create = [
                json.loads(body)
                for method, target, body in peer.requests
                if (method, target) == ("POST", "/api/app/v1/conversations")
            ][-1]
            assert "[Photo attached in the original conversation]" in create["contextNote"]
            last_turn = json.loads(next(reversed(peer.turns.values()))[0])
            assert "images" not in last_turn
            assert all(image["data"] not in json.dumps(create) for image in images)
        finally:
            await runner.close()


@pytest_asyncio.fixture
async def closet(db_session, test_user):
    types = {
        "shirt": "t-shirt",
        "jeans": "jeans",
        "sneakers": "sneakers",
        "boots": "boots",
        "sweater": "sweater",
        "socks": "socks",
    }
    pieces = {
        name: ClothingItem(
            id=uuid4(),
            user_id=test_user.id,
            type=kind,
            image_path=f"test/{name}.jpg",
            status=ItemStatus.ready,
            primary_color="blue",
        )
        for name, kind in types.items()
    }
    db_session.add_all(pieces.values())
    await db_session.commit()
    return pieces


async def make_outfit(db, user, closet, names, **fields) -> Outfit:
    ids = [closet[name].id for name in names]
    outfit_id = uuid4()
    outfit = Outfit(
        id=outfit_id,
        user_id=user.id,
        identity_key=await SuggestionService(db).identity_key_for_items(user.id, ids, outfit_id),
        **{"occasion": "work", "source": OutfitSource.manual, **fields},
        items=[
            OutfitItem(
                item_id=item_id, position=position, layer_type="base" if not position else None
            )
            for position, item_id in enumerate(ids)
        ],
    )
    db.add(outfit)
    await db.commit()
    return outfit


def proposal(closet, names):
    return [
        {"item_id": str(closet[name].id), "layer_type": None, "position": position}
        for position, name in enumerate(names)
    ]


async def add_row(db, outfit, day, origin="on_demand", **fields) -> OutfitSuggestion:
    row = OutfitSuggestion(
        id=uuid4(),
        user_id=outfit.user_id,
        outfit_id=outfit.id,
        suggested_for=day,
        origin=origin,
        **{
            "occasion": outfit.occasion,
            "proposed_items": fields.get("proposed_items")
            or [
                {
                    "item_id": str(link.item_id),
                    "layer_type": link.layer_type,
                    "position": link.position,
                }
                for link in outfit.items
            ],
            **fields,
        },
    )
    db.add(row)
    await db.commit()
    return row


async def rows_for(db, user_id, day=None) -> dict:
    query = select(OutfitSuggestion).where(OutfitSuggestion.user_id == user_id)
    if day is not None:
        query = query.where(OutfitSuggestion.suggested_for == day)
    found = await db.scalars(query.execution_options(populate_existing=True))
    return {row.id: row for row in found}


async def statuses(db, user_id, *rows):
    found = await rows_for(db, user_id)
    return [found[row.id].status for row in rows]


async def plan(api, outfit, day):
    return await api.post(PLAN, json={"outfit_id": str(outfit.id), "date": day.isoformat()})


async def planned(api, outfit, day) -> dict:
    response = await plan(api, outfit, day)
    assert response.status_code == 201, response.text
    return response.json()


async def test_planning_a_chat_card_twice_keeps_one_plan_and_preserves_saved_pieces(
    api, db_session, test_user, closet, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    closet["shirt"].name = "Blue shirt"
    await db_session.commit()
    day = get_user_today(test_user) + timedelta(days=1)
    existing = await make_outfit(
        db_session, test_user, closet, ["shirt", "jeans", "socks"], status=OutfitStatus.rejected
    )
    chat = Chat(user_id=test_user.id, client_id=uuid4(), connection_kind=ConnectionKind.SCRIPTED)
    db_session.add(chat)
    await db_session.flush()
    turn = ChatTurn(chat_id=chat.id, client_message_id=uuid4(), status=TurnStatus.FINISHED)
    db_session.add(turn)
    await db_session.flush()
    event = ChatEvent(
        turn_id=turn.id,
        kind=EventKind.CARD,
        payload={
            "card": {
                "version": 1,
                "kind": "outfit",
                "day": day.isoformat(),
                "name": "A look",
                "reason": "For today",
                "piece_ids": [str(closet[name].id) for name in ("shirt", "jeans")],
            }
        },
    )
    db_session.add(event)
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event.id}/plan"
    token = await api.post("/api/v1/users/me/access-tokens", json={"name": "Test"})
    assert token.status_code == 201
    refused = await api.post(path, headers={"Authorization": f"Bearer {token.json()['token']}"})
    assert refused.status_code == 403
    first, second = await asyncio.gather(api.post(path), api.post(path))
    retry = await api.post(path)
    assert first.status_code == second.status_code == retry.status_code == 201
    assert first.json()["id"] == second.json()["id"] == retry.json()["id"]
    await db_session.refresh(existing)
    assert existing.status == OutfitStatus.pending
    rows = await rows_for(db_session, test_user.id, day)
    assert len(rows) == 1
    assert {entry["item_id"] for entry in next(iter(rows.values())).proposed_items} == {
        str(closet[name].id) for name in ("shirt", "jeans")
    }
    links = await db_session.scalars(
        select(OutfitItem.item_id).where(OutfitItem.outfit_id == existing.id)
    )
    assert set(links) == {closet[name].id for name in ("shirt", "jeans", "socks")}
    closet["shirt"].needs_wash = True
    await db_session.commit()
    dirty = await api.post(path)
    assert dirty.status_code == 409
    assert dirty.json()["detail"] == {
        "error_code": "OUTFIT_PIECES_IN_WASH",
        "pieces": [closet["shirt"].name],
    }
    closet["shirt"].needs_wash = False
    db_session.add(OutfitWear(user_id=test_user.id, outfit_id=existing.id, local_date=day))
    await db_session.commit()
    logged = await api.post(path)
    assert logged.status_code == 409
    assert logged.json()["detail"]["error_code"] == "DAY_LOGGED"


async def log_card(db, user, kind, piece_ids, day=None):
    chat = Chat(user_id=user.id, client_id=uuid4(), connection_kind=ConnectionKind.SCRIPTED)
    db.add(chat)
    await db.flush()
    turn = ChatTurn(
        chat_id=chat.id,
        client_message_id=uuid4(),
        status=TurnStatus.FINISHED,
        finished_at=datetime.now(UTC),
    )
    db.add(turn)
    await db.flush()
    db.add(ChatEvent(turn_id=turn.id, kind=EventKind.USER_MESSAGE, payload={"text": "Log this"}))
    card = {"version": 1, "kind": kind, "piece_ids": [str(item_id) for item_id in piece_ids]}
    if day is not None:
        card["day"] = day.isoformat()
    event = ChatEvent(turn_id=turn.id, kind=EventKind.CARD, payload={"card": card})
    db.add(event)
    await db.commit()
    return event.id


@pytest.mark.parametrize(
    "scenario", ["two_taps", "restart", "missing_key", "bought", "cancel_save"]
)
async def test_buy_check_card_keeps_its_result_private_and_runs_once(
    api, db_session, session_maker, test_user, shelf, monkeypatch, scenario
):
    from app.services import buy_check_service, chat_buy_check
    from app.services.chat_buy_check import KIND
    from app.services.chat_paid_card import PaidCardRunner, interrupt_paid_cards

    settings = get_settings()
    monkeypatch.setattr(settings, "chat_enabled", True)
    monkeypatch.setattr(
        settings, "wardrowbe_openrouter_api_key", None if scenario == "missing_key" else "stub-only"
    )
    shelf.notes += " | Works: collar stays flat"
    await db_session.commit()
    runner = PaidCardRunner(session_maker)
    monkeypatch.setattr(app.state, "day_suggestions_runner", runner, raising=False)
    entered, release = asyncio.Event(), asyncio.Event()
    saving, finish_save = asyncio.Event(), asyncio.Event()
    requests = []

    if scenario == "cancel_save":
        end_paid_card = chat_buy_check.end_paid_card

        async def save(db, event_id, result):
            saving.set()
            await finish_save.wait()
            return await end_paid_card(db, event_id, result)

        monkeypatch.setattr(chat_buy_check, "end_paid_card", save)

    async def answer(request):
        requests.append(str(request.url))
        entered.set()
        await release.wait()
        return httpx.Response(200, json=BUY_CHECK_ANSWER)

    monkeypatch.setattr(
        buy_check_service,
        "AsyncClient",
        lambda **kwargs: AsyncClient(transport=httpx.MockTransport(answer), **kwargs),
    )
    cards = []

    async def emit(event, _state):
        cards.append(event["card"])

    tools = bind_tools(session_maker, test_user.id, emit, connection_kind=ConnectionKind.HARBORWALL)
    inputs = {"item_id": str(shelf.id)}
    assert (await tools["offer_buy_check"].run(inputs))["data"]["shown"]
    assert (await tools["offer_buy_check"].run(inputs))["reason"] == "already_answered"
    (card,) = cards
    event_id = await log_card(db_session, test_user, KIND, [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": card}
    await db_session.commit()
    if scenario == "bought":
        bought = await api.post(f"/api/v1/considering/{shelf.id}/bought")
        assert bought.status_code == 200, bought.text

    path = f"/api/v1/chats/cards/{event_id}"
    paid = scenario in ("two_taps", "restart", "cancel_save")
    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        try:
            start = await api.post(f"{path}/log")
            assert start.status_code == 200, start.text
            job = runner.tasks.get(event_id)
            if paid:
                await entered.wait()
                assert (await api.post(f"{path}/log")).json()["status"] == "running"
                if scenario == "restart":
                    async with session_maker.begin() as db:
                        await interrupt_paid_cards(db, KIND)
                    assert (await api.post(f"{path}/log")).json()["reason"] == "interrupted"
                release.set()
            if scenario == "cancel_save":
                await saving.wait()
                job.cancel()
                asyncio.get_running_loop().call_soon(finish_save.set)
                with pytest.raises(asyncio.CancelledError):
                    await job
            elif job is not None:
                await job
        finally:
            finish_save.set()
            await runner.close()
    saved = (await api.get(f"{path}/result")).json()
    assert (await api.post(f"{path}/log")).json() == saved
    assert len(requests) == int(paid)
    assert saved["may_have_paid"] is paid
    if scenario in ("restart", "bought"):
        assert (
            saved["reason"] == {"restart": "interrupted", "bought": "piece_unavailable"}[scenario]
        )
    elif scenario == "missing_key":
        assert saved["answer"]["error"] == "missing_key"
    else:
        assert saved["answer"]["percentage"] == 98
        assert "collar stays flat" in str(saved)
        chat_id = await db_session.scalar(
            select(ChatTurn.chat_id).join(ChatEvent).where(ChatEvent.id == event_id)
        )
        store = ChatStore(session_maker)
        ref, _created = await store.accept(test_user.id, chat_id, uuid4(), "Continue")
        _kind, _saved, history = await store.claim(ref, uuid4())
        assert "98" in str(history) and "style_and_look" in str(history)
        assert "collar stays flat" not in str(history)
        assert "regular" not in str(history)


def test_buy_check_keeps_citations_in_each_group_when_the_card_fills():
    from app.services.chat_buy_check import KIND, card_answer
    from app.services.chat_runner import event_size
    from app.services.chat_store import MAX_EVENT_BYTES

    card = {"version": 1, "kind": KIND, "item_id": str(uuid4()), "name": "Jacket"}
    sources = [{"item_id": str(uuid4()), "quote": "試" * 220} for _source in range(100)]
    result = card_answer(
        card,
        {
            "status": "scored",
            "percentage": 85,
            "error": None,
            "near_duplicate": False,
            "pluses": [{"kind": "fit_and_cut", "citations": sources}],
            "minuses": [{"kind": "feel_and_quality", "citations": sources[:1]}],
            "unknowns": [
                {"kind": "style_and_look", "citations": sources[1:2]},
                {"kind": "fit_and_cut", "citations": []},
            ],
        },
        True,
    )
    assert event_size({"card": card, "result": result}) <= MAX_EVENT_BYTES
    answer = result["answer"]
    assert 1 < len(answer["pluses"][0]["citations"]) < len(sources)
    assert answer["minuses"][0]["citations"][0]["quote"].endswith("…")
    assert answer["unknowns"][0]["citations"][0]["quote"].endswith("…")
    assert answer["unknowns"][1] == {"kind": "fit_and_cut", "citations": []}


async def test_chat_photo_keeps_files_when_rollback_fails(monkeypatch):
    from app.services.chat_piece_photo import recover_photo_commit

    db = AsyncMock()
    db.rollback.side_effect = RuntimeError("rollback failed")
    fresh = AsyncMock()
    monkeypatch.setattr("app.services.chat_piece_photo.database.async_session_maker", fresh)
    assert await recover_photo_commit(db, uuid4(), 1, {"image_path": "test.jpg"}) is None
    fresh.assert_not_called()


async def test_chat_photo_recovery_waits_for_the_card_commit(db_session, session_maker, test_user):
    from app.services.chat_piece_photo import recover_photo_commit

    event_id = await log_card(db_session, test_user, "wear", [])
    image_path = f"{test_user.id}/{uuid4()}.jpg"
    image_file = Path(get_settings().storage_path) / image_path
    image_file.parent.mkdir(parents=True, exist_ok=True)
    image_file.write_bytes(b"photo")
    item_id = uuid4()
    result = {"kind": "piece_photo_create", "status": "created", "item_id": str(item_id)}
    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        async with session_maker() as holder, session_maker() as failed:
            pid = await holder.scalar(text("SELECT pg_backend_pid()"))
            event = await holder.scalar(
                select(ChatEvent).where(ChatEvent.id == event_id).with_for_update()
            )
            event.payload = {**event.payload, "result": result}
            holder.add(
                ClothingItem(id=item_id, user_id=test_user.id, type="shirt", image_path=image_path)
            )
            await holder.flush()
            recovery = asyncio.create_task(
                recover_photo_commit(
                    failed, test_user.id, event_id, {"image_path": image_path}, result
                )
            )
            blocked = await while_blocked(session_maker, pid, recovery)
            await holder.commit()
            recovered = await recovery
    assert blocked
    assert recovered == result
    assert image_file.is_file()


def transparent_jacket_photo(*, pocket=False):
    image = Image.new("RGBA", (320, 420), (21, 28, 35, 0))
    draw = ImageDraw.Draw(image)
    draw.polygon(
        [
            (90, 68),
            (25, 112),
            (12, 309),
            (72, 320),
            (93, 210),
            (88, 366),
            (230, 366),
            (225, 210),
            (251, 320),
            (307, 309),
            (285, 112),
            (225, 68),
        ],
        fill=(30, 83, 55, 255),
    )
    draw.line((159, 81, 159, 366), fill=(210, 170, 100, 255), width=5)
    if pocket:
        draw.rectangle((170, 229, 221, 289), fill=(178, 179, 148, 255))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.mark.parametrize(
    "order",
    [
        "page_then_closet",
        "page_then_wishlist",
        "closet_then_page",
        "wishlist_then_page",
        "similar",
        "legacy_chat_piece",
        "retry_in_another_chat",
    ],
)
async def test_chat_photo_duplicate_matches_the_page_upload(
    api, db_session, session_maker, test_user, monkeypatch, order
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    monkeypatch.setattr(get_settings(), "ai_vision_enabled", False)
    store = ChatStore(session_maker)

    async def send(*args, **kwargs):
        ref, _created = await store.accept(*args, **kwargs)
        return ref

    monkeypatch.setattr(
        app.state, "chat_runner", SimpleNamespace(store=store, send=send), raising=False
    )
    chat = Chat(user_id=test_user.id, client_id=uuid4(), connection_kind=ConnectionKind.OWN_KEY)
    db_session.add(chat)
    await db_session.commit()

    original = transparent_jacket_photo()
    upload = ("jacket.png", original, "image/png")

    async def page_upload(photo=upload):
        return await api.post("/api/v1/items", files={"image": photo}, data={"skip_ai": "true"})

    existing = None
    if order == "legacy_chat_piece":
        from app.services.chat_photos import prepare_chat_photo

        prepared = prepare_chat_photo(original, "jacket.png")
        existing = await page_upload(("chat.jpg", prepared.data, "image/jpeg"))
    elif order.startswith("page_then") or order in ("similar", "retry_in_another_chat"):
        existing = await page_upload()
    if existing is not None:
        assert existing.status_code == 201, existing.text
    photo = (
        ("jacket.png", transparent_jacket_photo(pocket=True), "image/png")
        if order == "similar"
        else upload
    )
    chat_path = f"/api/v1/chats/{chat.client_id}"
    message = {"client_message_id": str(uuid4()), "message": "Save this photo"}
    response = await api.post(f"{chat_path}/messages", data=message, files={"photos": photo})
    assert response.status_code == 202, response.text
    if order == "retry_in_another_chat":
        for _retry in range(2):
            events = (await api.get(f"{chat_path}/events")).json()["events"]
            photo_id = events[0]["payload"]["photo_ids"][0]
            stored = await api.get(f"{chat_path}/photos/{photo_id}")
            assert stored.status_code == 200
            chat = Chat(
                user_id=test_user.id, client_id=uuid4(), connection_kind=ConnectionKind.OWN_KEY
            )
            db_session.add(chat)
            await db_session.commit()
            chat_path = f"/api/v1/chats/{chat.client_id}"
            response = await api.post(
                f"{chat_path}/messages",
                data={**message, "client_message_id": str(uuid4())},
                files={"photos": ("chat.jpg", stored.content, "image/jpeg")},
            )
            assert response.status_code == 202, response.text
    if order == "page_then_wishlist":
        retry = await api.post(
            f"{chat_path}/messages",
            data=message,
            files={"photos": ("different.png", transparent_jacket_photo(pocket=True), "image/png")},
        )
        assert retry.json() == response.json()
        events = (await api.get(f"{chat_path}/events")).json()["events"]
        assert len(events) == 1
        assert set(events[0]["payload"]) == {"text", "photo_ids"}
    turn_id = UUID(response.json()["turn_id"])
    if order == "page_then_wishlist":
        _, _, history = await store.claim(TurnRef(chat.id, turn_id), uuid4())
        assert history == [("user", message["message"])]
    photo_id = await db_session.scalar(select(ChatPhoto.id).where(ChatPhoto.turn_id == turn_id))
    kind = "wishlist_photo_create" if "wishlist" in order else "piece_photo_create"
    event = ChatEvent(
        turn_id=turn_id,
        kind=EventKind.CARD,
        payload={"card": {"version": 1, "kind": kind, "photo_id": str(photo_id)}},
    )
    db_session.add(event)
    await db_session.commit()
    tapped = await api.post(f"/api/v1/chats/cards/{event.id}/log")
    assert tapped.status_code == 200, tapped.text
    saved = tapped.json()
    if existing is not None and order != "similar":
        assert saved["status"] == "duplicate"
        assert saved["item_id"] == existing.json()["id"]
    else:
        assert saved["status"] == "created"
        if order == "similar":
            assert saved["item_id"] != existing.json()["id"]
        else:
            repeated = await page_upload()
            assert repeated.status_code == 409, repeated.text
    count = await db_session.scalar(
        select(func.count()).select_from(ClothingItem).where(ClothingItem.user_id == test_user.id)
    )
    assert count == (2 if order == "similar" else 1)


async def test_large_jpeg_matches_after_chat_preparation(api, db_session):
    from app.services.chat_photos import prepare_chat_photo

    generator = np.random.default_rng(417)
    image = Image.fromarray(generator.integers(0, 256, (1800, 2200, 3), dtype=np.uint8), "RGB")
    draw = ImageDraw.Draw(image)
    draw.rectangle((220, 170, 1350, 1100), fill=(40, 150, 210))
    draw.ellipse((1000, 400, 1950, 1600), fill=(210, 70, 90))
    source = BytesIO()
    image.save(source, format="JPEG")
    content = source.getvalue()
    response = await api.post(
        "/api/v1/items",
        files={"image": ("photo.jpg", content, "image/jpeg")},
        data={"skip_ai": "true"},
    )
    assert response.status_code == 201, response.text
    item = await db_session.get(ClothingItem, UUID(response.json()["id"]))
    assert item.image_hash == prepare_chat_photo(content, "photo.jpg").fingerprint


@pytest.mark.parametrize(
    "scenario",
    [
        "create",
        "two_taps",
        "duplicate",
        "wishlist_duplicate",
        "multiple_duplicates",
        "long_notes",
        "chat_deleted_before",
        "chat_deleted_after",
        "rollback",
        "commit_ambiguous",
        "queue",
        "queue_down",
        "wishlist:two_taps",
        "wishlist:commit_ambiguous",
        "wishlist:duplicate",
        "wishlist:wishlist_duplicate",
        "wishlist:long_notes",
    ],
)
async def test_chat_photo_creates_piece_once(
    api, db_session, session_maker, test_user, monkeypatch, scenario
):
    wishlist = scenario.startswith("wishlist:")
    scenario = scenario.removeprefix("wishlist:")
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    monkeypatch.setattr(get_settings(), "ai_vision_enabled", False)
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    turn = await db_session.get(ChatTurn, event.turn_id)
    buffer = BytesIO()
    Image.new("RGB", (30, 40), "blue").save(buffer, format="JPEG")
    photo = ChatPhoto(turn_id=turn.id, position=0, data=buffer.getvalue())
    db_session.add(photo)
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(
        session_maker,
        test_user.id,
        emit,
        chat_id=turn.chat_id,
        connection_kind=ConnectionKind.OWN_KEY,
    )
    details = {"photo_id": str(photo.id), "name": "Blue shirt"}
    if wishlist:
        details.update(
            price="89.00",
            currency="CAD",
            planned_size="M",
            source_url="https://shop.example/jacket",
        )
    if scenario == "long_notes":
        details["notes"] = "Remember this detail. " * 40 + "Check the cuffs."
    offer = tools["offer_wishlist_from_photo" if wishlist else "offer_piece_from_photo"]
    assert (await offer.run(details))["data"]["shown"]
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    if scenario == "long_notes":
        from app.api.chats import browser_event

        visible_notes = browser_event(event).payload["card"]["notes"]
        assert visible_notes == details["notes"]
    if scenario in ("duplicate", "wishlist_duplicate", "multiple_duplicates"):
        response = await api.post(
            "/api/v1/items",
            files={"image": ("blue.jpg", buffer.getvalue(), "image/jpeg")},
            data={"skip_ai": "true"},
        )
        assert response.status_code == 201
        existing_id = response.json()["id"]
        if scenario == "wishlist_duplicate":
            db_session.add(ItemPurchase(item_id=UUID(existing_id), state="considering"))
            await db_session.commit()
        if scenario == "multiple_duplicates":
            existing = await db_session.get(ClothingItem, UUID(existing_id))
            other_image = await ImageService().process_and_store(
                test_user.id, buffer.getvalue(), "other.jpg"
            )
            db_session.add(
                ClothingItem(
                    user_id=test_user.id,
                    type="shirt",
                    image_path=other_image["image_path"],
                    image_hash=existing.image_hash,
                )
            )
            await db_session.commit()
            duplicate_upload = await api.post(
                "/api/v1/items",
                files={"image": ("blue.jpg", buffer.getvalue(), "image/jpeg")},
                data={"skip_ai": "true"},
            )
            assert duplicate_upload.status_code == 409
        monkeypatch.setattr(get_settings(), "ai_vision_enabled", True)
        duplicate_pool = AsyncMock()
        monkeypatch.setattr("app.api.items.create_pool", duplicate_pool)
    user_id, chat_id = test_user.id, turn.chat_id
    if scenario == "chat_deleted_before":
        await ChatStore(session_maker).delete(user_id, chat_id)
    path = f"/api/v1/chats/cards/{event_id}/log"
    if scenario == "rollback":
        before = set(Path(get_settings().storage_path).rglob("*.jpg"))
        monkeypatch.setattr(
            "app.services.chat_piece_photo.create_uploaded_row",
            AsyncMock(side_effect=RuntimeError("save failed")),
        )
        assert (await api.post(path)).status_code == 500
        assert set(Path(get_settings().storage_path).rglob("*.jpg")) == before
        return
    if scenario == "commit_ambiguous":
        original_commit = AsyncSession.commit
        raised = False

        async def commit_then_fail(session):
            nonlocal raised
            target = any(
                isinstance(record, ChatEvent) and record.payload.get("result")
                for record in session.dirty
            )
            await original_commit(session)
            if target and not raised:
                raised = True
                raise RuntimeError("commit reply lost")

        monkeypatch.setattr(AsyncSession, "commit", commit_then_fail)
    wishlist_created = wishlist and scenario in ("two_taps", "commit_ambiguous")
    checks_enqueue = scenario in ("queue", "queue_down") or wishlist_created
    if checks_enqueue:
        monkeypatch.setattr(get_settings(), "ai_vision_enabled", True)
        redis = AsyncMock()
        redis.enqueue_job.return_value.job_id = "chat-photo-job"
        pool = AsyncMock(
            side_effect=RuntimeError("queue unavailable") if scenario == "queue_down" else None,
            return_value=redis,
        )
        monkeypatch.setattr("app.api.items.create_pool", pool)
    if scenario == "two_taps":
        response, second = await asyncio.gather(api.post(path), api.post(path))
        assert second.json() == response.json()
    else:
        response = await api.post(path)
    if scenario == "chat_deleted_before":
        assert response.status_code == 404
        return
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == (
        "wishlist_duplicate"
        if scenario == "wishlist_duplicate"
        else "duplicate"
        if scenario in ("duplicate", "multiple_duplicates")
        else "created"
    )
    if scenario in ("duplicate", "wishlist_duplicate", "multiple_duplicates"):
        if scenario != "multiple_duplicates":
            assert result["item_id"] == existing_id
        duplicate_pool.assert_not_awaited()
        store = ChatStore(session_maker)
        ref, _created = await store.accept(user_id, chat_id, uuid4(), "Continue")
        _kind, _saved, history = await store.claim(ref, uuid4())
        destination = "on the wishlist" if scenario == "wishlist_duplicate" else "in the closet"
        assert any(
            role == "assistant" and f"already {destination}" in content for role, content in history
        )
    assert (await api.post(path)).json() == result
    assert (await api.get(f"/api/v1/chats/cards/{event_id}/result")).json() == result
    db_session.expire_all()
    piece = await db_session.get(ClothingItem, UUID(result["item_id"]))
    if scenario == "long_notes":
        assert piece.notes == visible_notes
    if checks_enqueue:
        assert piece.ai_job_id == (None if scenario == "queue_down" else "chat-photo-job")
        assert pool.await_count == 1
    if wishlist:
        purchases = (await api.get("/api/v1/considering")).json()
        assert len(purchases) == int(scenario != "duplicate")
        if wishlist_created:
            (purchase,) = purchases
            assert purchase["item"]["id"] == result["item_id"]
            assert {
                field: purchase[field]
                for field in ("price", "currency", "planned_size", "source_url")
            } == {
                field: details[field]
                for field in ("price", "currency", "planned_size", "source_url")
            }
        if scenario == "two_taps":
            store = ChatStore(session_maker)
            ref, _created = await store.accept(user_id, chat_id, uuid4(), "Continue")
            _kind, _saved, history = await store.claim(ref, uuid4())
            assert details["source_url"] not in str(history)
            assert details["price"] not in str(history)
    stored_photo = Path(get_settings().storage_path) / piece.image_path
    assert stored_photo.is_file()
    if scenario == "chat_deleted_after":
        await db_session.commit()
        await ChatStore(session_maker).delete(user_id, chat_id)
        assert stored_photo.is_file()


@pytest.mark.parametrize(
    "scenario",
    [
        "extra",
        "primary",
        "primary_with_ai",
        "primary_changed",
        "primary_changed_back",
        "source_changed",
        "full",
        "rollback",
        "commit_ambiguous",
        "commit_changed",
        "chat_deleted_before",
        "chat_deleted_after",
        "piece_deleted_after",
        "archived_after_offer",
        "wishlist_after_offer",
        "job_rotate",
        "job_background_removal",
        "job_extra",
    ],
)
async def test_chat_photo_adds_to_existing_piece(
    api, db_session, session_maker, test_user, monkeypatch, scenario
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    monkeypatch.setattr(get_settings(), "ai_vision_enabled", False)
    original = BytesIO()
    Image.new("RGB", (30, 40), "red").save(original, format="JPEG")
    response = await api.post(
        "/api/v1/items",
        files={"image": ("red.jpg", original.getvalue(), "image/jpeg")},
        data={"name": "Shirt", "skip_ai": "true"},
    )
    assert response.status_code == 201
    item_id, old_path = response.json()["id"], response.json()["image_path"]
    if scenario == "source_changed":
        piece = await db_session.get(ClothingItem, UUID(item_id))
        piece.photo_redraw = {
            "original": {"image_path": old_path},
            "redrawn": {"image_path": old_path},
            "drawing_files": [old_path],
            "active_source": "photo",
            "selected": "original",
        }
        alternate = ItemImage(item_id=piece.id, image_path=old_path, position=0)
        db_session.add(alternate)
        await db_session.commit()
        alternate_id = alternate.id
    if scenario == "primary_with_ai":
        drawn = await ImageService().process_and_store(
            test_user.id, original.getvalue(), "drawn.jpg"
        )
        drawn_paths = {key: value for key, value in drawn.items() if key != "image_hash"}
        piece = await db_session.get(ClothingItem, UUID(item_id))
        piece.photo_redraw = {
            "original": {"image_path": old_path},
            "redrawn": drawn_paths,
            "files": list(drawn_paths.values()),
            "selected": "original",
        }
        await db_session.commit()
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    turn = await db_session.get(ChatTurn, event.turn_id)
    buffer = BytesIO()
    Image.new("RGB", (30, 40), "blue").save(buffer, format="JPEG")
    photo = ChatPhoto(turn_id=turn.id, position=0, data=buffer.getvalue())
    db_session.add(photo)
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(
        session_maker,
        test_user.id,
        emit,
        chat_id=turn.chat_id,
        connection_kind=ConnectionKind.OWN_KEY,
    )
    purpose = (
        "primary"
        if scenario
        in (
            "primary",
            "primary_with_ai",
            "primary_changed",
            "primary_changed_back",
            "source_changed",
            "commit_changed",
            "job_rotate",
            "job_background_removal",
        )
        else "extra"
    )
    assert (
        await tools["offer_photo_for_piece"].run(
            {"photo_id": str(photo.id), "item_id": item_id, "purpose": purpose}
        )
    )["data"]["shown"]
    event.payload = {"card": offered[0]["card"]}
    user_id, chat_id = test_user.id, turn.chat_id
    client_chat_id = (await db_session.get(Chat, chat_id)).client_id
    photo_id = photo.id
    await db_session.commit()
    if scenario in ("archived_after_offer", "wishlist_after_offer"):
        piece = await db_session.get(ClothingItem, UUID(item_id))
        if scenario == "archived_after_offer":
            piece.is_archived = True
        else:
            db_session.add(ItemPurchase(item_id=piece.id, state="considering"))
        await db_session.commit()
    if scenario in ("job_rotate", "job_background_removal", "job_extra"):
        piece = await db_session.get(ClothingItem, UUID(item_id))
        piece.status = ItemStatus.processing
        piece.processing_kind = (
            "background_removal" if scenario == "job_background_removal" else "rotate"
        )
        await db_session.commit()
    if scenario == "full":
        for _index in range(4):
            added = await api.post(
                f"/api/v1/items/{item_id}/images",
                files={"image": ("other.jpg", original.getvalue(), "image/jpeg")},
            )
            assert added.status_code == 201
    if scenario in ("primary_changed", "primary_changed_back"):
        added = await api.post(
            f"/api/v1/items/{item_id}/images",
            files={"image": ("other.jpg", original.getvalue(), "image/jpeg")},
        )
        assert added.status_code == 201
        changed = await api.post(f"/api/v1/items/{item_id}/images/{added.json()['id']}/set-primary")
        assert changed.status_code == 200
        if scenario == "primary_changed_back":
            restored = await api.post(
                f"/api/v1/items/{item_id}/images/{added.json()['id']}/set-primary"
            )
            assert restored.status_code == 200 and restored.json()["image_path"] == old_path
    if scenario == "source_changed":
        changed = await api.post(f"/api/v1/items/{item_id}/images/{alternate_id}/set-primary")
        assert changed.status_code == 200 and changed.json()["image_path"] == old_path
    if scenario == "chat_deleted_before":
        await ChatStore(session_maker).delete(user_id, chat_id)
    path = f"/api/v1/chats/cards/{event_id}/log"
    if scenario == "rollback":
        before = set(Path(get_settings().storage_path).rglob("*.jpg"))
        monkeypatch.setattr(
            "app.services.chat_piece_photo.create_additional_image",
            AsyncMock(side_effect=RuntimeError("save failed")),
        )
        assert (await api.post(path)).status_code == 500
        assert set(Path(get_settings().storage_path).rglob("*.jpg")) == before
        return
    if scenario in ("commit_ambiguous", "commit_changed"):
        original_commit = AsyncSession.commit
        raised = False

        async def commit_then_fail(session):
            nonlocal raised
            target = any(
                isinstance(record, ChatEvent) and record.payload.get("result")
                for record in session.dirty
            )
            await original_commit(session)
            if target and not raised:
                raised = True
                if scenario == "commit_changed":
                    async with session_maker() as fresh:
                        image_id = await fresh.scalar(
                            select(ItemImage.id).where(ItemImage.item_id == UUID(item_id))
                        )
                    changed = await api.post(
                        f"/api/v1/items/{item_id}/images/{image_id}/set-primary"
                    )
                    assert changed.status_code == 200
                raise RuntimeError("commit reply lost")

        monkeypatch.setattr(AsyncSession, "commit", commit_then_fail)
    first, second = await asyncio.gather(api.post(path), api.post(path))
    if scenario in (
        "primary_changed",
        "source_changed",
        "chat_deleted_before",
        "full",
        "archived_after_offer",
        "wishlist_after_offer",
        "job_rotate",
        "job_background_removal",
    ):
        assert first.status_code == (
            404 if scenario == "chat_deleted_before" else 400 if scenario == "full" else 409
        )
        assert second.status_code == first.status_code
        if scenario in (
            "archived_after_offer",
            "wishlist_after_offer",
            "job_rotate",
            "job_background_removal",
        ):
            assert (
                await db_session.scalar(
                    select(func.count()).where(ItemImage.item_id == UUID(item_id))
                )
                == 0
            )
        return
    assert first.status_code == 200, first.text
    assert second.json() == first.json()
    db_session.expire_all()
    item = await db_session.get(ClothingItem, UUID(item_id))
    if scenario == "primary_with_ai":
        assert item.photo_redraw["redrawn"] == drawn_paths
    images = (await db_session.scalars(select(ItemImage).where(ItemImage.item_id == item.id))).all()
    assert len(images) == (2 if scenario == "primary_changed_back" else 1)
    if purpose == "primary" and scenario != "commit_changed":
        assert item.image_path != old_path and any(image.image_path == old_path for image in images)
        saved_path = item.image_path
    else:
        assert item.image_path == old_path
        saved_path = images[0].image_path
    assert (Path(get_settings().storage_path) / saved_path).is_file()
    if scenario == "chat_deleted_after":
        await db_session.commit()
        await ChatStore(session_maker).delete(user_id, chat_id)
        assert (Path(get_settings().storage_path) / saved_path).is_file()
    if scenario == "piece_deleted_after":
        await db_session.commit()
        assert (await api.delete(f"/api/v1/items/{item_id}")).status_code == 204
        monkeypatch.setattr(
            app.state, "chat_runner", SimpleNamespace(store=ChatStore(session_maker)), raising=False
        )
        assert (
            await api.get(f"/api/v1/chats/{client_chat_id}/photos/{photo_id}")
        ).status_code == 200


@pytest.mark.parametrize("first_purpose", ["extra", "primary"])
async def test_chat_photo_cards_for_one_piece_work_in_either_order(
    api, db_session, session_maker, test_user, monkeypatch, first_purpose
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    monkeypatch.setattr(get_settings(), "ai_vision_enabled", False)
    image = BytesIO()
    Image.new("RGB", (30, 40), "red").save(image, format="JPEG")
    response = await api.post(
        "/api/v1/items",
        files={"image": ("red.jpg", image.getvalue(), "image/jpeg")},
        data={"name": "Shirt", "skip_ai": "true"},
    )
    item_id = response.json()["id"]
    first_id = await log_card(db_session, test_user, "wear", [])
    second_id = await log_card(db_session, test_user, "wear", [])
    first_event = await db_session.get(ChatEvent, first_id)
    second_event = await db_session.get(ChatEvent, second_id)
    turn = await db_session.get(ChatTurn, first_event.turn_id)
    second_event.turn_id = turn.id
    photos = [
        ChatPhoto(turn_id=turn.id, position=position, data=image.getvalue())
        for position in range(2)
    ]
    db_session.add_all(photos)
    await db_session.commit()
    cards = []

    async def emit(payload, state):
        cards.append(payload["card"])

    tools = bind_tools(
        session_maker,
        test_user.id,
        emit,
        chat_id=turn.chat_id,
        connection_kind=ConnectionKind.OWN_KEY,
    )
    for photo, purpose in zip(photos, ("extra", "primary"), strict=True):
        result = await tools["offer_photo_for_piece"].run(
            {"photo_id": str(photo.id), "item_id": item_id, "purpose": purpose}
        )
        assert result["data"]["shown"]
        assert cards[-1]["piece_image_url"] not in json.dumps(result)
    repeated = await tools["offer_photo_for_piece"].run(
        {"photo_id": str(photos[0].id), "item_id": item_id, "purpose": "primary"}
    )
    assert repeated["reason"] == "already_answered"
    first_event.payload, second_event.payload = {"card": cards[0]}, {"card": cards[1]}
    await db_session.commit()
    ordered = (first_id, second_id) if first_purpose == "extra" else (second_id, first_id)
    for event_id in ordered:
        response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
        assert response.status_code == 200, response.text
    assert (
        await db_session.scalar(select(func.count()).where(ItemImage.item_id == UUID(item_id))) == 2
    )


@pytest.mark.parametrize(
    "scenario, reason, calls",
    [
        ("two_taps", None, 1),
        ("logged", "logged", 0),
        ("logged_during", "logged", 1),
        ("other_day_during", None, 1),
        ("two_runs", None, 1),
        ("stale_running", "interrupted", 0),
        ("full", "full", 0),
        ("planned", None, 1),
        ("planned_fallback", "nothing_found", 1),
        ("failed", "failed", 1),
        ("unrelated_refusal", "failed", 1),
        ("restart", "interrupted", 1),
        ("replaced", "options_changed", 0),
        ("restored", "options_changed", 0),
        ("same_pieces", "nothing_found", 1),
        ("effort_refused", None, 2),
    ],
)
async def test_day_suggestions_card_keeps_the_day_consistent(
    scenario,
    reason,
    calls,
    api,
    db_session,
    session_maker,
    test_user,
    http_ai,
    forecast,
    monkeypatch,
):
    from app.services.chat_day_suggestions import (
        KIND,
        SETTLEMENT_GRACE,
        DaySuggestionsRunner,
        day_suggestions_timeout,
    )
    from app.services.chat_paid_card import interrupt_paid_cards
    from app.services.recommendation_service import RecommendationService

    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    monkeypatch.setattr(get_settings(), "ai_reasoning_effort", "low")
    runner = DaySuggestionsRunner(session_maker)
    monkeypatch.setattr(app.state, "day_suggestions_runner", runner, raising=False)
    day = get_user_today(test_user)
    held = scenario in ("two_taps", "restart", "logged_during", "other_day_during", "two_runs")
    forecast(RecommendationService(db_session), day)
    suggestions = SuggestionService(db_session)
    if scenario in ("same_pieces", "restored", "planned_fallback"):
        http_ai["count"] = 1
        (first,) = await RecommendationService(db_session).day_options(test_user, day, "casual")
        old = await db_session.get(OutfitSuggestion, first.suggestion_id)
        if scenario == "planned_fallback":
            await suggestions.plan(
                test_user, await db_session.get(Outfit, old.outfit_id), day, old.proposed_items
            )
            suggestions.mark_skipped([old])
            old = None
            http_ai["count"] = 3
    else:
        old = None if scenario == "full" else await seed_day_option(db_session, test_user, day)
    await db_session.commit()
    cards = []

    async def emit(event, _state):
        cards.append(event["card"])

    arguments = {"day": day.isoformat(), "mode": "more" if scenario == "full" else "new"}
    offer = bind_tools(session_maker, test_user.id, emit)["offer_day_suggestions"]
    assert (await offer.run(arguments))["data"]["shown"]
    assert (await offer.run({**arguments, "mode": "more"}))["reason"] == "already_answered"
    (card,) = cards
    assert card["replace_count"] == (0 if old is None else 1)
    event_id = await log_card(db_session, test_user, KIND, [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": card}
    if scenario == "stale_running":
        event.payload = {
            **event.payload,
            "result": {
                "kind": KIND,
                "status": "running",
                "may_have_paid": True,
                "started_at": (
                    datetime.now(UTC)
                    - SETTLEMENT_GRACE
                    - timedelta(seconds=day_suggestions_timeout() + 1)
                ).isoformat(),
            },
        }
    second_path = None
    if scenario == "two_runs":
        second_id = await log_card(db_session, test_user, KIND, [])
        second = await db_session.get(ChatEvent, second_id)
        second.payload = {"card": card}
        second_path = f"/api/v1/chats/cards/{second_id}"
    outfit_id = None
    status_after_wear = None
    if scenario in ("logged_during", "other_day_during"):
        pieces = await db_session.scalars(
            select(ClothingItem.id).where(
                ClothingItem.user_id == test_user.id, ClothingItem.type.in_(["shirt", "pants"])
            )
        )
        outfit = Outfit(
            user_id=test_user.id,
            occasion="casual",
            items=[
                OutfitItem(item_id=item_id, position=position)
                for position, item_id in enumerate(pieces)
            ],
        )
        db_session.add(outfit)
        await db_session.flush()
        outfit_id = outfit.id
    plan_id = None
    if scenario == "full":
        for _slot in range(3):
            await seed_day_option(db_session, test_user, day)
    if scenario == "logged":
        db_session.add(OutfitWear(user_id=test_user.id, outfit_id=old.outfit_id, local_date=day))
    if scenario == "planned":
        plan = await suggestions.record(
            test_user, [], "manual", day, None, "casual", None, None, identity_key=None
        )
        plan_id = plan.id
    if scenario == "replaced":
        suggestions.mark_skipped([old])
        old = await seed_day_option(db_session, test_user, day)
    if scenario == "restored":
        await suggestions.dismiss(test_user, old.id, never=False, comment=None)
        await db_session.commit()
        await suggestions.undo_dismiss(test_user, old.id)
        await db_session.commit()
        await suggestions.mark_viewed(test_user.id, [old.id])
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event_id}"
    entered, release = asyncio.Event(), asyncio.Event()
    http_ai["prompts"].clear()

    async def provider(url, body):
        if held:
            entered.set()
            await release.wait()
        if scenario == "failed":
            return httpx.Response(502, request=httpx.Request("POST", url), text="provider failed")
        if scenario == "unrelated_refusal":
            return httpx.Response(
                400,
                request=httpx.Request("POST", url),
                json={
                    "error": {"message": "Unsupported parameter: temperature with reasoning_effort"}
                },
            )
        if scenario == "effort_refused" and "reasoning_effort" in body:
            return httpx.Response(
                400,
                request=httpx.Request("POST", url),
                json={"error": {"param": "reasoning_effort", "message": "Unsupported parameter"}},
            )

    http_ai["before_response"] = provider
    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        try:
            posted = await api.post(f"{path}/log")
            assert posted.status_code == 200, posted.text
            assert posted.json()["status"] == (
                "failed" if scenario == "stale_running" else "running"
            )
            job = runner.tasks.get(event_id)
            if held:
                await entered.wait()
                assert (await api.post(f"{path}/log")).json() == posted.json()
                if scenario == "restart":
                    async with session_maker.begin() as db:
                        await interrupt_paid_cards(db, KIND)
                    assert (await api.get(f"{path}/result")).json()["reason"] == "interrupted"
                if outfit_id is not None:
                    wear_day = day - timedelta(days=scenario == "other_day_during")
                    worn = await api.post(
                        f"/api/v1/outfits/{outfit_id}/wore", json={"date": wear_day.isoformat()}
                    )
                    assert worn.status_code == 200 and worn.json()["wear_id"], worn.text
                    async with session_maker() as db:
                        status_after_wear = await db.scalar(
                            select(OutfitSuggestion.status).where(OutfitSuggestion.id == old.id)
                        )
                if second_path is not None:
                    assert (await api.post(f"{second_path}/log")).json()["status"] == "running"
                    second_job = runner.tasks.get(second_id)
                    if second_job is not None:
                        await second_job
                    refused = (await api.get(f"{second_path}/result")).json()
                    assert refused["reason"] == "busy" and not refused["may_have_paid"]
                release.set()
            if job is not None:
                await job
        finally:
            await runner.close()
    result = (await api.get(f"{path}/result")).json()
    assert (await api.post(f"{path}/log")).json() == result
    assert len(http_ai["prompts"]) == calls
    assert result.get("reason") == reason, result
    assert result["may_have_paid"] is bool(calls or scenario == "stale_running")
    if old is not None:
        await db_session.refresh(old)
        expected_status = "skipped" if reason is None else status_after_wear
        assert old.status == (
            expected_status or ("viewed" if scenario == "restored" else "suggested")
        )
    if plan_id is not None:
        assert (
            await db_session.get(OutfitSuggestion, plan_id, populate_existing=True)
        ).status == "suggested"
    listed = (await api.get("/api/v1/suggestions", params={"date": day.isoformat()})).json()
    if reason is None:
        assert result["status"] == "ready" and result["suggestion_ids"]
        assert set(result["suggestion_ids"]) == {
            row["id"] for row in listed if row["origin"] == "on_demand"
        }
    else:
        assert result["status"] == "failed" and not any(
            row["origin"] == "on_demand"
            for row in listed
            if scenario not in ("same_pieces", "restored")
        )


@pytest.mark.parametrize(
    "scenario, expected, reason, paid",
    [
        ("two_taps", "ready", None, True),
        ("wish", "ready", None, True),
        ("newer_picture", "failed", "failed", False),
        ("cached", "ready", None, False),
        ("pieces_changed", "failed", "pieces_changed", False),
        ("screen_race", "failed", "already_drawing", False),
        ("shutdown", "failed", "interrupted", False),
        ("capacity", "failed", "too_many", False),
        ("rate_limit", "failed", "too_many", False),
        ("merge", "failed", "failed", True),
        ("cancel", "failed", "interrupted", True),
        ("restart", "failed", "interrupted", True),
        ("chat_deleted", "ready", None, True),
        ("try", "ready", None, True),
        ("try_reopened", "ready", None, True),
        ("try_moved", "ready", None, True),
        ("cached_try_moved", "ready", None, False),
        ("small_pieces", "ready", None, True),
        ("cold_face", "ready", None, True),
        ("expired", "ready", None, True),
        ("refused", "failed", "refused", True),
    ],
)
async def test_picture_card_draws_once_and_reports_the_actual_outcome(
    scenario,
    expected,
    reason,
    paid,
    api,
    auth_headers,
    db_session,
    session_maker,
    test_user,
    preview_setup,
    provider,
    monkeypatch,
):
    from app.services.chat_picture import PictureRunner, interrupt_pictures
    from app.services.outfit_repoint import delete_merged_outfits, repoint_outfits
    from app.services.preview_service import CLAIM_LIFETIME, PreviewService, interrupt_previews
    from tests.test_image_undo_replace import _make_item

    user_id, outfit_id = test_user.id, preview_setup["outfit"]
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    runner = PictureRunner(session_maker)
    monkeypatch.setattr(app.state, "picture_runner", runner, raising=False)
    layered = scenario in ("merge", "cancel")
    if layered:
        await configure_layers(
            db_session, preview_setup, [("t-shirt", "base"), ("jacket", "outer")]
        )
    await upload(api, auth_headers)
    outfit = await db_session.get(Outfit, outfit_id)
    if scenario not in ("try", "try_reopened", "try_moved", "cached_try_moved"):
        outfit.identity_key = await SuggestionService(db_session).identity_key_for_items(
            user_id, preview_setup["items"], outfit_id
        )
        outfit.saved_at = datetime.now(UTC)
        await db_session.commit()
    preview_url = preview_setup["url"]
    if scenario == "rate_limit":
        from app.utils.rate_limit import rate_limit_by_user

        for _attempt in range(5):
            await rate_limit_by_user(user_id, "outfit_preview", max_requests=5, window_seconds=60)
    if scenario in ("wish", "cached", "newer_picture"):
        first = await api.post(preview_url)
        assert first.status_code == 200, first.text
        before = first.json()["image_url"]
    emitted = []

    async def emit(event, _state):
        emitted.append(event["card"])

    tools = bind_tools(session_maker, user_id, emit)
    arguments = {"piece_ids": [str(item_id) for item_id in preview_setup["items"]]}
    if scenario == "small_pieces":
        socks = await _make_item(db_session, test_user)
        socks.type = "socks"
        db_session.add(
            OutfitItem(outfit_id=outfit_id, item_id=socks.id, position=len(arguments["piece_ids"]))
        )
        await db_session.commit()
    if scenario in ("try_reopened", "cached_try_moved"):
        tried = await api.post("/api/v1/outfits/try", json={"items": arguments["piece_ids"]})
        assert tried.status_code == 200
        if scenario == "cached_try_moved":
            tried_id = tried.json()["outfit"]["id"]
            first = await api.post(f"/api/v1/outfits/{tried_id}/preview")
            assert first.status_code == 200
            before = first.json()["image_url"]
    wish = "Keep the jacket open. " * 22 if scenario in ("wish", "newer_picture") else None
    if wish:
        arguments["wish"] = f"  {wish.strip()}  "
    offered = await tools["offer_picture"].run(arguments)
    assert offered["data"]["shown"] and len(emitted) == 1, offered
    assert "/photos/" not in str(offered)
    if scenario == "small_pieces":
        assert emitted[0]["small_pieces_differ"] is True
        assert set(offered["data"]["piece_ids"]) == {*arguments["piece_ids"], str(socks.id)}
    if scenario == "try_reopened":
        assert (
            await api.post("/api/v1/outfits/try", json={"items": arguments["piece_ids"]})
        ).status_code == 200
    if wish:
        assert emitted[0]["wish"] == wish.strip()
        old_offering = await tools["offer_picture"].run(arguments)
        assert old_offering["reason"] == "already_answered"
    event_id = await log_card(db_session, test_user, "picture", preview_setup["items"])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": emitted[0]}
    chat_id = (await db_session.get(ChatTurn, event.turn_id)).chat_id
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event_id}"
    if scenario == "cached_try_moved":
        from app.api.chats import browser_event
        from app.services.outfit_service import OutfitService

        assert "cached_image_path" not in browser_event(event).payload["card"]
        store = ChatStore(session_maker)
        ref, _ = await store.accept(user_id, chat_id, uuid4(), "Keep the photo")
        _, _, history = await store.claim(ref, uuid4())
        assert "/previews/" not in str(history)
        tried_outfit = await db_session.get(Outfit, UUID(tried_id))
        survivor = await db_session.get(Outfit, outfit_id)
        survivor.saved_at = datetime.now(UTC)
        await OutfitService(db_session)._fold_try(survivor, tried_outfit)
        await db_session.commit()
    warmed = False
    if scenario == "cold_face":
        warm_face = PreviewService.warm_face

        async def warm(service, person):
            nonlocal warmed
            async with session_maker.begin() as separate:
                await separate.execute(
                    select(ChatEvent.id)
                    .where(ChatEvent.id == event_id)
                    .with_for_update(nowait=True)
                )
            await warm_face(service, person)
            warmed = True

        monkeypatch.setattr(PreviewService, "warm_face", warm)
    if scenario == "shutdown":
        await runner.close()
    if scenario == "newer_picture":
        assert (await api.post(preview_url + "?regenerate=true")).status_code == 200
    if scenario == "pieces_changed":
        await db_session.execute(
            text("DELETE FROM outfit_items WHERE outfit_id=:outfit AND item_id=:item"),
            {"outfit": outfit_id, "item": preview_setup["items"][0]},
        )
        await db_session.commit()
    entered, release, full = asyncio.Event(), asyncio.Event(), asyncio.Event()
    picture = provider.return_value

    async def draw(*_args, **_kwargs):
        entered.set()
        if provider.await_count - calls == 4:
            full.set()
        await release.wait()
        return {"promptFeedback": {"blockReason": "SAFETY"}} if scenario == "refused" else picture

    provider.side_effect = draw
    calls = provider.await_count
    screen = None
    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        try:
            if scenario == "capacity":
                for _slot in range(4):
                    other = Outfit(
                        user_id=user_id,
                        occasion="casual",
                        items=[
                            OutfitItem(item_id=item_id, position=position)
                            for position, item_id in enumerate(preview_setup["items"])
                        ],
                    )
                    db_session.add(other)
                    await db_session.commit()
                    other_event_id = await log_card(
                        db_session, test_user, "picture", preview_setup["items"]
                    )
                    other_event = await db_session.get(ChatEvent, other_event_id)
                    other_event.payload = {"card": {**emitted[0], "outfit_id": str(other.id)}}
                    await db_session.commit()
                    other_path = f"/api/v1/chats/cards/{other_event_id}/log"
                    assert (await api.post(other_path)).json()["status"] == "running"
                await full.wait()
            if scenario == "screen_race":
                screen = asyncio.create_task(api.post(preview_url))
                await entered.wait()
            if scenario in ("cached", "cached_try_moved"):
                completed = (await api.get(f"{path}/result")).json()
                assert completed.get("image_url") == before, completed
            elif scenario == "two_taps":
                first_tap, second_tap = await asyncio.gather(
                    api.post(f"{path}/log"), api.post(f"{path}/log")
                )
                assert first_tap.status_code == second_tap.status_code == 200
                completed = first_tap.json()
                assert second_tap.json() == completed
            else:
                tapped = await api.post(f"{path}/log")
                assert tapped.status_code == 200, tapped.text
                completed = tapped.json()
            if completed["status"] == "running":
                await entered.wait()
                request_id = UUID(completed["request_id"])
                task = runner.tasks[event_id]
                if scenario == "two_taps":
                    assert (await api.post(f"{path}/log")).json() == completed
                    assert (await api.get(f"{path}/result")).json() == completed
                if scenario == "chat_deleted":
                    await ChatStore(session_maker).delete(user_id, chat_id)
                if scenario == "cold_face":
                    assert warmed
                if scenario == "expired":
                    request = await db_session.get(PreviewRequest, (request_id, user_id))
                    request.started_at = datetime.now(UTC) - CLAIM_LIFETIME - timedelta(seconds=1)
                    await db_session.commit()
                    result = (await api.get(f"{path}/result")).json()
                    assert (result["status"], result.get("reason"), result["may_have_paid"]) == (
                        "failed",
                        "interrupted",
                        True,
                    )
                if scenario == "merge":
                    survivor = Outfit(user_id=user_id, occasion="casual")
                    db_session.add(survivor)
                    await db_session.flush()
                    db_session.add_all(
                        [
                            OutfitIdMap(
                                old_outfit_id=outfit_id, new_outfit_id=survivor.id, user_id=user_id
                            ),
                            OutfitPreview(
                                outfit_id=survivor.id,
                                user_id=user_id,
                                paths={"image_path": "existing.jpg"},
                            ),
                        ]
                    )
                    await repoint_outfits(db_session, user_id, {outfit_id: survivor.id})
                    await delete_merged_outfits(db_session, user_id, [outfit_id])
                    await db_session.commit()
                if scenario == "restart":
                    await interrupt_previews(session_maker)
                    async with session_maker.begin() as db:
                        await interrupt_pictures(db)
                if scenario in ("cancel", "restart"):
                    await runner.close()
                release.set()
                await asyncio.gather(task, return_exceptions=True)
                row = await db_session.get(
                    PreviewRequest, (request_id, user_id), populate_existing=True
                )
                assert row.status == ("refused" if reason == "refused" else expected)
                if scenario == "try_moved":
                    from app.services.outfit_service import OutfitService

                    tried = await db_session.get(Outfit, row.outfit_id)
                    survivor = await db_session.get(Outfit, outfit_id)
                    survivor.saved_at = datetime.now(UTC)
                    await OutfitService(db_session)._fold_try(survivor, tried)
                    await db_session.execute(
                        text("DELETE FROM preview_requests WHERE id = :request_id"),
                        {"request_id": request_id},
                    )
                    await db_session.commit()
            if scenario == "chat_deleted":
                assert (await api.get(f"{path}/result")).status_code == 404
                assert (await api.get(preview_url)).json()["image_url"]
            else:
                result = (await api.get(f"{path}/result")).json()
                assert result["status"] == expected, result
                assert result.get("reason") == reason
                assert result["may_have_paid"] is paid
                if expected == "ready":
                    assert result["image_url"]
                    if scenario == "wish":
                        assert result["image_url"] != before
                        assert not list(
                            await db_session.scalars(
                                select(PreviewFeedback).where(PreviewFeedback.user_id == user_id)
                            )
                        )
                        await db_session.commit()
                        store = ChatStore(session_maker)
                        ref, _ = await store.accept(user_id, chat_id, uuid4(), "Keep the photo")
                        _, _, history = await store.claim(ref, uuid4())
                        answer = next(message for role, message in history if role == "assistant")
                        assert wish.strip() in answer and "'outcome': 'ready'" in answer
                        assert all(str(item_id) in answer for item_id in preview_setup["items"])
                        assert "/photos/" not in answer and "may_have_paid" not in answer
                    if scenario in ("try", "try_reopened"):
                        assert result["keep_days"] == 7
                    if scenario in ("try_moved", "cached_try_moved"):
                        assert result["outfit_id"] == str(outfit_id)
                        assert "image_path" not in result
                    if scenario == "two_taps":
                        assert (await api.post(f"{path}/log")).json() == result
                        assert (await api.post(preview_url + "?regenerate=true")).status_code == 200
                        assert (await api.get(f"{path}/result")).json()["status"] == "redrawn"
                        assert (await api.delete(preview_url)).status_code == 204
                        assert (await api.get(f"{path}/result")).json()["status"] == "deleted"
            if screen:
                release.set()
                assert (await screen).status_code == 200
        finally:
            release.set()
            await runner.close()
    assert provider.await_count - calls == (
        0
        if scenario
        in (
            "cached",
            "cached_try_moved",
            "pieces_changed",
            "newer_picture",
            "shutdown",
            "rate_limit",
        )
        else 4
        if scenario == "capacity"
        else 2
        if scenario == "two_taps"
        else 1
    )


@pytest.mark.parametrize("failure", [None, RuntimeError, AddressNotAllowed])
@pytest.mark.parametrize("deleted_during", [False, True])
async def test_inspiration_card_charges_once_and_keeps_its_photo(
    api, db_session, session_maker, test_user, inspiration, monkeypatch, failure, deleted_during
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    monkeypatch.setattr(get_settings(), "ai_timeout", 3600)
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    turn = await db_session.get(ChatTurn, event.turn_id)
    user_id, chat_id = test_user.id, turn.chat_id
    buffer = BytesIO()
    Image.new("RGB", (30, 40), "blue").save(buffer, format="PNG")
    photo = ChatPhoto(turn_id=turn.id, position=0, data=buffer.getvalue())
    db_session.add(photo)
    await db_session.flush()
    event.payload = {"card": {"version": 1, "kind": "inspiration_add", "photo_id": str(photo.id)}}
    await db_session.commit()
    called, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def vision(self, messages, task_name):
        calls.append(task_name)
        called.set()
        await release.wait()
        if failure:
            raise failure("Unavailable")
        return json.dumps({"slots": [slot()], "allowed_item_ids": []})

    monkeypatch.setattr(AIService, "call_vision_once", vision)
    path = f"/api/v1/chats/cards/{event_id}"
    first = asyncio.create_task(api.post(f"{path}/log"))
    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        await called.wait()
        if deleted_during:
            await db_session.commit()
            await ChatStore(session_maker).delete(user_id, chat_id)
        else:
            second = await api.post(f"{path}/log")
        release.set()
        completed = await first
    if not deleted_during:
        assert second.status_code == 200
        assert second.json()["status"] == "running"
        assert datetime.fromisoformat(second.json()["deadline_at"]) > (
            datetime.fromisoformat(second.json()["started_at"]) + timedelta(seconds=3600)
        )
    assert completed.status_code == 200
    assert completed.json()["status"] == ("failed" if failure else "saved")
    if failure:
        assert completed.json()["error_status"] == (503 if failure is AddressNotAllowed else 502)
    if not deleted_during:
        assert (await api.post(f"{path}/log")).json() == completed.json()
        assert (await api.get(f"{path}/result")).json() == completed.json()
    assert len(calls) == 1
    if not failure:
        import_id = UUID(completed.json()["import_id"])
        db_session.expire_all()
        look = await db_session.get(InspirationImport, import_id)
        image_path = inspiration.path / look.image_path
        assert image_path.is_file()
        await db_session.commit()
        if not deleted_during:
            await ChatStore(session_maker).delete(user_id, chat_id)
        assert image_path.is_file()
        assert (await api.get(f"/api/v1/inspiration/{import_id}/image")).status_code == 200


@pytest.mark.parametrize("failure", ["deadline", "after_success"])
async def test_inspiration_save_survives_timeout_at_commit(
    api, db_session, test_user, inspiration, monkeypatch, failure
):
    from app.services import chat_inspiration

    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    buffer = BytesIO()
    Image.new("RGB", (30, 40), "blue").save(buffer, format="PNG")
    photo = ChatPhoto(turn_id=event.turn_id, position=0, data=buffer.getvalue())
    db_session.add(photo)
    await db_session.flush()
    event.payload = {"card": {"version": 1, "kind": "inspiration_add", "photo_id": str(photo.id)}}
    await db_session.commit()
    monkeypatch.setattr(
        AIService,
        "call_vision_once",
        AsyncMock(return_value=json.dumps({"slots": [slot()], "allowed_item_ids": []})),
    )
    committed, release = asyncio.Event(), asyncio.Event()

    class SteppedTimeout:
        armed = True
        expired = False

        async def __aenter__(self):
            self.task = asyncio.current_task()
            return self

        async def __aexit__(self, error_type, error, traceback):
            if self.expired and error_type is asyncio.CancelledError:
                raise TimeoutError from None

        def reschedule(self, when):
            self.armed = when is not None

        def expire(self):
            if self.armed:
                self.expired = True
                self.task.cancel()

    timer = SteppedTimeout()
    original_create = InspirationService.create

    async def controlled_create(service, *args, **kwargs):
        if failure == "deadline":
            commit = service.db.commit

            async def delayed_commit():
                await commit()
                committed.set()
                await release.wait()

            monkeypatch.setattr(service.db, "commit", delayed_commit)
        result = await original_create(service, *args, **kwargs)
        if failure == "after_success":
            raise RuntimeError("failure after save")
        return result

    monkeypatch.setattr(InspirationService, "create", controlled_create)
    if failure == "deadline":
        monkeypatch.setattr(chat_inspiration.asyncio, "timeout_at", lambda _deadline: timer)
    path = f"/api/v1/chats/cards/{event_id}"
    task = asyncio.create_task(api.post(f"{path}/log"))
    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        if failure == "deadline":
            await committed.wait()
            timer.expire()
            release.set()
        completed = await task
    assert completed.status_code == 200
    result = completed.json()
    assert result["status"] == "saved"
    assert (await api.get(f"{path}/result")).json()["status"] == "saved"
    look = await db_session.get(
        InspirationImport, UUID(result["import_id"]), populate_existing=True
    )
    assert look is not None and (inspiration.path / look.image_path).is_file()


async def test_inspiration_delete_rejects_a_newer_equal_look_and_keeps_chat_photo(
    api, db_session, session_maker, test_user, inspiration, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    uploaded = await inspiration.upload()
    assert uploaded.status_code == 201
    import_id = UUID(uploaded.json()["id"])
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    photo = ChatPhoto(turn_id=event.turn_id, position=0, data=b"chat photo")
    db_session.add(photo)
    await db_session.commit()
    photo_id = photo.id
    offered = []

    async def emit(card, _):
        offered.append(card["card"])

    tools = bind_tools(session_maker, test_user.id, emit, connection_kind=ConnectionKind.HARBORWALL)
    assert (await tools["offer_inspiration_delete"].run({"import_id": str(import_id)}))["data"][
        "shown"
    ]
    assert offered[0]["kept_outfit"] is True
    event.payload = {"card": offered[0]}
    await db_session.commit()
    await db_session.execute(
        text("UPDATE inspiration_imports SET payload = payload WHERE id = :look_id"),
        {"look_id": import_id},
    )
    await db_session.commit()
    assert (await api.post(f"/api/v1/chats/cards/{event_id}/log")).status_code == 409
    tools = bind_tools(session_maker, test_user.id, emit, connection_kind=ConnectionKind.HARBORWALL)
    await tools["offer_inspiration_delete"].run({"import_id": str(import_id)})
    event.payload = {"card": offered[-1]}
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event_id}"
    deleted = await api.post(f"{path}/log")
    assert deleted.status_code == 200
    assert deleted.json()["kept_outfit"] is True
    assert (await api.post(f"{path}/log")).json() == deleted.json()
    db_session.expire_all()
    assert await db_session.get(InspirationImport, import_id) is None
    assert (await db_session.get(ChatPhoto, photo_id)).data == b"chat photo"


async def test_large_inspiration_delete_card(
    api, db_session, session_maker, test_user, monkeypatch
):
    from app.services.chat_runner import event_size
    from app.services.chat_store import MAX_EVENT_BYTES

    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    slots = [
        {
            "type": "shirt",
            "color": "衣" * 50,
            "fit": "衣" * 50,
            "pattern": "衣" * 50,
            "item_id": str(uuid4()),
            "match_strength": 0.5,
            "no_match": False,
        }
        for _ in range(20)
    ]
    items = [
        {"id": entry["item_id"], "name": "衣" * 200, "image_path": f"items/{entry['item_id']}.jpg"}
        for entry in slots
    ]
    look = InspirationImport(
        user_id=test_user.id, payload={"slots": slots, "items": items, "extra": "衣" * 500}
    )
    db_session.add(look)
    await db_session.commit()
    offered = []

    async def emit(event, _):
        offered.append(event)

    tools = bind_tools(session_maker, test_user.id, emit, connection_kind=ConnectionKind.HARBORWALL)
    assert (await tools["offer_inspiration_delete"].run({"import_id": str(look.id)}))["data"][
        "shown"
    ]
    card = offered[0]["card"]
    assert event_size({"card": card}) <= MAX_EVENT_BYTES
    assert len(card["look"]["slots"]) == len(card["look"]["items"]) == 20
    assert "extra" not in card["look"]
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": {**card, "look_hash": "wrong"}}
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event_id}/log"
    assert (await api.post(path)).status_code == 409
    event.payload = {"card": card}
    await db_session.commit()
    assert (await api.post(path)).status_code == 200
    assert await db_session.get(InspirationImport, look.id, populate_existing=True) is None


async def test_legacy_inspiration_delete_refuses_after_wear_undo(
    api, db_session, session_maker, test_user, closet, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    outfit = await make_outfit(
        db_session,
        test_user,
        closet,
        ["shirt", "jeans"],
        ai_raw_response={"inspiration": {"items": [], "slots": []}},
    )
    outfit_id = outfit.id
    await wear(api, outfit, get_user_today(test_user))
    offered = []

    async def emit(card, _):
        offered.append(card["card"])

    tools = bind_tools(session_maker, test_user.id, emit, connection_kind=ConnectionKind.HARBORWALL)
    assert (await tools["offer_inspiration_delete"].run({"import_id": str(outfit_id)}))["data"][
        "shown"
    ]
    assert offered[0]["kept_outfit"] is True
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]}
    await db_session.commit()
    await undo_wear(api, outfit_id)
    assert (await api.post(f"/api/v1/chats/cards/{event_id}/log")).status_code == 409
    assert await db_session.get(Outfit, outfit_id, populate_existing=True) is not None


@pytest.mark.parametrize("outcome", ["keep", "wear_more", "sell", "donate"])
@pytest.mark.parametrize("via_screen", [False, True])
async def test_clear_out_card_answer_once_and_undo(
    api, db_session, test_user, closet, monkeypatch, outcome, via_screen
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    item_id = closet["shirt"].id
    event_id = await log_card(db_session, test_user, "clear_out", [item_id])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {
        "card": {
            "version": 1,
            "kind": "clear_out",
            "item_id": str(item_id),
            "outcome": outcome,
            "reason": None,
            "old_answer": None,
        }
    }
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event_id}"
    first, second = await asyncio.gather(api.post(f"{path}/log"), api.post(f"{path}/log"))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == (await api.get(f"{path}/result")).json()
    db_session.expire_all()
    assert (await db_session.get(ItemReview, item_id)).outcome == outcome
    if via_screen:
        assert (await api.delete(f"/api/v1/clear-out/{item_id}")).status_code == 204
        undone = await api.get(f"{path}/result")
    else:
        undone = await api.post(f"{path}/undo")
    assert undone.status_code == 200
    assert undone.json()["undone"] is True
    if not via_screen:
        assert (await api.post(f"{path}/undo")).json() == undone.json()
    db_session.expire_all()
    assert await db_session.get(ItemReview, item_id) is None
    assert not (await db_session.get(ClothingItem, item_id)).is_archived


@pytest.mark.parametrize(
    ("change_before_tap", "same_answer"), [(True, False), (False, False), (True, True)]
)
async def test_clear_out_card_preserves_a_newer_screen_answer(
    api, db_session, session_maker, test_user, closet, monkeypatch, change_before_tap, same_answer
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    item_id = closet["shirt"].id
    if same_answer:
        assert (
            await api.put(f"/api/v1/clear-out/{item_id}", json={"outcome": "keep"})
        ).status_code == 200
        offered = []

        async def emit(payload, state):
            offered.append(payload)

        paths = []
        for outcome in ("sell", "keep"):
            tools = bind_tools(session_maker, test_user.id, emit)
            assert (
                await tools["offer_clear_out"].run({"item_id": str(item_id), "outcome": outcome})
            )["data"]["shown"]
            event_id = await log_card(db_session, test_user, "wear", [])
            event = await db_session.get(ChatEvent, event_id)
            event.payload = {"card": offered[-1]["card"]}
            await db_session.commit()
            paths.append(f"/api/v1/chats/cards/{event_id}/log")
        old_card = offered[0]["card"]
        legacy_answer = {
            key: value for key, value in old_card["old_answer"].items() if key != "answered_at"
        }
        legacy_id = await log_card(db_session, test_user, "wear", [])
        legacy_event = await db_session.get(ChatEvent, legacy_id)
        legacy_event.payload = {"card": {**old_card, "old_answer": legacy_answer}}
        await db_session.commit()
        assert (await api.post(f"/api/v1/chats/cards/{legacy_id}/log")).status_code == 409
        assert (await api.post(paths[1])).status_code == 200
        assert (await api.post(paths[0])).status_code == 409
        db_session.expire_all()
        assert (await db_session.get(ItemReview, item_id)).outcome == "keep"
        assert not (await db_session.get(ClothingItem, item_id)).is_archived
        return
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {
        "card": {
            "version": 1,
            "kind": "clear_out",
            "item_id": str(item_id),
            "outcome": "keep",
            "reason": None,
            "old_answer": None,
        }
    }
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event_id}"
    if not change_before_tap:
        assert (await api.post(f"{path}/log")).status_code == 200
    assert (
        await api.put(f"/api/v1/clear-out/{item_id}", json={"outcome": "sell"})
    ).status_code == 200
    if change_before_tap:
        assert (await api.post(f"{path}/log")).status_code == 409
    else:
        assert (await api.get(f"{path}/result")).json()["changed"] is True
        assert (await api.post(f"{path}/undo")).status_code == 409
    db_session.expire_all()
    assert (await db_session.get(ItemReview, item_id)).outcome == "sell"


async def test_screen_undo_preserves_a_newer_chat_answer(
    api, db_session, session_maker, test_user, closet, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    item_id = closet["shirt"].id
    screen_answer = await api.put(f"/api/v1/clear-out/{item_id}", json={"outcome": "keep"})
    assert screen_answer.status_code == 200
    answered_at = screen_answer.json()["answered_at"]
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    assert (await tools["offer_clear_out"].run({"item_id": str(item_id), "outcome": "sell"}))[
        "data"
    ]["shown"]
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    assert (await api.post(f"/api/v1/chats/cards/{event_id}/log")).status_code == 200
    stale = await api.delete(f"/api/v1/clear-out/{item_id}", params={"answered_at": answered_at})
    assert stale.status_code == 409
    db_session.expire_all()
    assert (await db_session.get(ItemReview, item_id)).outcome == "sell"
    assert (await db_session.get(ClothingItem, item_id)).is_archived
    assert (await api.delete(f"/api/v1/clear-out/{item_id}")).status_code == 204
    db_session.expire_all()
    assert await db_session.get(ItemReview, item_id) is None
    assert not (await db_session.get(ClothingItem, item_id)).is_archived


@pytest.mark.parametrize("earlier_outcome", ["keep", "sell"])
async def test_clear_out_offer_shows_previous_answer_privately(
    api, db_session, session_maker, test_user, closet, monkeypatch, earlier_outcome
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    item_id = closet["shirt"].id
    assert (
        await api.put(
            f"/api/v1/clear-out/{item_id}",
            json={"outcome": earlier_outcome, "reason": "doesnt_fit"},
        )
    ).status_code == 200
    events = []

    async def emit(payload, state):
        events.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    if earlier_outcome == "sell":
        archived = (await tools["search_closet"].run({"archived": True}))["data"]["pieces"]
        assert any(piece["id"] == str(item_id) for piece in archived)
        deck = (await tools["clear_out"].run({}))["data"]["pieces"]
        assert all(piece["piece"]["id"] != str(item_id) for piece in deck)
    offered = await tools["offer_clear_out"].run({"item_id": str(item_id), "outcome": "wear_more"})
    assert offered["data"]["shown"]
    assert "doesnt_fit" not in json.dumps(offered)
    old_answer = events[0]["card"]["old_answer"]
    assert old_answer["outcome"] == earlier_outcome
    assert old_answer["reason"] == "doesnt_fit"
    assert old_answer["answered_at"]
    reply = await HarborwallConnection._lookup(
        None,
        SimpleNamespace(emit=emit, stop=asyncio.Event()),
        tools,
        "call",
        {"name": "offer_clear_out", "args": {"item_id": str(item_id), "outcome": "sell"}},
    )
    assert json.loads(reply)["result"]["reason"] == "already_answered"
    assert "doesnt_fit" not in reply.decode()
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": events[0]["card"]}
    await db_session.commit()
    assert (await api.post(f"/api/v1/chats/cards/{event_id}/log")).status_code == 200
    db_session.expire_all()
    assert (await db_session.get(ItemReview, item_id)).outcome == "wear_more"
    assert not (await db_session.get(ClothingItem, item_id)).is_archived


@pytest.mark.parametrize("action", ["save", "rename", "change_pieces", "delete"])
async def test_edit_outfit_card_applies_once_and_is_private(
    api, db_session, session_maker, test_user, closet, monkeypatch, action
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    await add_row(db_session, outfit, get_user_today(test_user))
    if action != "save":
        outfit.name = "Dinner"
        outfit.saved_at = datetime.now(UTC)
    if action == "delete":
        db_session.add(
            OutfitWear(
                user_id=test_user.id, outfit_id=outfit.id, local_date=get_user_today(test_user)
            )
        )
    await db_session.commit()
    fields = {
        "save": {"name": "Friday dinner"},
        "rename": {"name": "Friday dinner"},
        "change_pieces": {"piece_ids": [str(closet["shirt"].id), str(closet["boots"].id)]},
        "delete": {},
    }[action]
    expected_pieces = {closet["shirt"].id, closet["boots"].id}
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    if action == "save":
        await tools["suggestions_for_day"].run({})
    else:
        found = await tools["saved_outfits"].run({"name": "Dinner"})
        assert any(entry["id"] == str(outfit.id) for entry in found["data"]["outfits"])
    result = await tools["offer_outfit_action"].run(
        {"action": {"kind": action, "outfit_id": str(outfit.id), **fields}}
    )
    assert result["data"]["shown"]
    event_id = await log_card(db_session, test_user, "outfit_action", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    other = User(email=f"{uuid4()}@example.com", display_name="Other")
    db_session.add(other)
    await db_session.commit()
    foreign_id = await log_card(db_session, other, "outfit_action", [])
    foreign = await db_session.get(ChatEvent, foreign_id)
    foreign.payload = event.payload
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event_id}"
    first, second = await asyncio.gather(api.post(f"{path}/log"), api.post(f"{path}/log"))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == (await api.get(f"{path}/result")).json()
    assert (await api.post(f"/api/v1/chats/cards/{foreign_id}/log")).status_code == 404
    db_session.expire_all()
    saved = await db_session.get(Outfit, UUID(first.json()["outfit_id"]))
    if action == "delete":
        assert saved is None
        assert (
            await db_session.scalar(
                select(func.count())
                .select_from(OutfitWear)
                .where(OutfitWear.outfit_id == UUID(first.json()["outfit_id"]))
            )
            == 0
        )
    elif action in ("save", "rename"):
        assert saved.name == "Friday dinner"
        if action == "save":
            assert saved.saved_at is not None
    else:
        pieces = await db_session.scalars(
            select(OutfitItem.item_id).where(OutfitItem.outfit_id == saved.id)
        )
        assert set(pieces) == expected_pieces


@pytest.mark.parametrize("case", ["added", "replaced"])
async def test_delete_card_refuses_a_new_wear(
    api, db_session, session_maker, test_user, closet, monkeypatch, case
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    outfit_id = outfit.id
    if case == "replaced":
        original = OutfitWear(
            user_id=test_user.id, outfit_id=outfit_id, local_date=get_user_today(test_user)
        )
        db_session.add(original)
        await db_session.commit()
    await add_row(db_session, outfit, get_user_today(test_user))
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["suggestions_for_day"].run({})
    assert (
        await tools["offer_outfit_action"].run(
            {"action": {"kind": "delete", "outfit_id": str(outfit_id)}}
        )
    )["data"]["shown"]
    event_id = await log_card(db_session, test_user, "outfit_action", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    if case == "replaced":
        await db_session.delete(original)
        await db_session.flush()
    db_session.add(
        OutfitWear(user_id=test_user.id, outfit_id=outfit_id, local_date=get_user_today(test_user))
    )
    await db_session.commit()
    response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    assert response.status_code == 409
    assert await db_session.get(Outfit, outfit_id) is not None
    assert (
        await db_session.scalar(
            select(func.count()).select_from(OutfitWear).where(OutfitWear.outfit_id == outfit_id)
        )
        == 1
    )


@pytest.mark.parametrize(
    ("first_kind", "name_kind"),
    [
        ("rename", "rename"),
        ("save", "save"),
        ("change_pieces", "rename"),
        ("change_pieces", "save"),
    ],
)
async def test_rename_and_change_pieces_cards_must_be_combined(
    api, db_session, session_maker, test_user, closet, monkeypatch, first_kind, name_kind
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    outfit.name = "Dinner"
    outfit.saved_at = datetime.now(UTC)
    db_session.add(
        OutfitWear(user_id=test_user.id, outfit_id=outfit.id, local_date=get_user_today(test_user))
    )
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["saved_outfits"].run({"name": "Dinner"})
    rename = {"kind": name_kind, "outfit_id": str(outfit.id), "name": "Lunch"}
    change = {
        "kind": "change_pieces",
        "outfit_id": str(outfit.id),
        "piece_ids": [str(closet["shirt"].id), str(closet["boots"].id)],
    }
    first, second = (change, rename) if first_kind == "change_pieces" else (rename, change)
    assert (await tools["offer_outfit_action"].run({"action": first}))["data"]["shown"]
    refused = await tools["offer_outfit_action"].run({"action": second})
    assert "combine" in refused["instruction"].lower()
    assert len(offered) == 1

    async def ignore(payload, state):
        pass

    reply = await HarborwallConnection._lookup(
        None,
        SimpleNamespace(emit=ignore, stop=asyncio.Event()),
        tools,
        "call",
        {"name": "offer_outfit_action", "args": {"action": second}},
    )
    assert "combine" in json.loads(reply)["result"]["instruction"].lower()

    if first_kind != "change_pieces":
        combined = await tools["offer_outfit_action"].run({"action": {**change, "name": "Lunch"}})
        assert combined["data"]["shown"]

    offered.clear()
    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["saved_outfits"].run({"name": "Dinner"})
    assert (await tools["offer_outfit_action"].run({"action": {**change, "name": "Lunch"}}))[
        "data"
    ]["shown"]
    event_id = await log_card(db_session, test_user, "outfit_action", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    result = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    assert result.status_code == 200
    assert result.json()["outfit_id"] != str(outfit.id)
    saved = await db_session.get(Outfit, UUID(result.json()["outfit_id"]))
    await db_session.refresh(saved)
    assert saved.name == "Lunch"


@pytest.mark.parametrize(
    "case",
    [
        "save_rejected",
        "save_after_screen",
        "save_wishlist",
        "rename_wishlist",
        "delete_wishlist",
        "change_archived",
        "change_wishlist",
        "change_wishlist_worn",
        "change_wishlist_rated",
        "change_more_wears",
        "change_rated",
        "change_socks",
        "change_new_archived",
        "change_warning_changed",
        "change_match_named",
    ],
)
async def test_edit_card_with_changed_outfit_state(
    api, db_session, session_maker, test_user, closet, monkeypatch, case
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    if case == "change_socks":
        await other_socks(db_session, test_user, closet)
    names = ["shirt", "jeans", "socks"] if case == "change_socks" else ["shirt", "jeans"]
    outfit = await make_outfit(db_session, test_user, closet, names)
    outfit_id = outfit.id
    if case == "change_match_named":
        match = await make_outfit(db_session, test_user, closet, ["shirt", "boots"])
        match.name = "Other"
        match.saved_at = datetime.now(UTC)
    outfit.name = "Dinner"
    if not case.startswith("save"):
        outfit.saved_at = datetime.now(UTC)
    if case == "save_rejected":
        outfit.status = OutfitStatus.rejected
    if case in ("change_rated", "change_wishlist_rated"):
        outfit.rating = 4
    if case in ("change_more_wears", "change_socks", "change_wishlist_worn"):
        db_session.add(
            OutfitWear(
                user_id=test_user.id, outfit_id=outfit_id, local_date=get_user_today(test_user)
            )
        )
    if "wishlist" in case:
        db_session.add(ItemPurchase(item_id=closet["shirt"].id))
    if case == "change_archived":
        closet["shirt"].is_archived = True
    await db_session.commit()
    await add_row(db_session, outfit, get_user_today(test_user))
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["suggestions_for_day"].run({})
    kind = case.split("_")[0]
    if kind == "change":
        kind = "change_pieces"
    action = {"kind": kind, "outfit_id": str(outfit_id)}
    if kind in ("save", "rename"):
        action["name"] = "Lunch"
    if kind == "change_pieces":
        selected = (
            ["shirt", "jeans", "other_socks"] if case == "change_socks" else ["shirt", "boots"]
        )
        action["piece_ids"] = [str(closet[name].id) for name in selected]
        if case == "change_match_named":
            action["name"] = "Lunch"
    result = await tools["offer_outfit_action"].run({"action": action})
    assert result["data"]["shown"], result
    card = offered[0]["card"]
    if case in (
        "change_more_wears",
        "change_rated",
        "change_socks",
        "change_wishlist_worn",
        "change_wishlist_rated",
    ):
        assert card["separates"] == (case != "change_socks")
        warning = await api.get(
            f"/api/v1/outfit-records/{outfit_id}/edit-warning",
            params=[("item_id", piece_id) for piece_id in action["piece_ids"]],
        )
        assert warning.status_code == 200
        assert warning.json()["separates"] == (card["separates"] and "wishlist" not in case)
    event_id = await log_card(db_session, test_user, "outfit_action", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": card}
    await db_session.commit()
    if case == "save_after_screen":
        assert (await api.post(f"/api/v1/outfits/{outfit_id}/save")).status_code == 200
    if case == "change_more_wears":
        db_session.add(
            OutfitWear(
                user_id=test_user.id,
                outfit_id=outfit_id,
                local_date=get_user_today(test_user) - timedelta(days=1),
            )
        )
        await db_session.commit()
    if case == "change_warning_changed":
        db_session.add(
            OutfitWear(
                user_id=test_user.id, outfit_id=outfit_id, local_date=get_user_today(test_user)
            )
        )
        await db_session.commit()
    if case == "change_new_archived":
        closet["boots"].is_archived = True
        await db_session.commit()
    response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    if case in ("change_new_archived", "change_warning_changed"):
        assert response.status_code == 409
        return
    assert response.status_code == 200, response.text
    if case in ("change_wishlist_worn", "change_wishlist_rated"):
        assert response.json()["outfit_id"] != str(outfit_id)
        old_pieces = await db_session.scalars(
            select(OutfitItem.item_id).where(OutfitItem.outfit_id == outfit_id)
        )
        assert set(old_pieces) == {closet["shirt"].id, closet["jeans"].id}
    if kind != "delete":
        saved = await db_session.get(Outfit, UUID(response.json()["outfit_id"]))
        await db_session.refresh(saved)
        if kind in ("save", "rename"):
            assert saved.name == "Lunch"
        if case == "change_match_named":
            assert saved.name == "Other"
            assert response.json()["matched_outfit"] is True
            assert response.json()["matched_name"] == "Other"
            assert (
                await api.get(f"/api/v1/chats/cards/{event_id}/result")
            ).json() == response.json()
        if case == "save_rejected":
            assert saved.status == OutfitStatus.pending


@pytest.mark.parametrize(
    "setting",
    [
        "ai_keys",
        "ai_endpoints",
        "ai_model",
        "sign_in",
        "access_keys",
        "family",
        "notification_address",
        "notification_schedule",
        "reset",
        "outfit_identity_types",
        "bulk_delete",
    ],
)
async def test_preference_card_rejects_other_settings(session_maker, test_user, setting):
    tools = bind_tools(session_maker, test_user.id)
    result = await tools["offer_preference_change"].run(
        {"change": {"kind": setting, "value": "example"}}
    )
    assert result["error"] == "invalid_arguments"


async def test_preference_card_changes_only_shown_value_once(
    api, db_session, session_maker, test_user, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    test_user.body_measurements = {"height": 170, "waist": 80}
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    result = await tools["offer_preference_change"].run(
        {"change": {"kind": "body_measurement", "name": "height", "value": 175, "unit": "cm"}}
    )
    assert result["data"]["shown"]
    assert "170" not in str(result)
    assert offered[0]["card"]["old_value"] == 170
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event_id}"
    first, second = await asyncio.gather(api.post(f"{path}/log"), api.post(f"{path}/log"))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert (await api.get(f"{path}/result")).json() == first.json()
    await db_session.refresh(test_user)
    assert test_user.body_measurements == {"height": 175, "waist": 80}
    test_user.body_measurements = {"height": 180, "waist": 80}
    await db_session.commit()
    assert (await api.post(f"{path}/log")).json() == first.json()
    await db_session.refresh(test_user)
    assert test_user.body_measurements == {"height": 180, "waist": 80}
    await tools["offer_preference_change"].run(
        {"change": {"kind": "body_measurement", "name": "height", "value": None, "unit": "cm"}}
    )
    removal_id = await log_card(db_session, test_user, "wear", [])
    removal = await db_session.get(ChatEvent, removal_id)
    removal.payload = {"card": offered[-1]["card"]}
    await db_session.commit()
    assert (await api.post(f"/api/v1/chats/cards/{removal_id}/log")).status_code == 200
    saved = (await api.get("/api/v1/users/me")).json()["body_measurements"]
    assert saved == {"waist": 80}
    assert (
        await api.patch("/api/v1/users/me", json={"body_measurements": {**saved, "waist": 81}})
    ).status_code == 200


@pytest.mark.parametrize(
    "changes",
    [
        [
            {"kind": "temperature_sensitivity", "value": "high"},
            {"kind": "variety_level", "value": "high"},
        ],
        [
            {"kind": "wash_interval", "name": "jeans", "value": 8},
            {"kind": "wash_interval", "name": "shirt", "value": 3},
        ],
        [
            {"kind": "standing_rule", "operation": "add", "value": "Wear layers"},
            {"kind": "standing_rule", "operation": "add", "value": "Avoid wool"},
        ],
        [
            {"kind": "fit_measurement", "name": "neck", "value": 40, "unit": "cm"},
            {"kind": "fit_measurement", "name": "sleeve", "value": 60, "unit": "cm"},
        ],
        [
            {"kind": "avoided_color", "operation": "add", "value": "black", "scope": "near_face"},
            {"kind": "favorite_color", "operation": "add", "value": "blue"},
        ],
        [
            {"kind": "location", "location_name": "Boston"},
            {"kind": "temperature_sensitivity", "value": "high"},
        ],
        [
            {"kind": "body_measurement", "name": "waist", "value": 32, "unit": "in"},
            {"kind": "body_measurement", "name": "weight", "value": 160, "unit": "lb"},
        ],
        [
            {"kind": "fit_measurement", "name": "neck", "value": 16, "unit": "in"},
            {"kind": "cold_threshold", "value": 30, "unit": "F"},
        ],
        [
            {"kind": "fit_measurement", "name": "neck", "value": 40.25, "unit": "cm"},
            {"kind": "body_measurement", "name": "weight", "value": 70.25, "unit": "kg"},
        ],
        [
            {"kind": "hot_threshold", "value": 80, "unit": "F"},
            {"kind": "temperature_sensitivity", "value": "low"},
        ],
    ],
)
async def test_preference_cards_for_different_values_both_apply(
    api, db_session, session_maker, test_user, monkeypatch, changes
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    if changes[0]["kind"] == "location":
        test_user.location_lat, test_user.location_lon = 51, 0
        await db_session.commit()

        async def geocode(_service, place):
            return (42, -71, "Boston, Massachusetts") if place == "Boston" else None

        monkeypatch.setattr(WeatherService, "geocode_location_name", geocode)
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    event_ids = []
    for change in changes:
        result = await tools["offer_preference_change"].run({"change": change})
        assert result["data"]["shown"]
        if change["kind"] == "location":
            assert offered[-1]["card"]["found_place"] == "Boston, Massachusetts"
            assert "51" not in str(result)
        event_id = await log_card(db_session, test_user, "wear", [])
        event = await db_session.get(ChatEvent, event_id)
        event.payload = {"card": offered[-1]["card"]}
        await db_session.commit()
        event_ids.append(event_id)
    for event_id in event_ids:
        result = await api.post(f"/api/v1/chats/cards/{event_id}/log")
        assert result.status_code == 200, result.text
    if changes[0]["kind"] == "location":
        saved = (await api.get("/api/v1/users/me")).json()
        assert saved["location_name"] == "Boston"
        assert saved["location_lat"] == 42 and saved["location_lon"] == -71
        missing = await tools["offer_preference_change"].run(
            {"change": {"kind": "location", "location_name": "Unknown"}}
        )
        assert missing["reason"] == "location_unavailable"
        coordinates = await tools["offer_preference_change"].run(
            {
                "change": {
                    "kind": "location",
                    "location_name": "Boston",
                    "location_lat": 1,
                    "location_lon": 2,
                }
            }
        )
        assert coordinates["error"] == "invalid_arguments"
    elif changes[0]["kind"] == "body_measurement":
        saved = (await api.get("/api/v1/users/me")).json()["body_measurements"]
        assert saved["waist"] == 81.3 and saved["weight"] == 72.6
        missing_unit = await tools["offer_preference_change"].run(
            {"change": {"kind": "body_measurement", "name": "waist", "value": 32}}
        )
        assert missing_unit["error"] == "invalid_arguments"
        wrong_unit = await tools["offer_preference_change"].run(
            {"change": {"kind": "body_measurement", "name": "waist", "value": 32, "unit": "kg"}}
        )
        assert wrong_unit["error"] == "invalid_arguments"
    elif changes[0]["kind"] == "fit_measurement":
        saved = (await api.get("/api/v1/users/me/preferences/fit-profile")).json()
        if changes[0].get("unit") == "in":
            assert saved["neck"] == 40.6
            assert (await api.get("/api/v1/users/me/preferences")).json()["cold_threshold"] == -1
        elif changes[0]["value"] == 40.25:
            body = (await api.get("/api/v1/users/me")).json()["body_measurements"]
            assert (saved["neck"], body["weight"]) == (40.3, 70.3)
        else:
            assert saved["neck"] == 40 and saved["sleeve"] == 60
    else:
        saved = (await api.get("/api/v1/users/me/preferences")).json()
        if changes[0]["kind"] == "hot_threshold":
            assert saved["hot_threshold"] == 27
        elif changes[0]["kind"] == "temperature_sensitivity":
            assert saved["temperature_sensitivity"] == saved["variety_level"] == "high"
        elif changes[0]["kind"] == "wash_interval":
            assert saved["wash_intervals"]["jeans"] == 8
            assert saved["wash_intervals"]["shirt"] == 3
        elif changes[0]["kind"] == "standing_rule":
            assert "Wear layers" in saved["standing_rules"]
            assert "Avoid wool" in saved["standing_rules"]
        else:
            assert saved["color_avoid_scopes"]["black"] == "near_face"
            assert "blue" in saved["color_favorites"]


async def test_wash_card_refuses_manual_mode(db_session, session_maker, test_user):
    preferences = await PreferenceService(db_session).get_or_create_preferences(test_user.id)
    preferences.laundry_modes = {"jeans": "manual"}
    await db_session.commit()

    async def emit(_payload, _state):
        pass

    result = await bind_tools(session_maker, test_user.id, emit)["offer_preference_change"].run(
        {"change": {"kind": "wash_interval", "name": "jeans", "value": 8}}
    )
    assert result["reason"] == "manual_wash"


async def test_preference_card_refuses_a_changed_value(
    api, db_session, session_maker, test_user, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    assert (
        await tools["offer_preference_change"].run(
            {"change": {"kind": "temperature_sensitivity", "value": "high"}}
        )
    )["data"]["shown"]
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    assert (
        await api.patch("/api/v1/users/me/preferences", json={"temperature_sensitivity": "low"})
    ).status_code == 200
    assert (await api.post(f"/api/v1/chats/cards/{event_id}/log")).status_code == 409
    assert (await api.get("/api/v1/users/me/preferences")).json()[
        "temperature_sensitivity"
    ] == "low"


@pytest.mark.parametrize("changed", [False, True])
async def test_wishlist_card_purchase_is_once_and_refuses_a_changed_piece(
    api, db_session, session_maker, test_user, closet, monkeypatch, changed
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    item = closet["shirt"]
    db_session.add(ItemPurchase(item_id=item.id))
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["wishlist"].run({})
    result = await tools["offer_wishlist_action"].run(
        {"action": {"kind": "bought", "piece_id": str(item.id)}}
    )
    assert result["data"]["shown"]
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    if changed:
        assert (
            await api.post(f"/api/v1/considering/{item.id}/passed", json={"reason": "Wait"})
        ).status_code == 200
    path = f"/api/v1/chats/cards/{event_id}/log"
    first = await api.post(path)
    assert first.status_code == (409 if changed else 200), first.text
    if not changed:
        assert (await api.post(path)).json() == first.json()
        assert (await api.get(f"/api/v1/chats/cards/{event_id}/result")).json() == first.json()
    entry = (await api.get(f"/api/v1/considering/{item.id}")).json()
    assert entry["state"] == ("passed" if changed else "bought")


@pytest.mark.parametrize(
    ("action", "initial", "expected"),
    [
        ({"kind": "passed", "reason": "Not now"}, "considering", "passed"),
        ({"kind": "restore"}, "passed", "considering"),
        (
            {"kind": "edit", "changes": {"notes": "New note", "price": "12.00"}},
            "considering",
            "considering",
        ),
        (
            {"kind": "edit", "changes": {"name": "", "planned_size": ""}},
            "considering",
            "considering",
        ),
    ],
)
async def test_wishlist_card_updates_the_requested_piece(
    api, db_session, session_maker, test_user, closet, monkeypatch, action, initial, expected
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    item = closet["shirt"]
    item.notes = "Private old note"
    item.name = "Old name"
    db_session.add(ItemPurchase(item_id=item.id, state=initial, planned_size="M"))
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["wishlist"].run({})
    result = await tools["offer_wishlist_action"].run(
        {"action": {**action, "piece_id": str(item.id)}}
    )
    assert result["data"]["shown"]
    assert "Private old note" not in str(result)
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    assert response.status_code == 200, response.text
    entry = (await api.get(f"/api/v1/considering/{item.id}")).json()
    assert entry["state"] == expected
    if action["kind"] == "passed":
        assert entry["passed_reason"] == "Not now"
    if action["kind"] == "edit" and "notes" in action["changes"]:
        assert entry["item"]["notes"] == "New note"
        assert entry["price"] == "12.00"
    if action["kind"] == "edit" and "planned_size" in action["changes"]:
        assert entry["item"]["name"] is None
        assert entry["planned_size"] is None


async def test_wishlist_card_cannot_change_another_persons_piece(
    api, db_session, test_user, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    other = User(external_id=str(uuid4()), email=f"{uuid4()}@example.com", display_name="Other")
    db_session.add(other)
    await db_session.flush()
    item = ClothingItem(
        user_id=other.id, type="shirt", image_path="test/other.jpg", status=ItemStatus.ready
    )
    db_session.add(item)
    await db_session.flush()
    db_session.add(ItemPurchase(item_id=item.id))
    await db_session.commit()
    snapshot = await wishlist_snapshot(db_session, other.id, item.id)
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {
        "card": {
            "version": 1,
            "kind": "wishlist_action",
            "action": {"kind": "passed", "piece_id": str(item.id), "reason": "Not now"},
            "revisions": [snapshot[2], snapshot[3]],
        }
    }
    await db_session.commit()
    response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    assert response.status_code == 404, response.text
    await db_session.refresh(item)
    assert (await db_session.get(ItemPurchase, item.id)).state == "considering"


async def test_old_pass_card_cannot_change_a_purchase(
    api, db_session, session_maker, test_user, closet, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    item = closet["shirt"]
    db_session.add(ItemPurchase(item_id=item.id))
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["wishlist"].run({})
    assert (
        await tools["offer_wishlist_action"].run(
            {"action": {"kind": "passed", "piece_id": str(item.id), "reason": "Not now"}}
        )
    )["data"]["shown"]
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    assert (await api.post(f"/api/v1/considering/{item.id}/bought")).status_code == 200
    assert (await api.post(f"/api/v1/chats/cards/{event_id}/log")).status_code == 409
    assert (await api.get(f"/api/v1/considering/{item.id}")).json()["state"] == "bought"


@pytest.mark.parametrize(
    ("field", "value", "stored"),
    [
        ("name", "Coat", "Coat"),
        ("notes", "Note", "Note"),
        ("price", "12.00", "12.00"),
        ("currency", "USD", "USD"),
        ("planned_size", "M", "M"),
        ("name", "", None),
        ("name", "   ", None),
        ("planned_size", "", None),
        ("planned_size", "   ", None),
    ],
)
async def test_wishlist_card_accepts_an_equal_later_screen_save(
    api, db_session, session_maker, test_user, closet, monkeypatch, field, value, stored
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    item = closet["shirt"]
    item.name = stored if field == "name" else "Coat"
    item.notes = "Note"
    db_session.add(
        ItemPurchase(
            item_id=item.id,
            price=Decimal("12.00"),
            currency="USD",
            planned_size=stored if field == "planned_size" else "M",
        )
    )
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["wishlist"].run({})
    assert (
        await tools["offer_wishlist_action"].run(
            {"action": {"kind": "edit", "piece_id": str(item.id), "changes": {"name": "New coat"}}}
        )
    )["data"]["shown"]
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    timestamps = (
        select(ClothingItem.updated_at, ItemPurchase.updated_at)
        .join(ItemPurchase, ItemPurchase.item_id == ClothingItem.id)
        .where(ClothingItem.id == item.id)
    )
    before = (await db_session.execute(timestamps)).one()
    response = await api.patch(f"/api/v1/considering/{item.id}", json={field: value})
    assert response.status_code == 200
    if field == "name":
        assert response.json()["item"]["name"] == stored
    if field == "planned_size":
        assert response.json()["planned_size"] == stored
    assert (await db_session.execute(timestamps)).one() == before
    assert (await api.post(f"/api/v1/chats/cards/{event_id}/log")).status_code == 200
    assert (await api.get(f"/api/v1/considering/{item.id}")).json()["item"]["name"] == "New coat"


async def test_wishlist_purchase_card_reports_combined_outfits(
    api, db_session, session_maker, test_user, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    _real, _preview, _worn, belt = await belt_pair(db_session, test_user)
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["wishlist"].run({})
    assert (
        await tools["offer_wishlist_action"].run(
            {"action": {"kind": "bought", "piece_id": str(belt.id)}}
        )
    )["data"]["shown"]
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    assert response.status_code == 200, response.text
    assert response.json()["combined"] == 2
    assert (await api.get(f"/api/v1/chats/cards/{event_id}/result")).json()["combined"] == 2


async def test_piece_edit_card_changes_only_shown_fields_once(
    api, db_session, session_maker, test_user, closet, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    shirt = closet["shirt"]
    shirt.name = "Old shirt"
    shirt.notes = "Private note"
    shirt.colors = ["blue", "white"]
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["search_closet"].run({"words": "Old shirt"})
    result = await tools["offer_piece_action"].run(
        {"action": {"kind": "edit", "piece_id": str(shirt.id), "changes": {"name": "New shirt"}}}
    )
    assert result["data"]["shown"]
    assert "Private note" not in str(result)
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event_id}/log"
    first = await api.post(path)
    assert first.status_code == 200, first.text
    assert (await api.post(path)).json() == first.json()
    assert (await api.get(f"/api/v1/chats/cards/{event_id}/result")).json() == first.json()
    saved = (await api.get(f"/api/v1/items/{shirt.id}")).json()
    assert saved["name"] == "New shirt"
    assert saved["notes"] == "Private note"
    result = await tools["offer_piece_action"].run(
        {
            "action": {
                "kind": "edit",
                "piece_id": str(shirt.id),
                "changes": {"primary_color": "gray"},
            }
        }
    )
    assert result["data"]["shown"]
    assert offered[-1]["card"]["effects"]["colors"] == ["gray", "white"]
    second_id = await log_card(db_session, test_user, "wear", [])
    second_event = await db_session.get(ChatEvent, second_id)
    second_event.payload = {"card": offered[-1]["card"]}
    await db_session.commit()
    assert (await api.post(f"/api/v1/chats/cards/{second_id}/log")).status_code == 200
    saved = (await api.get(f"/api/v1/items/{shirt.id}")).json()
    assert saved["colors"] == ["gray", "white"]
    assert "colors" not in saved["tags"].get("user_edited_keys", [])
    result = await tools["offer_piece_action"].run(
        {
            "action": {
                "kind": "edit",
                "piece_id": str(shirt.id),
                "changes": {"tags": {"material": "WOOL"}},
            }
        }
    )
    assert result["data"]["shown"]
    assert offered[-1]["card"]["action"]["changes"]["tags"]["material"] == "wool"
    third_id = await log_card(db_session, test_user, "wear", [])
    third_event = await db_session.get(ChatEvent, third_id)
    third_event.payload = {"card": offered[-1]["card"]}
    await db_session.commit()
    assert (await api.post(f"/api/v1/chats/cards/{third_id}/log")).status_code == 200
    assert (await api.get(f"/api/v1/items/{shirt.id}")).json()["tags"]["material"] == "wool"
    jeans = closet["jeans"]
    await tools["search_closet"].run({"type": "jeans"})
    result = await tools["offer_piece_action"].run(
        {
            "action": {
                "kind": "edit",
                "piece_id": str(jeans.id),
                "changes": {"tags": {"leg_length": "short"}},
            }
        }
    )
    assert result["data"]["shown"]
    fourth_id = await log_card(db_session, test_user, "wear", [])
    fourth_event = await db_session.get(ChatEvent, fourth_id)
    fourth_event.payload = {"card": offered[-1]["card"]}
    jeans.type = "t-shirt"
    await db_session.commit()
    assert (await api.post(f"/api/v1/chats/cards/{fourth_id}/log")).status_code == 409


@pytest.mark.parametrize(
    "kind",
    [
        "favorite",
        "archive",
        "restore",
        "in_the_wash",
        "still_clean",
        "add_rule",
        "remove_rule",
        "delete",
    ],
)
async def test_piece_action_card_applies_once(
    api, db_session, session_maker, test_user, closet, monkeypatch, kind
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    shirt, jeans = closet["shirt"], closet["jeans"]
    if kind == "restore":
        shirt.is_archived = True
        shirt.status = ItemStatus.archived
    if kind == "still_clean":
        shirt.needs_wash = True
        shirt.manually_needs_wash = True
        shirt.clean_count = 0
    if kind == "remove_rule":
        rule = ItemRule(item_id=shirt.id, target_item_id=jeans.id, kind="never")
        db_session.add(rule)
        await db_session.flush()
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["search_closet"].run({"archived": kind == "restore"})
    action = {"kind": kind, "piece_id": str(shirt.id)}
    if kind == "favorite":
        action["value"] = True
    if kind == "add_rule":
        action.update(rule_kind="never", target_piece_id=str(jeans.id))
    if kind == "remove_rule":
        await tools["piece_rules"].run({"piece_id": str(shirt.id)})
        action["rule_id"] = str(rule.id)
    result = await tools["offer_piece_action"].run({"action": action})
    assert result["data"]["shown"]
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event_id}/log"
    if kind == "archive":
        shirt.status = ItemStatus.processing
        shirt.processing_kind = "rotate"
        await db_session.commit()
        assert (await api.post(path)).status_code == 409
        shirt.status = ItemStatus.ready
        shirt.processing_kind = None
        await db_session.commit()
    if kind == "in_the_wash":
        shirt.type = "glasses"
        await db_session.commit()
        assert (await api.post(path)).status_code == 409
        shirt.type = "t-shirt"
        await db_session.commit()
    if kind == "delete":
        async with session_maker() as holder:
            await WearService(holder).begin(test_user)
            requests = [asyncio.create_task(api.post(path)) for _ in range(2)]
            async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
                while True:
                    async with session_maker() as probe:
                        blocked = await probe.scalar(
                            text(
                                "SELECT count(*) FROM pg_stat_activity "
                                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
                            )
                        )
                    if blocked >= 2:
                        break
                    await asyncio.sleep(0)
            await holder.rollback()
            first, simultaneous = await asyncio.gather(*requests)
        assert simultaneous.status_code == 200
        assert simultaneous.json() == first.json()
    else:
        first = await api.post(path)
    assert first.status_code == 200, first.text
    assert (await api.post(path)).json() == first.json()
    saved = await api.get(f"/api/v1/items/{shirt.id}")
    if kind == "delete":
        assert saved.status_code == 404
    elif kind == "favorite":
        assert saved.json()["favorite"] is True
    elif kind in ("archive", "restore"):
        assert saved.json()["is_archived"] is (kind == "archive")
    elif kind in ("in_the_wash", "still_clean"):
        assert saved.json()["needs_wash"] is (kind == "in_the_wash")
    else:
        rules = (await api.get(f"/api/v1/items/{shirt.id}/rules")).json()
        assert len(rules) == (1 if kind == "add_rule" else 0)


@pytest.mark.parametrize("kind", ["favorite", "delete"])
async def test_piece_card_cannot_change_another_persons_piece(
    api, db_session, test_user, monkeypatch, kind
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    other = User(email=f"{uuid4()}@example.com", display_name="Other")
    db_session.add(other)
    await db_session.flush()
    piece = ClothingItem(
        user_id=other.id, type="t-shirt", image_path="test/foreign.jpg", status=ItemStatus.ready
    )
    db_session.add(piece)
    await db_session.commit()
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {
        "card": {
            "version": 1,
            "kind": "piece_action",
            "action": {
                "kind": kind,
                "piece_id": str(piece.id),
                **({"value": True} if kind == "favorite" else {}),
            },
            "old_values": {"favorite": False},
        }
    }
    await db_session.commit()
    response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    assert response.status_code == 404
    await db_session.refresh(piece)
    assert piece.favorite is False


@pytest.mark.parametrize("when", ["before_offer", "before_tap"])
async def test_delete_card_keeps_a_worn_piece(
    api, db_session, session_maker, test_user, closet, monkeypatch, when
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    shirt = closet["shirt"]
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    async def wear_piece():
        db_session.add(ItemHistory(item_id=shirt.id, worn_at=get_user_today(test_user)))
        await db_session.commit()

    if when == "before_offer":
        await wear_piece()
    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["search_closet"].run({})
    result = await tools["offer_piece_action"].run(
        {"action": {"kind": "delete", "piece_id": str(shirt.id)}}
    )
    if when == "before_offer":
        assert result["reason"] == "archive_only_worn"
        assert not offered
    else:
        assert result["data"]["shown"]
        event_id = await log_card(db_session, test_user, "wear", [])
        event = await db_session.get(ChatEvent, event_id)
        event.payload = {"card": offered[0]["card"]}
        await db_session.commit()
        await wear_piece()
        response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
        assert response.status_code == 409
        assert response.json()["detail"] == "This has changed. Ask again."
    assert (await api.get(f"/api/v1/items/{shirt.id}")).status_code == 200


async def test_page_delete_keeps_a_piece_changed_after_preview(api, db_session, closet):
    shirt = closet["shirt"]
    preview = await api.get(f"/api/v1/items/{shirt.id}/delete-preview")
    assert preview.status_code == 200
    shirt.name = "Changed after preview"
    await db_session.commit()
    response = await api.delete(
        f"/api/v1/items/{shirt.id}", params={"snapshot": preview.json()["token"]}
    )
    assert response.status_code == 409
    assert (await api.get(f"/api/v1/items/{shirt.id}")).json()["name"] == shirt.name


async def test_delete_card_fits_when_piece_is_in_many_outfits(
    api, db_session, session_maker, test_user, closet, monkeypatch
):
    from app.services.chat_runner import event_size
    from app.services.chat_store import MAX_EVENT_BYTES

    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    shirt = closet["shirt"]
    shared = [closet[name].id for name in ("shirt", "jeans", "boots", "socks")]
    for index in range(40):
        extra = ClothingItem(
            user_id=test_user.id,
            type="jeans",
            image_path=f"test/extra-{index}.jpg",
            status=ItemStatus.ready,
        )
        db_session.add(extra)
        await db_session.flush()
        outfit_id = uuid4()
        piece_ids = [*shared, extra.id]
        db_session.add(
            Outfit(
                id=outfit_id,
                user_id=test_user.id,
                name=f"Outfit {index}",
                occasion="work",
                source=OutfitSource.manual,
                identity_key=await SuggestionService(db_session).identity_key_for_items(
                    test_user.id, piece_ids, outfit_id
                ),
                items=[
                    OutfitItem(item_id=piece_id, position=position)
                    for position, piece_id in enumerate(piece_ids)
                ],
            )
        )
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["search_closet"].run({"type": "t-shirt"})
    result = await tools["offer_piece_action"].run(
        {"action": {"kind": "delete", "piece_id": str(shirt.id)}}
    )
    assert result["data"]["shown"]
    assert event_size(offered[0]) <= MAX_EVENT_BYTES
    summary = offered[0]["card"]["old_values"]
    assert len(summary["outfits"]) == 20
    assert summary["more_outfits"] == 20
    assert (await api.get(f"/api/v1/items/{shirt.id}/delete-preview")).json() == summary


@pytest.mark.parametrize("mirrored", [False, True, "legacy"])
async def test_delete_preview_omits_tries_and_shows_affected_outfits(
    api, db_session, test_user, closet, mirrored
):
    from app.services.outfit_tries import try_mark

    shirt = closet["shirt"]
    solo = await make_outfit(db_session, test_user, closet, ["shirt"], name="Solo")
    merged = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"], name="With jeans")
    survivor = await make_outfit(db_session, test_user, closet, ["jeans"], name="Jeans")
    await make_outfit(db_session, test_user, closet, ["shirt", "boots"], source_payload=try_mark())
    removed_photos = [
        OutfitPhoto(
            outfit_id=solo.id, user_id=test_user.id, paths={"image_path": f"test/{index}.jpg"}
        )
        for index in range(2)
    ]
    kept_photo = OutfitPhoto(
        outfit_id=merged.id, user_id=test_user.id, paths={"image_path": "test/kept.jpg"}
    )
    db_session.add_all([*removed_photos, kept_photo])
    if mirrored == "legacy":
        solo.selfie_paths = {"image_path": "test/legacy.jpg"}
    elif mirrored:
        survivor.selfie_paths = removed_photos[0].paths
    await db_session.commit()
    removed_ids = [photo.id for photo in removed_photos]
    kept_id = kept_photo.id
    response = await api.get(f"/api/v1/items/{shirt.id}/delete-preview")
    assert response.status_code == 200
    assert response.json()["photo_count"] == (4 if mirrored == "legacy" else 2 if mirrored else 3)
    assert {row["name"]: row["effect"] for row in response.json()["outfits"]} == {
        "Solo": "delete",
        "With jeans": "change",
    }
    assert (
        await api.delete(f"/api/v1/items/{shirt.id}", params={"snapshot": response.json()["token"]})
    ).status_code == 204
    assert await db_session.get(Outfit, merged.id, populate_existing=True) is None
    assert await db_session.get(Outfit, survivor.id, populate_existing=True) is not None
    for photo_id in removed_ids[1 if mirrored is True else 0 :]:
        assert await db_session.get(OutfitPhoto, photo_id, populate_existing=True) is None
    if mirrored is True:
        assert (
            await db_session.get(OutfitPhoto, removed_ids[0], populate_existing=True)
        ).outfit_id == survivor.id
    assert (
        await db_session.get(OutfitPhoto, kept_id, populate_existing=True)
    ).outfit_id == survivor.id


@pytest.mark.parametrize(
    "case",
    ["outfits", "photos", "try", "other_try", "outfit_photo", "preview", "answer", "same_answer"],
)
async def test_delete_card_refuses_replacement_with_the_same_count(
    api, db_session, session_maker, test_user, closet, monkeypatch, case
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    shirt = closet["shirt"]
    if case in ("answer", "same_answer"):
        if case == "same_answer":
            assert (
                await api.put(f"/api/v1/clear-out/{shirt.id}", json={"outcome": "keep"})
            ).status_code == 200
        previous = None
    elif case in ("outfit_photo", "preview"):
        previous = await make_outfit(db_session, test_user, closet, ["shirt"], name="Solo")
    elif case == "try":
        from app.services.outfit_tries import try_mark

        previous = await make_outfit(
            db_session, test_user, closet, ["shirt", "boots"], source_payload=try_mark()
        )
    elif case in ("outfits", "other_try"):
        previous = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    else:
        previous = ItemImage(item_id=shirt.id, image_path="test/first.jpg", position=1)
        db_session.add(previous)
        await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["search_closet"].run({"type": "t-shirt"})
    result = await tools["offer_piece_action"].run(
        {"action": {"kind": "delete", "piece_id": str(shirt.id)}}
    )
    assert result["data"]["shown"]
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    if case in ("answer", "same_answer"):
        assert (
            await api.put(f"/api/v1/clear-out/{shirt.id}", json={"outcome": "keep"})
        ).status_code == 200
    elif case == "outfit_photo":
        db_session.add(
            OutfitPhoto(
                outfit_id=previous.id, user_id=test_user.id, paths={"image_path": "test/new.jpg"}
            )
        )
        await db_session.commit()
    elif case == "preview":
        db_session.add(
            OutfitPreview(
                outfit_id=previous.id,
                user_id=test_user.id,
                paths={"image_path": "test/drawing.jpg"},
            )
        )
        await db_session.commit()
    elif case == "other_try":
        from app.services.outfit_tries import try_mark

        other = await make_outfit(
            db_session, test_user, closet, ["jeans"], source_payload=try_mark()
        )
        drawing_path = (
            Path(get_settings().storage_path) / str(test_user.id) / "previews" / "try.jpg"
        )
        drawing_path.parent.mkdir(parents=True, exist_ok=True)
        drawing_path.write_bytes(b"drawing")
        db_session.add(
            OutfitPreview(
                outfit_id=other.id,
                user_id=test_user.id,
                paths={"front": str(drawing_path.relative_to(get_settings().storage_path))},
            )
        )
        await db_session.commit()
    elif case == "try":
        await add_row(db_session, previous, get_user_today(test_user))
    else:
        await db_session.delete(previous)
        await db_session.flush()
    if case == "outfits":
        await make_outfit(db_session, test_user, closet, ["shirt", "boots"])
    elif case == "photos":
        db_session.add(ItemImage(item_id=shirt.id, image_path="test/second.jpg", position=1))
        await db_session.commit()
    assert (await api.post(f"/api/v1/chats/cards/{event_id}/log")).status_code == 409
    assert (await api.get(f"/api/v1/items/{shirt.id}")).status_code == 200
    if case == "other_try":
        assert drawing_path.exists()
        assert await db_session.get(OutfitPreview, other.id, populate_existing=True) is not None


@pytest.mark.parametrize(
    "case",
    [
        "archive",
        "restore",
        "subtype",
        "quantity",
        "long_notes",
        "clear_color",
        "colors",
        "colors_and_primary",
        "color_tags_changed",
    ],
)
async def test_piece_card_keeps_its_confirmation_valid(
    api, db_session, session_maker, test_user, closet, monkeypatch, case
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    shirt = closet["shirt"]
    if case == "restore":
        shirt.is_archived = True
        shirt.status = ItemStatus.archived
    if case == "long_notes":
        shirt.notes = "A" * 17000
    if case in ("clear_color", "colors", "colors_and_primary", "color_tags_changed"):
        shirt.primary_color = "blue"
        shirt.colors = ["blue", "white"]
        shirt.tags = {"primary_color": "red", "colors": ["red", "white"]}
    if case == "quantity":
        shirt.quantity, shirt.clean_count = 2, 2
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["search_closet"].run({"archived": case == "restore"})
    changes = {
        "subtype": {"subtype": "puffer"},
        "quantity": {"quantity": 1},
        "long_notes": {"notes": "New note"},
        "clear_color": {"primary_color": None},
        "colors": {"colors": ["gray", "white"]},
        "colors_and_primary": {"primary_color": "gray", "colors": ["white", "gray"]},
        "color_tags_changed": {"colors": ["gray", "white"]},
    }
    action = {"kind": case if case in ("archive", "restore") else "edit", "piece_id": str(shirt.id)}
    if case in changes:
        action["changes"] = changes[case]
    assert (await tools["offer_piece_action"].run({"action": action}))["data"]["shown"]
    card = offered[-1]["card"]
    if case == "long_notes":
        from app.services.chat_runner import event_size
        from app.services.chat_store import MAX_EVENT_BYTES

        assert event_size(offered[-1]) <= MAX_EVENT_BYTES
        assert len(card["old_values"]["notes"]) < 17000
        shirt.notes = "A" * 16999 + "B"
    elif case == "quantity":
        assert card["old_values"]["clean_count"] == 2
        assert card["effects"]["clean_count"] == 1
        shirt.clean_count = 0
    elif case == "subtype":
        shirt.type = "belt"
    elif case == "color_tags_changed":
        shirt.tags = {"primary_color": "red", "colors": ["red", "black"]}
    elif case in ("archive", "restore"):
        shirt.is_archived = case == "archive"
        card["old_values"]["is_archived"] = shirt.is_archived
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": card}
    await db_session.commit()
    response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    if case in ("archive", "restore", "subtype", "quantity", "long_notes", "color_tags_changed"):
        assert response.status_code == 409, response.text
        if case in ("quantity", "long_notes"):
            if case == "quantity":
                shirt.clean_count = 2
            else:
                shirt.notes = "A" * 17000
            await db_session.commit()
            response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
            assert response.status_code == 200, response.text
            saved = (await api.get(f"/api/v1/items/{shirt.id}")).json()
            if case == "quantity":
                assert (saved["quantity"], saved["clean_count"]) == (1, 1)
            else:
                assert saved["notes"] == "New note"
    else:
        assert response.status_code == 200, response.text
        saved = (await api.get(f"/api/v1/items/{shirt.id}")).json()
        expected = ("white", ["white"]) if case == "clear_color" else ("gray", ["gray", "white"])
        assert (saved["primary_color"], saved["colors"]) == expected
        assert card["old_values"]["primary_color"] == "blue"
        assert card["old_values"]["colors"] == ["blue", "white"]
        if case == "clear_color":
            assert card["effects"]["colors"] == ["white"]
            assert card["action"]["changes"]["primary_color"] == "white"
        elif case == "colors":
            assert card["effects"]["primary_color"] == "gray"


@pytest.mark.parametrize("reverse", [False, True])
async def test_piece_cards_for_different_fields_both_apply(
    api, db_session, session_maker, test_user, closet, monkeypatch, reverse
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    shirt = closet["shirt"]
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["search_closet"].run({})
    changes = [{"name": "New name"}, {"notes": "New note"}]
    if reverse:
        changes.reverse()
    event_ids = []
    for change in changes:
        result = await tools["offer_piece_action"].run(
            {"action": {"kind": "edit", "piece_id": str(shirt.id), "changes": change}}
        )
        assert result["data"]["shown"]
        event_id = await log_card(db_session, test_user, "wear", [])
        event = await db_session.get(ChatEvent, event_id)
        event.payload = {"card": offered[-1]["card"]}
        await db_session.commit()
        event_ids.append(event_id)
    for event_id in event_ids:
        response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
        assert response.status_code == 200, response.text
    saved = (await api.get(f"/api/v1/items/{shirt.id}")).json()
    assert (saved["name"], saved["notes"]) == ("New name", "New note")


@pytest.mark.parametrize("new_type", ["belt", "coat"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_type_and_subtype_cards_do_not_leave_an_invalid_pair(
    api, db_session, session_maker, test_user, closet, monkeypatch, new_type, reverse
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    piece = closet["shirt"]
    piece.type = "jacket"
    await db_session.commit()
    event_ids = []
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    for changes in ({"type": new_type}, {"subtype": "puffer"}):
        tools = bind_tools(session_maker, test_user.id, emit)
        await tools["search_closet"].run({})
        result = await tools["offer_piece_action"].run(
            {"action": {"kind": "edit", "piece_id": str(piece.id), "changes": changes}}
        )
        assert result["data"]["shown"]
        event_id = await log_card(db_session, test_user, "wear", [])
        event = await db_session.get(ChatEvent, event_id)
        event.payload = {"card": offered[-1]["card"]}
        await db_session.commit()
        event_ids.append(event_id)
    if reverse:
        event_ids.reverse()
    responses = [await api.post(f"/api/v1/chats/cards/{event_id}/log") for event_id in event_ids]
    assert [response.status_code for response in responses] == (
        [200, 409] if new_type == "belt" else [200, 200]
    )


@pytest.mark.parametrize(
    ("subtype", "new_type", "expected", "combined", "outfit_count"),
    [
        ("puffer", "belt", None, 1, 1),
        ("handmade", "belt", "handmade", 1, 1),
        ("puffer", "coat", "puffer", 0, 2),
    ],
)
async def test_piece_type_card_regroups_outfits(
    api,
    db_session,
    session_maker,
    test_user,
    monkeypatch,
    subtype,
    new_type,
    expected,
    combined,
    outfit_count,
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    jacket = await two_outfits_apart_by_a_jacket(db_session, test_user)
    jacket.subtype = subtype
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["search_closet"].run({})
    result = await tools["offer_piece_action"].run(
        {"action": {"kind": "edit", "piece_id": str(jacket.id), "changes": {"type": new_type}}}
    )
    assert result["data"]["shown"]
    card = offered[0]["card"]
    assert card["action"]["changes"].get("subtype", subtype) == expected
    if expected is None:
        assert card["old_values"]["subtype"] == subtype
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    response = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    assert response.status_code == 200, response.text
    assert (response.json()["combined"], response.json()["split"]) == (combined, 0)
    outfits = list(await db_session.scalars(select(Outfit).where(Outfit.user_id == test_user.id)))
    assert len(outfits) == outfit_count
    assert (await api.get(f"/api/v1/items/{jacket.id}")).json()["subtype"] == expected


async def test_piece_note_card_keeps_prior_notes_out_of_chat_history(
    api, db_session, session_maker, test_user, closet, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    shirt = closet["shirt"]
    shirt.notes = "Earlier private note"
    await db_session.commit()
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["search_closet"].run({})
    result = await tools["offer_piece_action"].run(
        {"action": {"kind": "edit", "piece_id": str(shirt.id), "changes": {"notes": "New note"}}}
    )
    assert "Earlier private note" not in str(result)
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    assert (
        await api.patch(f"/api/v1/items/{shirt.id}", json={"notes": "Later private note"})
    ).status_code == 200
    refused = await api.post(f"/api/v1/chats/cards/{event_id}/log")
    assert refused.status_code == 409
    assert "private note" not in refused.text
    chat_id = await db_session.scalar(
        select(ChatTurn.chat_id).join(ChatEvent).where(ChatEvent.id == event_id)
    )
    store = ChatStore(session_maker)
    ref, _created = await store.accept(test_user.id, chat_id, uuid4(), "Continue")
    _kind, _saved, history = await store.claim(ref, uuid4())
    assert "private note" not in str(history)


async def test_fit_card_refuses_a_save_during_confirmation(
    api, db_session, session_maker, test_user, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    await FitProfileService(db_session).update(test_user.id, FitProfile(rev="new", neck=30))
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["offer_preference_change"].run(
        {"change": {"kind": "fit_measurement", "name": "neck", "value": 40, "unit": "cm"}}
    )
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": offered[0]["card"]}
    await db_session.commit()
    original_get = FitProfileService.get
    changed = False

    async def get_during_save(service, user_id):
        nonlocal changed
        profile = await original_get(service, user_id)
        if not changed:
            changed = True
            async with session_maker() as other:
                await FitProfileService(other).update(user_id, FitProfile(rev=profile.rev, neck=45))
        return profile

    monkeypatch.setattr(FitProfileService, "get", get_during_save)
    assert (await api.post(f"/api/v1/chats/cards/{event_id}/log")).status_code == 409
    assert (await api.get("/api/v1/users/me/preferences/fit-profile")).json()["neck"] == 45


@pytest.mark.parametrize("action", ["rate", "note", "not_today", "never", "remove_plan"])
async def test_outfit_action_card_applies_once_and_is_private(
    api, db_session, session_maker, test_user, closet, monkeypatch, action
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    day = get_user_today(test_user)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    wear = OutfitWear(user_id=test_user.id, outfit_id=outfit.id, local_date=day - timedelta(days=1))
    outfit.rating = 3
    wear.note = "Old note"
    db_session.add(wear)
    await db_session.commit()
    suggestion = await add_row(
        db_session, outfit, day, origin="manual" if action == "remove_plan" else "on_demand"
    )
    fields = {
        "rate": {"outfit_id": str(outfit.id), "rating": 4},
        "note": {"outfit_id": str(outfit.id), "wear_id": str(wear.id), "text": "Boots hurt"},
        "not_today": {"suggestion_id": str(suggestion.id), "day": day.isoformat()},
        "never": {"suggestion_id": str(suggestion.id)},
        "remove_plan": {"suggestion_id": str(suggestion.id), "day": day.isoformat()},
    }[action]
    event_id = await log_card(db_session, test_user, "outfit_action", [closet["shirt"].id])
    offered = []

    async def emit(payload, state):
        offered.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    arguments = {"action": {"kind": action, **fields}}
    refused = await tools["offer_outfit_action"].run(arguments)
    assert refused["reason"] == (
        "outfit_unavailable" if action in ("rate", "note") else "suggestion_unavailable"
    )
    lookup = "recent_wears" if action in ("rate", "note") else "suggestions_for_day"
    assert "data" in await tools[lookup].run({})
    result = await tools["offer_outfit_action"].run(arguments)
    assert result["data"]["shown"]
    card = offered[0]["card"]
    if action == "rate":
        assert card["old_rating"] == 3
    if action == "note":
        assert card["old_note"] == "Old note"
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": card}
    other = User(email=f"{uuid4()}@example.com", display_name="Other")
    db_session.add(other)
    await db_session.commit()
    foreign_id = await log_card(db_session, other, "outfit_action", [closet["shirt"].id])
    foreign = await db_session.get(ChatEvent, foreign_id)
    foreign.payload = event.payload
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event_id}/log"
    first, second = await asyncio.gather(api.post(path), api.post(path))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert (await api.get(f"/api/v1/chats/cards/{event_id}/result")).json() == first.json()
    assert (await api.post(f"/api/v1/chats/cards/{foreign_id}/log")).status_code == 404
    await db_session.refresh(outfit)
    await db_session.refresh(wear)
    await db_session.refresh(suggestion)
    if action == "rate":
        assert outfit.rating == 4
        outfit.rating = 2
        await db_session.commit()
        assert (await api.post(path)).json() == first.json()
        await db_session.refresh(outfit)
        assert outfit.rating == 2
    elif action == "note":
        assert wear.note == "Boots hurt"
        wear.note = "Later note"
        await db_session.commit()
        assert (await api.post(path)).json() == first.json()
        await db_session.refresh(wear)
        assert wear.note == "Later note"
    elif action == "never":
        assert outfit.never_at is not None
    else:
        assert suggestion.status == ("not_today" if action == "not_today" else "skipped")
    if action == "not_today":
        undone = await api.post(f"/api/v1/chats/cards/{event_id}/undo")
        assert undone.status_code == 200
        assert undone.json()["undone"] is True
        assert (await api.post(f"/api/v1/chats/cards/{event_id}/undo")).json() == undone.json()
        assert (await api.get(f"/api/v1/chats/cards/{event_id}/result")).json() == undone.json()
        await db_session.refresh(suggestion)
        assert suggestion.status in ("suggested", "viewed")
    if action == "remove_plan":
        old_plan = await add_row(
            db_session,
            outfit,
            day,
            origin="manual",
            proposed_items=proposal(closet, ["shirt", "jeans"]),
        )
        stale_id = await log_card(db_session, test_user, "outfit_action", [closet["shirt"].id])
        stale = await db_session.get(ChatEvent, stale_id)
        stale.payload = {
            "card": {
                **event.payload["card"],
                "action": {**event.payload["card"]["action"], "suggestion_id": str(old_plan.id)},
            }
        }
        await db_session.commit()
        new_plan = await add_row(
            db_session,
            outfit,
            day,
            origin="manual",
            proposed_items=proposal(closet, ["shirt", "jeans"]),
        )
        refused = await api.post(f"/api/v1/chats/cards/{stale_id}/log")
        assert refused.status_code == 409
        await db_session.refresh(new_plan)
        assert new_plan.status in ("suggested", "viewed")


@pytest.mark.parametrize(
    ("case", "action"),
    [
        ("rating", "rate"),
        ("never", "rate"),
        ("note", "note"),
        ("outfit_pieces", "rate"),
        ("suggestion_pieces", "not_today"),
        ("past_suggestion", "not_today"),
        ("past_plan", "remove_plan"),
        ("undo_again", "not_today"),
        ("undo_plan", "not_today"),
        ("undo_other_plan", "not_today"),
        ("undo_screen", "not_today"),
        ("rate_then_note", "rate"),
        ("note_then_rate", "note"),
        ("wear_pieces_rate", "rate"),
        ("wear_pieces_note", "note"),
    ],
)
async def test_outfit_action_refuses_changed_state(
    api, db_session, session_maker, test_user, closet, monkeypatch, case, action
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    day = get_user_today(test_user)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    wear = OutfitWear(
        user_id=test_user.id,
        outfit_id=outfit.id,
        local_date=day - timedelta(days=1),
        note="Old note",
    )
    outfit.rating = 3
    db_session.add(wear)
    await db_session.commit()
    if case.startswith("wear_pieces"):
        db_session.add(
            ItemHistory(
                item_id=closet["boots"].id,
                outfit_id=outfit.id,
                outfit_wear_id=wear.id,
                worn_at=wear.local_date,
            )
        )
        await db_session.commit()
    suggestion = await add_row(
        db_session,
        outfit,
        day,
        origin="manual" if case in ("past_plan", "undo_plan") else "on_demand",
    )
    if case == "undo_other_plan":
        another = await make_outfit(db_session, test_user, closet, ["boots"])
        other_plan = await add_row(db_session, another, day, origin="manual")
    fields_by_action = {
        "rate": {"outfit_id": str(outfit.id), "wear_id": str(wear.id), "rating": 4},
        "note": {"outfit_id": str(outfit.id), "wear_id": str(wear.id), "text": "New note"},
        "not_today": {"suggestion_id": str(suggestion.id), "day": str(day)},
        "remove_plan": {"suggestion_id": str(suggestion.id), "day": str(day)},
    }
    fields = fields_by_action[action]
    events = []

    async def emit(payload, state):
        events.append(payload)

    tools = bind_tools(session_maker, test_user.id, emit)
    await tools["recent_wears" if action in ("rate", "note") else "suggestions_for_day"].run({})
    assert (await tools["offer_outfit_action"].run({"action": {"kind": action, **fields}}))["data"][
        "shown"
    ]
    event_id = await log_card(db_session, test_user, "outfit_action", [closet["shirt"].id])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {"card": events[0]["card"]}
    await db_session.commit()
    path = f"/api/v1/chats/cards/{event_id}"
    if case.startswith("wear_pieces"):
        assert set(events[0]["card"]["piece_ids"]) == {str(closet["boots"].id)}
        assert (await api.post(f"{path}/log")).status_code == 200
        return
    if case in ("rate_then_note", "note_then_rate"):
        other_action = "note" if action == "rate" else "rate"
        assert (
            await tools["offer_outfit_action"].run(
                {"action": {"kind": other_action, **fields_by_action[other_action]}}
            )
        )["data"]["shown"]
        other_id = await log_card(db_session, test_user, "outfit_action", [])
        other_event = await db_session.get(ChatEvent, other_id)
        other_event.payload = {"card": events[1]["card"]}
        await db_session.commit()
        assert (await api.post(f"{path}/log")).status_code == 200
        second = await api.post(f"/api/v1/chats/cards/{other_id}/log")
        assert second.status_code == 200, second.text
        return
    if case.startswith("undo_"):
        assert (await api.post(f"{path}/log")).status_code == 200
        if case in ("undo_again", "undo_screen"):
            assert (
                await api.post(f"{SUGGESTIONS}/{suggestion.id}/not-today/undo")
            ).status_code == 200
            if case == "undo_again":
                assert (
                    await api.post(f"{SUGGESTIONS}/{suggestion.id}/not-today")
                ).status_code == 200
        elif case == "undo_plan":
            another = await make_outfit(db_session, test_user, closet, ["boots"])
            other_plan = await add_row(db_session, another, day, origin="manual")
        if case == "undo_screen":
            assert (await api.get(f"{path}/result")).json()["undone"] is True
            assert (await api.post(f"{path}/undo")).status_code == 409
            assert (await api.post(f"{SUGGESTIONS}/{suggestion.id}/wear")).status_code == 200
            assert (await api.get(f"{path}/result")).json()["undone"] is True
            chat_id = await db_session.scalar(
                select(ChatTurn.chat_id).join(ChatEvent).where(ChatEvent.id == event_id)
            )
            store = ChatStore(session_maker)
            ref, _ = await store.accept(test_user.id, chat_id, uuid4(), "Continue")
            _kind, _saved, history = await store.claim(ref, uuid4())
            assert "The person logged this card and then undid it." in history[1][1]
            return
        response = await api.post(f"{path}/undo")
        if case == "undo_other_plan":
            assert response.status_code == 200, response.text
            await db_session.refresh(suggestion)
            await db_session.refresh(other_plan)
            assert suggestion.status in ("suggested", "viewed")
            assert other_plan.status in ("suggested", "viewed")
            return
    else:
        if case == "rating":
            assert (
                await api.put(f"/api/v1/outfits/{outfit.id}/rating", json={"rating": 2})
            ).status_code == 200
        elif case == "never":
            outfit.never_at = datetime.now(UTC)
        elif case == "note":
            wear.note = "Later note"
        elif case == "outfit_pieces":
            link = await db_session.scalar(
                select(OutfitItem).where(
                    OutfitItem.outfit_id == outfit.id, OutfitItem.item_id == closet["shirt"].id
                )
            )
            link.item_id = closet["boots"].id
        elif case == "suggestion_pieces":
            suggestion.proposed_items = proposal(closet, ["boots"])
        else:
            monkeypatch.setattr(
                "app.api.chats.get_user_today", lambda user: day + timedelta(days=1)
            )
        await db_session.commit()
        response = await api.post(f"{path}/log")
    assert response.status_code == 409, response.text
    await db_session.refresh(outfit)
    await db_session.refresh(wear)
    await db_session.refresh(suggestion)
    assert outfit.rating == (2 if case == "rating" else 3)
    assert (outfit.never_at is not None) == (case == "never")
    assert wear.note == ("Later note" if case == "note" else "Old note")
    assert suggestion.status == (
        "not_today" if case in ("undo_again", "undo_plan") else "suggested"
    )
    if case == "undo_plan":
        await db_session.refresh(other_plan)
        assert other_plan.status in ("suggested", "viewed")


async def test_wear_chat_card_logs_once_after_concurrent_taps_and_undo(
    api, db_session, session_maker, test_user, closet, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    day = get_user_today(test_user) - timedelta(days=1)
    existing = await make_outfit(db_session, test_user, closet, ["shirt", "jeans", "socks"])
    closet["shirt"].is_archived = True
    closet["shirt"].status = ItemStatus.archived
    closet["jeans"].needs_wash = True
    event_id = await log_card(
        db_session, test_user, "wear", [closet["shirt"].id, closet["jeans"].id], day
    )
    path = f"/api/v1/chats/cards/{event_id}/log"
    first, second = await asyncio.gather(api.post(path), api.post(path))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert first.json()["already_logged"] is False
    assert first.json()["outfit_id"] == str(existing.id)
    wear_id = first.json()["wear_id"]
    wear_row = await db_session.get(OutfitWear, UUID(wear_id))
    assert wear_row.worn_with_modifications is False
    another_event = await log_card(
        db_session, test_user, "wear", [closet["shirt"].id, closet["jeans"].id], day
    )
    already = await api.post(f"/api/v1/chats/cards/{another_event}/log")
    assert already.status_code == 200, already.text
    assert already.json()["already_logged"] is True
    other_day = day - timedelta(days=1)
    screen_outfit = await make_outfit(db_session, test_user, closet, ["jeans"])
    screen_wear = await api.post(
        f"/api/v1/outfits/{screen_outfit.id}/wore", json={"date": other_day.isoformat()}
    )
    assert screen_wear.status_code == 200, screen_wear.text
    screen_event = await log_card(db_session, test_user, "wear", [closet["jeans"].id], other_day)
    same_wear = await api.post(f"/api/v1/chats/cards/{screen_event}/log")
    assert same_wear.status_code == 200, same_wear.text
    assert same_wear.json()["already_logged"] is True
    assert same_wear.json()["wear_id"] == screen_wear.json()["wear_id"]
    await make_outfit(
        db_session, test_user, closet, ["sweater", "boots"], status=OutfitStatus.rejected
    )
    rejected_event = await log_card(
        db_session,
        test_user,
        "wear",
        [closet["sweater"].id, closet["boots"].id],
        other_day - timedelta(days=1),
    )
    rejected = await api.post(f"/api/v1/chats/cards/{rejected_event}/log")
    assert rejected.status_code == 422
    today_event = await log_card(
        db_session, test_user, "wear", [closet["shirt"].id], get_user_today(test_user)
    )
    refused_today = await api.post(f"/api/v1/chats/cards/{today_event}/log")
    assert refused_today.status_code == 403
    undone = await api.post(f"/api/v1/wears/{wear_id}/undo", json={})
    assert undone.status_code == 200, undone.text
    reloaded = await api.get(f"/api/v1/chats/cards/{event_id}/result")
    assert reloaded.json()["undone"] is True
    chat_id = await db_session.scalar(
        select(ChatTurn.chat_id).join(ChatEvent).where(ChatEvent.id == event_id)
    )
    store = ChatStore(session_maker)
    ref, _created = await store.accept(test_user.id, chat_id, uuid4(), "Offer it again")
    _kind, _saved, history = await store.claim(ref, uuid4())
    assert "The person logged this card and then undid it." in history[1][1]
    retry = await api.post(path)
    assert retry.status_code == 200
    assert retry.json()["wear_id"] == wear_id
    assert (
        await db_session.scalar(
            select(func.count()).select_from(OutfitWear).where(OutfitWear.id == UUID(wear_id))
        )
        == 0
    )


async def test_wash_chat_card_logs_once_after_concurrent_taps_and_another_wear(
    api, db_session, test_user, closet, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    shirt = closet["shirt"]
    shirt.needs_wash = True
    closet["jeans"].name = None
    await db_session.commit()
    mixed = await log_card(db_session, test_user, "wash", [shirt.id, closet["jeans"].id])
    refused = await api.post(f"/api/v1/chats/cards/{mixed}/log")
    assert refused.status_code == 409
    assert refused.json()["detail"]["pieces"] == [closet["jeans"].type]
    await db_session.refresh(shirt)
    assert shirt.needs_wash
    event_id = await log_card(db_session, test_user, "wash", [shirt.id])
    path = f"/api/v1/chats/cards/{event_id}/log"
    first, second = await asyncio.gather(api.post(path), api.post(path))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    outfit = await make_outfit(db_session, test_user, closet, ["shirt"])
    wear = await api.post(
        f"/api/v1/outfits/{outfit.id}/wore", json={"date": get_user_today(test_user).isoformat()}
    )
    assert wear.status_code == 200, wear.text
    await db_session.refresh(shirt)
    shirt.needs_wash = True
    await db_session.commit()
    retry = await api.post(path)
    assert retry.status_code == 200
    assert retry.json() == first.json()
    reloaded = await api.get(f"/api/v1/chats/cards/{event_id}/result")
    assert reloaded.json() == first.json()
    await db_session.refresh(shirt)
    assert shirt.needs_wash
    assert (
        await db_session.scalar(
            select(func.count()).select_from(WashHistory).where(WashHistory.item_id == shirt.id)
        )
        == 1
    )


async def listed(api, day) -> list[dict]:
    response = await api.get(SUGGESTIONS, params={"date": day.isoformat()})
    assert response.status_code == 200, response.text
    return response.json()


OUTFIT_FIELDS = ("name", "saved_at", "rating", "status", "updated_at", "notes", "never_at")


async def outfit_fields(db, outfit_id):
    row = await db.execute(
        select(*(getattr(Outfit, name) for name in OUTFIT_FIELDS)).where(Outfit.id == outfit_id)
    )
    return tuple(row.one())


async def count(db, model, user_id):
    owned = (
        UserFeedback.outfit_id.in_(select(Outfit.id).where(Outfit.user_id == user_id))
        if model is UserFeedback
        else model.user_id == user_id
    )
    return await db.scalar(select(func.count()).select_from(model).where(owned))


async def test_plans_an_outfit_for_a_future_day(api, db_session, test_user, closet):
    outfit = await make_outfit(
        db_session,
        test_user,
        closet,
        ["shirt", "jeans", "sneakers"],
        name="Desk day",
        notes="Roll the sleeves",
        rating=4,
        saved_at=datetime(2026, 1, 2, tzinfo=UTC),
        status=OutfitStatus.rejected,
    )
    before = await outfit_fields(db_session, outfit.id)
    day = get_user_today(test_user) + timedelta(days=4)

    body = await planned(api, outfit, day)

    assert body["outfit_id"] == str(outfit.id)
    assert (body["origin"], body["status"], body["occasion"]) == ("manual", "suggested", "work")
    assert body["suggested_for"] == day.isoformat()
    assert body["proposed_items"] == [
        {"item_id": str(closet[name].id), "layer_type": layer, "position": position}
        for position, (name, layer) in enumerate(
            [("shirt", "base"), ("jeans", None), ("sneakers", None)]
        )
    ]
    assert await outfit_fields(db_session, outfit.id) == before
    assert await count(db_session, Outfit, test_user.id) == 1
    for model in (UserFeedback, OutfitPerformance, ItemPairScore):
        assert await count(db_session, model, test_user.id) == 0
    cards = (
        await api.get(SUGGESTIONS, params={"date": day.isoformat(), "with_outfits": True})
    ).json()
    assert [(card["id"], card["outfit"]["id"]) for card in cards] == [(body["id"], str(outfit.id))]


async def test_range_shows_future_plans_with_their_outfits(api, db_session, test_user, closet):
    first = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    second = await make_outfit(db_session, test_user, closet, ["sweater", "jeans"])
    today = get_user_today(test_user)
    plans = [
        await planned(api, first, today + timedelta(days=2)),
        await planned(api, second, today + timedelta(days=6)),
    ]

    response = await api.get(
        SUGGESTIONS,
        params={
            "date_from": today.isoformat(),
            "date_to": (today + timedelta(days=6)).isoformat(),
            "with_outfits": True,
        },
    )

    assert response.status_code == 200, response.text
    assert [(row["id"], row["origin"], row["outfit"]["id"]) for row in response.json()] == [
        (plans[0]["id"], "manual", str(first.id)),
        (plans[1]["id"], "manual", str(second.id)),
    ]


@pytest.mark.parametrize(
    ("offset", "plan_status", "read_status"),
    [(-1, 422, None), (0, 201, None), (1, None, 200), (366, 201, 200), (367, 422, 422)],
)
async def test_plan_and_day_read_date_bounds(
    api, db_session, test_user, closet, offset, plan_status, read_status
):
    day = get_user_today(test_user) + timedelta(days=offset)
    if plan_status is not None:
        outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
        response = await plan(api, outfit, day)
        assert response.status_code == plan_status, response.text
        assert await count(db_session, OutfitSuggestion, test_user.id) == (plan_status == 201)
    if read_status is not None:
        response = await api.get(SUGGESTIONS, params={"date": day.isoformat()})
        assert response.status_code == read_status, response.text


@contextmanager
def _clock(instant: datetime):
    with patch("app.utils.timezone.datetime") as mock_datetime:
        mock_datetime.now.return_value = instant
        yield


async def test_today_is_the_persons_own_day(api, db_session, test_user, closet):
    test_user.timezone = "Pacific/Kiritimati"
    await db_session.commit()
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    late_utc = datetime(2026, 10, 22, 23, tzinfo=UTC)

    with _clock(late_utc):
        yesterday_there = await plan(api, outfit, late_utc.date())
        today_there = await plan(api, outfit, late_utc.date() + timedelta(days=1))

    assert (yesterday_there.status_code, today_there.status_code) == (422, 201)


@pytest.mark.parametrize("whose", ["missing", "someone_elses"])
async def test_plan_needs_the_callers_outfit(api, db_session, test_user, whose):
    outfit_id = uuid4()
    if whose == "someone_elses":
        other = User(external_id=str(uuid4()), email=f"{uuid4()}@example.com", display_name="Other")
        db_session.add(other)
        await db_session.flush()
        db_session.add(Outfit(id=outfit_id, user_id=other.id, occasion="casual"))
        await db_session.commit()

    response = await api.post(
        PLAN, json={"outfit_id": str(outfit_id), "date": get_user_today(test_user).isoformat()}
    )

    assert response.status_code == 404, response.text
    assert response.json()["detail"]["error_code"] == "OUTFIT_NOT_FOUND"


async def test_plan_follows_a_merged_outfit(api, db_session, test_user, closet):
    survivor = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    merged_id = uuid4()
    db_session.add(
        OutfitIdMap(old_outfit_id=merged_id, new_outfit_id=survivor.id, user_id=test_user.id)
    )
    await db_session.commit()

    response = await api.post(
        PLAN, json={"outfit_id": str(merged_id), "date": get_user_today(test_user).isoformat()}
    )

    assert response.status_code == 201, response.text
    assert response.json()["outfit_id"] == str(survivor.id)


@pytest.mark.parametrize(
    ("reason", "status", "error_code"),
    [
        ("unowned", 403, "OUTFIT_ITEM_OWNERSHIP"),
        ("archived", 403, "OUTFIT_ITEM_OWNERSHIP"),
        ("never", 409, "OUTFIT_MARKED_NEVER"),
        ("never_pieces", 409, "OUTFIT_MARKED_NEVER"),
        ("worn_day", 409, "DAY_LOGGED"),
    ],
)
async def test_refused_plan_writes_nothing(
    api, db_session, test_user, closet, reason, status, error_code
):
    today = get_user_today(test_user)
    standing = await make_outfit(db_session, test_user, closet, ["sweater", "boots"])
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    await planned(api, standing, today)
    if reason == "unowned":
        db_session.add(ItemPurchase(item_id=closet["shirt"].id))
    elif reason == "archived":
        closet["shirt"].is_archived = True
    elif reason == "never":
        outfit.never_at = datetime.now(UTC)
    elif reason == "never_pieces":
        # The posted outfit keeps a key of its own, so only its pieces match the banned one.
        outfit.identity_key = str(outfit.id)
        await db_session.commit()
        await make_outfit(
            db_session, test_user, closet, ["shirt", "jeans"], never_at=datetime.now(UTC)
        )
    else:
        worn = await api.post(f"/api/v1/outfits/{standing.id}/wore", json={"date": str(today)})
        assert worn.status_code == 200, worn.text
    await db_session.commit()
    before = {
        row.id: (row.status, row.updated_at)
        for row in (await rows_for(db_session, test_user.id)).values()
    }

    response = await plan(api, outfit, today)

    assert response.status_code == status, response.text
    assert response.json()["detail"]["error_code"] == error_code
    assert response.json()["detail"]["message"]
    after = await rows_for(db_session, test_user.id)
    assert {row.id: (row.status, row.updated_at) for row in after.values()} == before


async def test_a_day_holds_one_plan(api, db_session, test_user, closet):
    day = get_user_today(test_user) + timedelta(days=3)
    first = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    second = await make_outfit(db_session, test_user, closet, ["sweater", "jeans"])
    built = await add_row(db_session, second, day, origin="manual", status="viewed")
    offered = await add_row(db_session, second, day)
    other_day = await add_row(db_session, second, day + timedelta(days=1), origin="manual")

    one = await planned(api, first, day)
    assert await statuses(db_session, test_user.id, built, offered, other_day) == [
        "skipped",
        "suggested",
        "suggested",
    ]
    assert (await rows_for(db_session, test_user.id))[built.id].responded_at is None

    written = {
        row.id: (row.status, row.updated_at)
        for row in (await rows_for(db_session, test_user.id)).values()
    }
    assert (await planned(api, first, day))["id"] == one["id"]
    again = await rows_for(db_session, test_user.id)
    assert {row.id: (row.status, row.updated_at) for row in again.values()} == written

    two = await planned(api, second, day)
    three = await planned(api, first, day)
    assert len({one["id"], two["id"], three["id"]}) == 3
    assert [
        str(row.id)
        for row in (await rows_for(db_session, test_user.id, day)).values()
        if row.origin == "manual" and row.status == "suggested"
    ] == [three["id"]]


async def test_replanning_an_edited_outfit_takes_its_pieces(api, db_session, test_user, closet):
    day = get_user_today(test_user) + timedelta(days=3)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    old = await planned(api, outfit, day)
    db_session.add(OutfitItem(outfit_id=outfit.id, item_id=closet["socks"].id, position=2))
    await db_session.commit()

    new = await planned(api, outfit, day)

    assert new["id"] != old["id"]
    assert [piece["item_id"] for piece in new["proposed_items"]] == [
        str(closet[name].id) for name in ("shirt", "jeans", "socks")
    ]
    assert [row["id"] for row in await listed(api, day)] == [new["id"]]


async def test_day_read_lists_plans_first_and_a_planned_outfit_once(
    api, db_session, test_user, closet
):
    day = get_user_today(test_user) + timedelta(days=2)
    older, newer, scheduled, offered = [
        await make_outfit(db_session, test_user, closet, names)
        for names in (
            ["shirt", "jeans"],
            ["sweater", "jeans"],
            ["shirt", "jeans", "boots"],
            ["sweater", "jeans", "boots"],
        )
    ]
    first_made = datetime(2026, 1, 1, tzinfo=UTC)
    minute = timedelta(minutes=1)
    offered_row = await add_row(db_session, offered, day, created_at=first_made)
    # Two options of an outfit nobody planned stay two cards, as sock variants do.
    variant = await add_row(db_session, offered, day, created_at=first_made + minute)
    await add_row(db_session, older, day, origin="scheduled", created_at=first_made)
    older_row = await add_row(db_session, older, day, origin="manual", created_at=first_made)
    newer_row = await add_row(
        db_session, newer, day, origin="manual", created_at=first_made + minute
    )
    scheduled_row = await add_row(
        db_session, scheduled, day, origin="scheduled", created_at=first_made + 2 * minute
    )

    assert [row["id"] for row in await listed(api, day)] == [
        str(row.id) for row in (newer_row, older_row, scheduled_row, offered_row, variant)
    ]


async def test_skipping_a_future_plan_removes_it_and_teaches_nothing(
    api, db_session, test_user, closet
):
    day = get_user_today(test_user) + timedelta(days=30)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    body = await planned(api, outfit, day)
    before = await outfit_fields(db_session, outfit.id)

    for _ in range(2):
        response = await api.post(f"{SUGGESTIONS}/{body['id']}/skip")
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "skipped"

    assert await listed(api, day) == []
    await LearningService(db_session).process_feedback(outfit.id, test_user.id)
    for model in (UserFeedback, OutfitPerformance, ItemPairScore):
        assert await count(db_session, model, test_user.id) == 0
    assert await outfit_fields(db_session, outfit.id) == before


async def test_not_today_on_a_plan_passes_on_the_outfits_other_rows(
    api, db_session, test_user, closet
):
    day = get_user_today(test_user) + timedelta(days=1)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    other = await make_outfit(db_session, test_user, closet, ["sweater", "jeans"])
    made = datetime(2026, 1, 1, tzinfo=UTC)
    row = await add_row(db_session, outfit, day, origin="manual", created_at=made)
    hidden = await add_row(db_session, outfit, day, created_at=made + timedelta(minutes=1))
    kept = await add_row(db_session, other, day, created_at=made)
    later = await add_row(db_session, outfit, day + timedelta(days=1))
    assert str(hidden.id) not in [card["id"] for card in await listed(api, day)]

    response = await api.post(f"{SUGGESTIONS}/{row.id}/not-today")

    assert response.status_code == 200, response.text
    assert await statuses(db_session, test_user.id, row, hidden, later) == [
        "not_today",
        "skipped",
        "suggested",
    ]
    assert (await rows_for(db_session, test_user.id))[hidden.id].responded_at is None
    assert [card["id"] for card in await listed(api, day)] == [str(kept.id)]

    undone = await api.post(f"{SUGGESTIONS}/{row.id}/not-today/undo")

    assert undone.status_code == 200, undone.text
    assert await statuses(db_session, test_user.id, hidden) == ["skipped"]
    assert sorted(card["id"] for card in await listed(api, day)) == sorted(
        [str(row.id), str(kept.id)]
    )


async def test_a_plan_expires_after_its_day(
    api, session_maker, db_session, test_user, closet, monkeypatch
):
    tomorrow = get_user_today(test_user) + timedelta(days=1)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    body = await planned(api, outfit, tomorrow)
    worker_now = datetime.combine(tomorrow + timedelta(days=1), time(12), tzinfo=UTC)

    class WorkerClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return worker_now.astimezone(tz)

    monkeypatch.setattr("app.workers.worker.datetime", WorkerClock)
    await expire_old_suggestions({"db_session_factory": session_maker})

    assert [row.status for row in (await rows_for(db_session, test_user.id)).values()] == [
        "expired"
    ]
    assert body["status"] == "suggested"


async def _blocked_by(session_maker, holder_pid) -> bool:
    async with session_maker() as probe:
        return await probe.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                "WHERE CAST(:holder AS integer) = ANY(pg_blocking_pids(pid)))"
            ),
            {"holder": holder_pid},
        )


async def test_two_plans_at_once_leave_one_open(api, session_maker, db_session, test_user, closet):
    day = get_user_today(test_user) + timedelta(days=2)
    first = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    second = await make_outfit(db_session, test_user, closet, ["sweater", "jeans"])
    writers = []
    original = SuggestionService.record

    async def held(service, *args, **kwargs):
        writers.append(service.db.info["pid"])
        if len(writers) == 1:
            # Hold the first write until the other call waits on it or gets this far too.
            while len(writers) == 1 and not await _blocked_by(session_maker, writers[0]):
                await asyncio.sleep(0.01)
        return await original(service, *args, **kwargs)

    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        with patch.object(SuggestionService, "record", held):
            responses = await asyncio.gather(plan(api, first, day), plan(api, second, day))

    assert [response.status_code for response in responses] == [201, 201]
    assert sorted(
        row.status for row in (await rows_for(db_session, test_user.id, day)).values()
    ) == ["skipped", "suggested"]


async def while_blocked(session_maker, pid, call):
    """Whether the call waited on the holder before finishing."""
    while not call.done():
        if await _blocked_by(session_maker, pid):
            return True
        await asyncio.sleep(0.01)
    return False


async def test_piece_card_allows_another_write_holding_a_user_key_share(
    api, session_maker, db_session, test_user, closet, monkeypatch
):
    monkeypatch.setattr(get_settings(), "chat_enabled", True)
    piece = closet["shirt"]
    event_id = await log_card(db_session, test_user, "wear", [])
    event = await db_session.get(ChatEvent, event_id)
    event.payload = {
        "card": {
            "version": 1,
            "kind": "piece_action",
            "action": {"kind": "favorite", "piece_id": str(piece.id), "value": True},
            "old_values": {"favorite": False},
        }
    }
    await db_session.commit()
    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        async with session_maker() as holder:
            pid = await holder.scalar(text("SELECT pg_backend_pid()"))
            await holder.execute(
                select(User.id)
                .where(User.id == test_user.id)
                .with_for_update(read=True, key_share=True)
            )
            call = asyncio.create_task(api.post(f"/api/v1/chats/cards/{event_id}/log"))
            blocked = await while_blocked(session_maker, pid, call)
            await holder.commit()
        response = await call
    assert not blocked
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("writer", ["plan", "undo_not_today"])
async def test_a_day_writer_waits_for_the_days_other_writers(
    api, session_maker, db_session, test_user, closet, writer
):
    day = get_user_today(test_user) + timedelta(days=2)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    if writer == "undo_not_today":
        row = await planned(api, outfit, day)
        assert (await api.post(f"{SUGGESTIONS}/{row['id']}/not-today")).status_code == 200

    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        async with session_maker() as holder:
            pid = await holder.scalar(text("SELECT pg_backend_pid()"))
            await WearService(holder).lock_day(test_user.id, day)
            call = asyncio.create_task(
                plan(api, outfit, day)
                if writer == "plan"
                else api.post(f"{SUGGESTIONS}/{row['id']}/not-today/undo")
            )
            blocked = await while_blocked(session_maker, pid, call)
            await holder.commit()
        response = await call

    assert blocked
    assert response.status_code == (201 if writer == "plan" else 200), response.text


def row_lock(row_id):
    return select(OutfitSuggestion.id).where(OutfitSuggestion.id == UUID(str(row_id)))


async def takes_the_older_row_first(session_maker, older_id, newer_id, request):
    """Run the request against a writer that holds the older row and then wants the newer."""
    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        async with session_maker() as holder:
            pid = await holder.scalar(text("SELECT pg_backend_pid()"))
            await holder.execute(row_lock(older_id).with_for_update())
            call = asyncio.create_task(request())
            blocked = await while_blocked(session_maker, pid, call)
            try:
                await holder.execute(row_lock(newer_id).with_for_update(nowait=True))
                newer_row_free = True
            except DBAPIError:
                newer_row_free = False
            await holder.rollback()
        response = await call

    assert blocked and newer_row_free
    assert response.status_code == 200, response.text


async def test_not_today_on_a_plan_locks_rows_oldest_first(
    api, session_maker, db_session, test_user, closet
):
    day = get_user_today(test_user) + timedelta(days=1)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    made = datetime(2026, 1, 1, tzinfo=UTC)
    older = await add_row(db_session, outfit, day, created_at=made)
    pressed = await add_row(
        db_session, outfit, day, origin="manual", created_at=made + timedelta(minutes=1)
    )

    await takes_the_older_row_first(
        session_maker,
        older.id,
        pressed.id,
        lambda: api.post(f"{SUGGESTIONS}/{pressed.id}/not-today"),
    )


async def test_undoing_a_wear_locks_rows_oldest_first(
    api, session_maker, db_session, test_user, closet
):
    today = get_user_today(test_user)
    worn = await make_outfit(db_session, test_user, closet, ["sweater", "boots"])
    other = await make_outfit(db_session, test_user, closet, ["shirt", "sneakers"])
    # The wear skips the older row, and the plan built afterwards is newer and open.
    older = await add_row(db_session, other, today)
    await wear(api, worn, today)
    newer = await build_plan(api, db_session, test_user, closet, ["shirt", "jeans"], today)

    await takes_the_older_row_first(
        session_maker,
        older.id,
        newer,
        lambda: api.post(f"/api/v1/outfits/{worn.id}/undo-wear", json={}),
    )


@pytest.mark.parametrize(
    "writer", ["delete", "bulk_delete", "delete_saved_look", "accept", "reject", "skip"]
)
async def test_a_writer_waits_for_the_persons_other_writes(
    api, session_maker, db_session, test_user, closet, writer
):
    saved_look = {"inspiration": {"items": [], "slots": []}}
    outfit = await make_outfit(
        db_session,
        test_user,
        closet,
        ["shirt", "jeans"],
        ai_raw_response=saved_look if writer == "delete_saved_look" else None,
    )
    await add_row(db_session, outfit, get_user_today(test_user))
    requests = {
        "delete": lambda: api.delete(f"/api/v1/outfits/{outfit.id}"),
        "bulk_delete": lambda: api.post(
            "/api/v1/outfits/bulk/delete", json={"outfit_ids": [str(outfit.id)]}
        ),
        "delete_saved_look": lambda: api.delete(f"/api/v1/inspiration/{outfit.id}"),
        "accept": lambda: api.post(f"/api/v1/outfits/{outfit.id}/accept"),
        "reject": lambda: api.post(f"/api/v1/outfits/{outfit.id}/reject"),
        "skip": lambda: api.post(f"/api/v1/outfits/{outfit.id}/skip"),
    }

    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        async with session_maker() as holder:
            pid = await holder.scalar(text("SELECT pg_backend_pid()"))
            await WearService(holder).begin(test_user)
            call = asyncio.create_task(requests[writer]())
            blocked = await while_blocked(session_maker, pid, call)
            await holder.commit()
        response = await call

    assert blocked
    assert response.status_code in (200, 204), response.text


async def test_reading_a_day_waits_for_no_row(api, session_maker, db_session, test_user, closet):
    today = get_user_today(test_user)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    taken = await add_row(db_session, outfit, today)
    free = await add_row(db_session, outfit, today)

    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        async with session_maker() as holder:
            pid = await holder.scalar(text("SELECT pg_backend_pid()"))
            await holder.execute(row_lock(taken.id).with_for_update())
            call = asyncio.create_task(api.get(SUGGESTIONS))
            blocked = await while_blocked(session_maker, pid, call)
            await holder.rollback()
        response = await call

    assert not blocked
    assert response.status_code == 200, response.text
    assert await statuses(db_session, test_user.id, taken, free) == ["suggested", "viewed"]


async def test_the_nightly_expiry_waits_for_no_row(session_maker, db_session, test_user, closet):
    yesterday = get_user_today(test_user) - timedelta(days=1)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    taken = await add_row(db_session, outfit, yesterday)
    free = await add_row(db_session, outfit, yesterday)

    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        async with session_maker() as holder:
            pid = await holder.scalar(text("SELECT pg_backend_pid()"))
            await holder.execute(row_lock(taken.id).with_for_update())
            job = asyncio.create_task(expire_old_suggestions({"db_session_factory": session_maker}))
            blocked = await while_blocked(session_maker, pid, job)
            await holder.rollback()
        await job

    assert not blocked
    assert await statuses(db_session, test_user.id, taken, free) == ["suggested", "expired"]


async def test_builds_wear_takes_the_day_before_the_outfit(
    api, session_maker, db_session, test_user, closet
):
    today = get_user_today(test_user)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    body = {
        "items": [str(closet[name].id) for name in ("shirt", "jeans")],
        "occasion": "casual",
        "mark_worn": True,
    }

    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        async with session_maker() as holder:
            pid = await holder.scalar(text("SELECT pg_backend_pid()"))
            await WearService(holder).lock_day(test_user.id, today)
            call = asyncio.create_task(api.post("/api/v1/outfits/studio", json=body))
            blocked = await while_blocked(session_maker, pid, call)
            # What storing a suggestion of this outfit needs, while holding the day.
            try:
                await holder.execute(
                    select(Outfit.id)
                    .where(Outfit.id == outfit.id)
                    .with_for_update(read=True, key_share=True, nowait=True)
                )
                outfit_free = True
            except DBAPIError:
                outfit_free = False
            await holder.rollback()
        response = await call

    assert blocked and outfit_free
    assert response.status_code == 201, response.text


async def test_a_selfie_confirm_takes_the_day_before_it_stores_the_outfit(
    api, session_maker, db_session, test_user, closet
):
    today = get_user_today(test_user)
    ids = [closet[name].id for name in ("shirt", "jeans")]
    key = await SuggestionService(db_session).identity_key_for_items(test_user.id, ids, uuid4())
    await db_session.commit()
    body = {"request_id": str(uuid4()), "item_ids": [str(item_id) for item_id in ids]}

    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        async with session_maker() as holder:
            pid = await holder.scalar(text("SELECT pg_backend_pid()"))
            await WearService(holder).lock_day(test_user.id, today)
            call = asyncio.create_task(api.post("/api/v1/selfie/confirm", json=body))
            blocked = await while_blocked(session_maker, pid, call)
            # Generating the day's options stores these pieces while it holds the day. If the
            # confirm had stored them already, the two would deadlock here.
            holder.add(Outfit(user_id=test_user.id, occasion="casual", identity_key=key))
            await holder.flush()
            await holder.rollback()
        response = await call

    assert blocked
    assert response.status_code == 200, response.text


async def open_plan_ids(db, user_id, day) -> list[str]:
    return [
        str(row.id)
        for row in (await rows_for(db, user_id, day)).values()
        if row.origin == "manual" and row.status in ("suggested", "viewed")
    ]


async def test_undoing_a_not_today_leaves_one_plan(api, db_session, test_user, closet):
    day = get_user_today(test_user) + timedelta(days=2)
    first = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    second = await make_outfit(db_session, test_user, closet, ["sweater", "jeans"])
    old = await planned(api, first, day)
    assert (await api.post(f"{SUGGESTIONS}/{old['id']}/not-today")).status_code == 200
    new = await planned(api, second, day)

    undone = await api.post(f"{SUGGESTIONS}/{old['id']}/not-today/undo")

    assert undone.status_code == 200, undone.text
    assert await open_plan_ids(db_session, test_user.id, day) == [old["id"]]
    passed = (await rows_for(db_session, test_user.id))[UUID(new["id"])]
    assert (passed.status, passed.responded_at) == ("skipped", None)


async def undo_wear(api, outfit_id):
    response = await api.post(f"/api/v1/outfits/{outfit_id}/undo-wear", json={})
    assert response.status_code == 200, response.text


async def wear(api, outfit, day):
    response = await api.post(f"/api/v1/outfits/{outfit.id}/wore", json={"date": str(day)})
    assert response.status_code == 200, response.text


async def build_plan(api, db, user, closet, names, day) -> str:
    """A plan as Build's "Plan for a day" writes it; it leaves the day's other plans open."""
    before = await open_plan_ids(db, user.id, day)
    response = await api.post(
        "/api/v1/outfits/studio",
        json={
            "items": [str(closet[name].id) for name in names],
            "occasion": "casual",
            "scheduled_for": str(day),
        },
    )
    assert response.status_code == 201, response.text
    (added,) = set(await open_plan_ids(db, user.id, day)) - set(before)
    return added


@pytest.mark.parametrize("built", ["before_the_wear", "after_the_wear"])
async def test_undoing_a_wear_and_builds_plans(api, db_session, test_user, closet, built):
    today = get_user_today(test_user)
    worn = await make_outfit(db_session, test_user, closet, ["sweater", "boots"])
    if built == "after_the_wear":
        await wear(api, worn, today)
    older = await build_plan(api, db_session, test_user, closet, ["shirt", "jeans"], today)
    newer = await build_plan(api, db_session, test_user, closet, ["shirt", "boots"], today)
    if built == "before_the_wear":
        await wear(api, worn, today)

    await undo_wear(api, worn.id)

    # Only plans the undo itself reopens are cut down to one.
    expected = [newer] if built == "before_the_wear" else [older, newer]
    assert sorted(await open_plan_ids(db_session, test_user.id, today)) == sorted(expected)


async def test_an_outfit_deleted_during_its_plan_stays_deleted(
    api, session_maker, db_session, test_user, closet
):
    day = get_user_today(test_user) + timedelta(days=2)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    original = SuggestionService.plan
    deletes = []

    async def held(service, *args):
        pid = service.db.info["pid"]
        deletes.append(asyncio.create_task(api.delete(f"/api/v1/outfits/{outfit.id}")))
        while not deletes[0].done() and not await _blocked_by(session_maker, pid):
            await asyncio.sleep(0.01)
        return await original(service, *args)

    async with asyncio.timeout(TEST_HANG_CEILING_SECONDS):
        with patch.object(SuggestionService, "plan", held):
            response = await plan(api, outfit, day)
        deleted = await deletes[0]

    assert (response.status_code, deleted.status_code) == (201, 204)
    assert await count(db_session, Outfit, test_user.id) == 0
    assert await count(db_session, OutfitSuggestion, test_user.id) == 0


async def test_a_plan_is_not_one_of_the_days_options(
    api, db_session, test_user, closet, day_generation, forecast
):
    await prepare(db_session, test_user)
    day = get_user_today(test_user) + timedelta(days=7)
    outfit = await make_outfit(db_session, test_user, closet, ["sweater", "boots"])
    body = await planned(api, outfit, day)
    forecast(None, day)

    response = await api.post(
        "/api/v1/outfits/suggest-options", json={"date": day.isoformat(), "occasion": "casual"}
    )

    assert response.status_code == 200, response.text
    assert [call["count"] for call in day_generation] == [3]
    assert str(outfit.id) not in [option["id"] for option in response.json()]
    assert (await listed(api, day))[0]["id"] == body["id"]


async def test_a_plan_does_not_hold_back_the_three_star_fallback(api, db_session, test_user, items):
    fallback = await previous_outfit(db_session, test_user, items, [1, 2, 3])
    fallback.rating = 3
    standing = await previous_outfit(db_session, test_user, items, [6, 2, 3])
    await db_session.commit()
    await planned(api, standing, get_user_today(test_user))

    (offered,) = await generate(db_session, test_user, items, [[1, 2, 3]])

    assert offered.id == fallback.id


@pytest.mark.parametrize(("rating", "plan_rating"), [(3, None), (4, None), (3, 3)])
async def test_the_planned_outfit_does_not_fill_the_day(
    api, db_session, test_user, items, rating, plan_rating
):
    other = await previous_outfit(db_session, test_user, items, [1, 2, 3])
    other.rating = rating
    standing = await previous_outfit(db_session, test_user, items, [6, 2, 3])
    standing.rating = plan_rating
    await db_session.commit()
    await planned(api, standing, get_user_today(test_user))

    options = await generate(db_session, test_user, items, [[6, 2, 3, 5], [1, 2, 3]], fill_day=True)

    assert [option.id for option in options] == [other.id]


async def other_socks(db, user, closet) -> None:
    closet["other_socks"] = ClothingItem(
        id=uuid4(),
        user_id=user.id,
        type="socks",
        image_path="test/other_socks.jpg",
        status=ItemStatus.ready,
        primary_color="red",
    )
    db.add(closet["other_socks"])
    await db.commit()


async def plan_card(api, outfit, day, card_id):
    return await api.post(
        PLAN,
        json={"outfit_id": str(outfit.id), "date": day.isoformat(), "suggestion_id": str(card_id)},
    )


def ids(closet, *names) -> set[str]:
    return {str(closet[name].id) for name in names}


def pieces_of(row) -> set[str]:
    return {piece["item_id"] for piece in row.proposed_items}


async def test_planning_a_suggestion_keeps_its_pieces(api, db_session, test_user, closet):
    today = get_user_today(test_user)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    offered = await add_row(
        db_session, outfit, today, proposed_items=proposal(closet, ["shirt", "jeans", "socks"])
    )

    first = await plan_card(api, outfit, today, offered.id)
    again = await plan_card(api, outfit, today, offered.id)

    assert first.status_code == 201, first.text
    assert again.json()["id"] == first.json()["id"]
    rows = await rows_for(db_session, test_user.id)
    assert set(rows) == {offered.id, UUID(first.json()["id"])}
    assert pieces_of(rows[UUID(first.json()["id"])]) == ids(closet, "shirt", "jeans", "socks")
    # The card stays open behind the plan, and comes back when the plan is removed.
    assert rows[offered.id].status in ("suggested", "viewed")
    shown = await api.get(SUGGESTIONS, params={"date": str(today), "with_outfits": "true"})
    assert [row["id"] for row in shown.json()] == [first.json()["id"]]
    assert {item["id"] for item in shown.json()[0]["outfit"]["items"]} == ids(
        closet, "shirt", "jeans", "socks"
    )

    worn = await api.post(f"{SUGGESTIONS}/{first.json()['id']}/wear")

    assert worn.status_code == 200, worn.text
    logged = await db_session.scalars(
        select(ItemHistory.item_id).where(ItemHistory.outfit_id == outfit.id)
    )
    assert {str(item_id) for item_id in logged} == ids(closet, "shirt", "jeans", "socks")


async def test_another_card_of_the_outfit_replaces_the_plans_pieces(
    api, db_session, test_user, closet
):
    today = get_user_today(test_user)
    await other_socks(db_session, test_user, closet)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    grey, red = [
        await add_row(
            db_session, outfit, today, proposed_items=proposal(closet, ["shirt", "jeans", socks])
        )
        for socks in ("socks", "other_socks")
    ]
    first = await plan_card(api, outfit, today, grey.id)

    second = await plan_card(api, outfit, today, red.id)

    assert second.status_code == 201, second.text
    rows = await rows_for(db_session, test_user.id)
    assert rows[UUID(first.json()["id"])].status == "skipped"
    assert await open_plan_ids(db_session, test_user.id, today) == [second.json()["id"]]
    assert pieces_of(rows[UUID(second.json()["id"])]) == ids(
        closet, "shirt", "jeans", "other_socks"
    )

    # Without a card the plan takes the outfit's own pieces, as from Your outfits.
    stored = await planned(api, outfit, today)

    rows = await rows_for(db_session, test_user.id)
    assert pieces_of(rows[UUID(stored["id"])]) == ids(closet, "shirt", "jeans")


@pytest.mark.parametrize("wrong", ["missing", "someone_elses", "another_outfit", "another_day"])
async def test_plan_refuses_a_card_that_is_not_this_outfits_and_days(
    api, db_session, test_user, closet, wrong
):
    today = get_user_today(test_user)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    card_id = uuid4()
    if wrong == "someone_elses":
        other = User(external_id=str(uuid4()), email=f"{uuid4()}@example.com", display_name="Other")
        db_session.add(other)
        await db_session.flush()
        db_session.add(
            OutfitSuggestion(
                id=card_id,
                user_id=other.id,
                outfit_id=outfit.id,
                suggested_for=today,
                origin="on_demand",
                proposed_items=proposal(closet, ["shirt", "jeans"]),
            )
        )
        await db_session.commit()
    elif wrong == "another_outfit":
        second = await make_outfit(db_session, test_user, closet, ["sweater", "jeans"])
        card_id = (await add_row(db_session, second, today)).id
    elif wrong == "another_day":
        card_id = (await add_row(db_session, outfit, today + timedelta(days=1))).id
    before = set(await rows_for(db_session, test_user.id))

    response = await plan_card(api, outfit, today, card_id)

    assert response.status_code == 404, response.text
    assert response.json()["detail"]["error_code"] == "SUGGESTION_NOT_FOUND"
    assert set(await rows_for(db_session, test_user.id)) == before


@pytest.mark.parametrize(
    ("reason", "status", "error_code"),
    [
        ("unowned", 403, "OUTFIT_ITEM_OWNERSHIP"),
        ("archived", 403, "OUTFIT_ITEM_OWNERSHIP"),
        ("never", 409, "OUTFIT_MARKED_NEVER"),
    ],
)
async def test_a_cards_own_pieces_are_checked(
    api, db_session, test_user, closet, reason, status, error_code
):
    today = get_user_today(test_user)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans"])
    # A card from before the outfit was edited, so its pieces are not the stored ones.
    offered = await add_row(
        db_session, outfit, today, proposed_items=proposal(closet, ["sweater", "jeans"])
    )
    if reason == "unowned":
        db_session.add(ItemPurchase(item_id=closet["sweater"].id))
    elif reason == "archived":
        closet["sweater"].is_archived = True
    else:
        await make_outfit(
            db_session, test_user, closet, ["sweater", "jeans"], never_at=datetime.now(UTC)
        )
    await db_session.commit()

    response = await plan_card(api, outfit, today, offered.id)

    assert response.status_code == status, response.text
    assert response.json()["detail"]["error_code"] == error_code
    assert set(await rows_for(db_session, test_user.id)) == {offered.id}


async def test_an_archived_stored_piece_does_not_hold_back_a_card_without_it(
    api, db_session, test_user, closet
):
    today = get_user_today(test_user)
    await other_socks(db_session, test_user, closet)
    outfit = await make_outfit(db_session, test_user, closet, ["shirt", "jeans", "socks"])
    offered = await add_row(
        db_session,
        outfit,
        today,
        proposed_items=proposal(closet, ["shirt", "jeans", "other_socks"]),
    )
    closet["socks"].is_archived = True
    await db_session.commit()

    response = await plan_card(api, outfit, today, offered.id)

    assert response.status_code == 201, response.text
