import json
import time
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Event
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from PIL import Image
from test_journeys import add_piece, make_outfit, new_account, request

pytest_plugins = ("test_journeys",)


@pytest.fixture(autouse=True)
def suggestion_replies(notification_stub):
    def set_reply(content):
        response = httpx.post(
            f"{notification_stub}/reply",
            json={"content": content, "failures": 0},
            timeout=30,
            trust_env=False,
        )
        response.raise_for_status()

    set_reply("__suggest_dynamic__")
    yield
    set_reply("{}")


@pytest.mark.no_ai
@pytest.mark.local_only
def test_plan_change_and_skip(account):
    shirt = add_piece(account, "t-shirt")
    jeans = add_piece(account, "jeans")
    sweater = add_piece(account, "sweater")
    first = make_outfit(account, [shirt, jeans])
    second = make_outfit(account, [sweater, jeans])
    outfit_count = request(account, "GET", "/outfits")["total"]
    day = (account.nightly_today + timedelta(days=3)).isoformat()
    later = (account.nightly_today + timedelta(days=4)).isoformat()
    before = {
        outfit["id"]: request(account, "GET", f"/outfits/{outfit['id']}")
        for outfit in (first, second)
    }
    learning_before = request(account, "GET", "/learning")

    washed_later = request(account, "POST", f"/items/{shirt['id']}/in-the-wash")
    assert washed_later["needs_wash"] is True
    first_plan = request(
        account,
        "POST",
        "/suggestions/plan",
        expected=201,
        json={"outfit_id": first["id"], "date": day},
    )
    assert first_plan["origin"] == "manual"
    assert first_plan["outfit_id"] == first["id"]
    assert request(account, "GET", "/outfits")["total"] == outfit_count
    assert first_plan["suggested_for"] == day
    assert [piece["item_id"] for piece in first_plan["proposed_items"]] == [
        shirt["id"],
        jeans["id"],
    ]
    assert (
        request(
            account,
            "POST",
            "/suggestions/plan",
            expected=201,
            json={"outfit_id": first["id"], "date": day},
        )["id"]
        == first_plan["id"]
    )
    later_plan = request(
        account,
        "POST",
        "/suggestions/plan",
        expected=201,
        json={"outfit_id": first["id"], "date": later},
    )
    before_view = request(
        account, "GET", "/suggestions", params={"date_from": day, "date_to": later}
    )
    assert {card["id"]: card["status"] for card in before_view} == {
        first_plan["id"]: "suggested",
        later_plan["id"]: "suggested",
    }
    viewed = request(account, "GET", "/suggestions", params={"date": day})
    assert viewed[0]["status"] == "viewed"
    after_view = request(
        account, "GET", "/suggestions", params={"date_from": day, "date_to": later}
    )
    assert {card["id"]: card["status"] for card in after_view} == {
        first_plan["id"]: "viewed",
        later_plan["id"]: "suggested",
    }
    replacement = request(
        account,
        "POST",
        "/suggestions/plan",
        expected=201,
        json={"outfit_id": second["id"], "date": day},
    )
    cards = request(account, "GET", "/suggestions", params={"date": day, "with_outfits": "true"})
    assert [(card["id"], card["outfit"]["id"]) for card in cards] == [
        (replacement["id"], second["id"])
    ]
    assert [
        card["id"] for card in request(account, "GET", "/suggestions", params={"date": later})
    ] == [later_plan["id"]]
    reselected = request(
        account,
        "POST",
        "/suggestions/plan",
        expected=201,
        json={"outfit_id": first["id"], "date": day},
    )
    assert reselected["id"] not in {first_plan["id"], replacement["id"]}
    assert [
        card["id"] for card in request(account, "GET", "/suggestions", params={"date": day})
    ] == [reselected["id"]]
    skipped = request(account, "POST", f"/suggestions/{reselected['id']}/skip")
    assert skipped["status"] == "skipped"
    assert request(account, "GET", "/suggestions", params={"date": day}) == []
    assert [
        card["id"] for card in request(account, "GET", "/suggestions", params={"date": later})
    ] == [later_plan["id"]]
    for outfit in (first, second):
        after = request(account, "GET", f"/outfits/{outfit['id']}")
        for field in ("name", "saved_at", "status", "notes", "feedback"):
            assert after[field] == before[outfit["id"]][field]
    profile = request(account, "POST", "/learning/recompute")
    assert profile["feedback_count"] == learning_before["profile"]["feedback_count"]
    assert request(account, "GET", "/learning")["best_pairs"] == learning_before["best_pairs"]
    for invalid_date in ("bad-date", "2026-99-01"):
        response = account.post("/api/v1/outfits/suggest-options", json={"date": invalid_date})
        assert response.status_code == 422
    too_far = (account.nightly_today + timedelta(days=8)).isoformat()
    response = account.post("/api/v1/outfits/suggest-options", json={"date": too_far})
    assert response.status_code == 400
    assert "7 days" in response.json()["detail"]
    weather = account.get("/api/v1/weather/forecast")
    assert weather.status_code == 400
    assert weather.json()["detail"] == (
        "Location not set. Please provide coordinates or set your location in settings."
    )
    coordinates = {"latitude": 40.71, "longitude": -74.01}
    current = request(account, "GET", "/weather/current", params=coordinates)
    assert (current["condition"], current["condition_code"], current["precipitation_chance"]) == (
        "unknown",
        999,
        0,
    )
    assert (current["temp_min"], current["temp_max"]) == (15, 25)
    forecast = request(account, "GET", "/weather/forecast", params=coordinates | {"days": 2})[
        "forecast"
    ]
    assert [day["date"] for day in forecast] == [
        account.nightly_today.isoformat(),
        (account.nightly_today + timedelta(days=1)).isoformat(),
    ]
    assert [day["condition"] for day in forecast] == ["sunny", "light rain"]
    assert forecast[0]["temp_max"] == 18


@pytest.mark.no_ai
@pytest.mark.local_only
def test_suggestion_dismiss_and_undo(account):
    shirt = add_piece(account, "t-shirt")
    jeans = add_piece(account, "jeans")
    boots = add_piece(account, "boots")
    sneakers = add_piece(account, "sneakers")
    socks = add_piece(account, "socks")
    day = account.nightly_today.isoformat()
    first = request(
        account,
        "POST",
        "/outfits/suggestions",
        expected=201,
        json={
            "items": [jeans["id"], shirt["id"], sneakers["id"], socks["id"]],
            "occasion": "casual",
            "scheduled_for": day,
            "name": "Weekend look",
            "reasoning": "Light layers for a mild day",
            "style_notes": "Roll the sleeves",
            "season": "Summer",
            "formality": "casual",
            "palette": ["Navy", " white ", "Khaki", "tan"],
            "notes": "Pairs well with the canvas tote",
        },
    )
    assert (first["source"], first["status"], first["occasion"]) == (
        "external",
        "pending",
        "casual",
    )
    assert (first["name"], first["reasoning"], first["style_notes"]) == (
        "Weekend look",
        "Light layers for a mild day",
        "Roll the sleeves",
    )
    assert (first["season"], first["formality"], first["palette"], first["notes"]) == (
        "summer",
        "casual",
        ["navy", "white", "tan"],
        "Pairs well with the canvas tote",
    )
    assert first["scheduled_for"] == day
    assert [piece["id"] for piece in first["items"]] == [
        jeans["id"],
        shirt["id"],
        sneakers["id"],
        socks["id"],
    ]
    assert first["id"] in {
        outfit["id"]
        for outfit in request(account, "GET", "/outfits", params={"source": "external"})["outfits"]
    }
    second = request(
        account,
        "POST",
        "/outfits/suggestions",
        expected=201,
        json={
            "items": [shirt["id"], jeans["id"], boots["id"]],
            "occasion": "casual",
            "scheduled_for": day,
        },
    )
    yesterday = (account.nightly_today - timedelta(days=1)).isoformat()
    older = request(
        account,
        "POST",
        "/outfits/suggestions",
        expected=201,
        json={
            "items": [shirt["id"], jeans["id"], sneakers["id"], socks["id"]],
            "occasion": "casual",
            "scheduled_for": yesterday,
        },
    )
    assert older["id"] == first["id"]
    record = request(account, "GET", f"/outfit-records/{first['id']}")
    assert record["wears"] == []
    assert [(row["suggested_for"], row["status"]) for row in record["suggested_dates"]] == [
        (day, "suggested"),
        (yesterday, "expired"),
    ]
    assert {piece["type"]: piece["counts"] for piece in record["pieces"]} == {
        "t-shirt": True,
        "jeans": True,
        "sneakers": True,
        "socks": False,
    }
    cards = request(account, "GET", "/suggestions", params={"date": day})
    first_card = next(card for card in cards if card["outfit_id"] == first["id"])
    assert {card["outfit_id"] for card in cards} == {first["id"], second["id"]}
    dismissed = request(
        account, "POST", f"/suggestions/{first_card['id']}/not-today", json={"comment": "Too warm"}
    )
    assert dismissed["status"] == "not_today"
    history = request(
        account, "GET", "/suggestions", params={"date_from": yesterday, "date_to": day}
    )
    assert [
        (card["id"], card["status"])
        for card in history
        if card["id"] in {older["suggestion_id"], first_card["id"]}
    ] == [(older["suggestion_id"], "expired"), (first_card["id"], "not_today")]
    assert [
        card["outfit_id"] for card in request(account, "GET", "/suggestions", params={"date": day})
    ] == [second["id"]]
    repeated = account.post(f"/api/v1/suggestions/{first_card['id']}/not-today", json={})
    assert repeated.status_code == 409
    assert repeated.json()["detail"]["error_code"] == "SUGGESTION_CLOSED"
    still_allowed = request(
        account,
        "POST",
        "/outfits/suggestions",
        expected=201,
        json={
            "items": [shirt["id"], jeans["id"], sneakers["id"], socks["id"]],
            "occasion": "casual",
            "scheduled_for": day,
            "style_notes": "Tuck it",
        },
    )
    assert still_allowed["id"] == first["id"]
    assert still_allowed["style_notes"] == "Tuck it"
    restored = request(account, "POST", f"/suggestions/{first_card['id']}/not-today/undo")
    assert restored["status"] in {"suggested", "viewed"}
    assert {
        card["outfit_id"] for card in request(account, "GET", "/suggestions", params={"date": day})
    } == {first["id"], second["id"]}
    before = request(account, "GET", "/outfits")["total"]
    for kind in ("robe", "glasses", "underwear"):
        excluded = add_piece(account, kind)
        rejected = account.post(
            "/api/v1/outfits/suggestions",
            json={"items": [excluded["id"]], "occasion": "casual"},
        )
        assert rejected.status_code == 422
        assert rejected.json()["detail"] == (
            "Underwear can't be part of an outfit"
            if kind == "underwear"
            else "This item type isn't used in outfit suggestions"
        )
    assert request(account, "GET", "/outfits")["total"] == before


@pytest.mark.no_ai
@pytest.mark.local_only
def test_change_a_planned_card_and_undo(account):
    shirt = add_piece(account, "t-shirt")
    jeans = add_piece(account, "jeans")
    boots = add_piece(account, "boots")
    socks = [add_piece(account, "socks", label=label) for label in ("red", "grey")]
    day = (account.nightly_today + timedelta(days=1)).isoformat()
    later = (account.nightly_today + timedelta(days=2)).isoformat()

    def offer(pieces, date):
        return request(
            account,
            "POST",
            "/outfits/suggestions",
            expected=201,
            json={
                "items": [piece["id"] for piece in pieces],
                "occasion": "casual",
                "scheduled_for": date,
            },
        )

    first = offer([shirt, jeans, socks[0]], day)
    second = offer([shirt, jeans, socks[1]], day)
    other = offer([shirt, boots], day)
    tomorrow = offer([shirt, jeans, socks[0]], later)
    assert first["id"] == second["id"] == tomorrow["id"]

    def plan(outfit, suggestion):
        return request(
            account,
            "POST",
            "/suggestions/plan",
            expected=201,
            json={
                "outfit_id": outfit["id"],
                "date": day,
                "suggestion_id": suggestion["suggestion_id"],
            },
        )

    old = plan(first, first)
    chosen = plan(second, second)
    assert chosen["id"] != old["id"]
    assert [piece["item_id"] for piece in chosen["proposed_items"]] == [
        shirt["id"],
        jeans["id"],
        socks[1]["id"],
    ]
    cards = request(account, "GET", "/suggestions", params={"date": day})
    assert [card["id"] for card in cards] == [chosen["id"], other["suggestion_id"]]
    dismissed = request(account, "POST", f"/suggestions/{chosen['id']}/not-today", json={})
    assert dismissed["status"] == "not_today"
    assert request(account, "GET", "/learning")["profile"]["feedback_count"] == 1
    assert [
        card["id"] for card in request(account, "GET", "/suggestions", params={"date": day})
    ] == [other["suggestion_id"]]
    closed = request(account, "GET", "/suggestions", params={"date_from": day, "date_to": day})
    assert {
        card["id"]: card["status"]
        for card in closed
        if card["id"] in {first["suggestion_id"], second["suggestion_id"]}
    } == {first["suggestion_id"]: "skipped", second["suggestion_id"]: "skipped"}
    assert [
        card["id"] for card in request(account, "GET", "/suggestions", params={"date": later})
    ] == [tomorrow["suggestion_id"]]

    replacement = plan(other, other)
    restored = request(account, "POST", f"/suggestions/{chosen['id']}/not-today/undo")
    assert restored["id"] == chosen["id"]
    assert request(account, "GET", "/learning")["profile"]["feedback_count"] == 0
    cards = request(account, "GET", "/suggestions", params={"date": day})
    assert [card["id"] for card in cards if card["origin"] == "manual"] == [chosen["id"]]
    assert {card["id"] for card in cards} == {chosen["id"], other["suggestion_id"]}
    history = request(account, "GET", "/suggestions", params={"date_from": day, "date_to": day})
    assert next(card for card in history if card["id"] == replacement["id"])["status"] == "skipped"
    assert {
        card["id"]: card["status"]
        for card in history
        if card["id"] in {first["suggestion_id"], second["suggestion_id"]}
    } == {first["suggestion_id"]: "skipped", second["suggestion_id"]: "skipped"}
    request(account, "POST", f"/suggestions/{chosen['id']}/not-today", json={})
    assert request(account, "GET", "/learning")["profile"]["feedback_count"] == 1
    request(account, "POST", f"/suggestions/{chosen['id']}/not-today/undo")
    assert request(account, "GET", "/learning")["profile"]["feedback_count"] == 0

    stored = request(account, "GET", f"/outfits/{first['id']}")
    from_outfit = request(
        account,
        "POST",
        "/suggestions/plan",
        expected=201,
        json={"outfit_id": first["id"], "date": day},
    )
    assert [piece["item_id"] for piece in from_outfit["proposed_items"]] == [
        piece["id"] for piece in stored["items"]
    ]
    edited = request(
        account,
        "PATCH",
        f"/outfits/{first['id']}",
        json={"items": [shirt["id"], jeans["id"], boots["id"]]},
    )
    refreshed = request(
        account,
        "POST",
        "/suggestions/plan",
        expected=201,
        json={"outfit_id": edited["id"], "date": day},
    )
    assert refreshed["id"] != chosen["id"]
    assert [piece["item_id"] for piece in refreshed["proposed_items"]] == [
        shirt["id"],
        jeans["id"],
        boots["id"],
    ]


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_choose_between_suggested_socks(account):
    shirt = add_piece(account, "t-shirt")
    jeans = add_piece(account, "jeans")
    shoes = add_piece(account, "sneakers")
    socks = [add_piece(account, "socks", label=label) for label in ("white", "grey")]
    for label, pair in zip(("white", "grey"), socks, strict=True):
        request(account, "PATCH", f"/items/{pair['id']}", json={"name": f"Nightly socks {label}"})
    first = request(
        account,
        "POST",
        "/outfits/suggest",
        json={"occasion": "casual", "weather_override": {"temperature": 20, "condition": "clear"}},
    )
    assert first["is_starter_suggestion"] is True
    assert {shirt["id"], jeans["id"], shoes["id"]} <= {piece["id"] for piece in first["items"]}
    request(account, "POST", f"/suggestions/{first['suggestion_id']}/skip")
    repeated_starter = request(
        account,
        "POST",
        "/outfits/suggest",
        json={"occasion": "casual", "weather_override": {"temperature": 20, "condition": "clear"}},
    )
    assert {piece["id"] for piece in repeated_starter["items"]} == {
        piece["id"] for piece in first["items"]
    }
    assert repeated_starter["id"] == first["id"]
    assert repeated_starter["suggestion_id"] != first["suggestion_id"]
    request(account, "POST", f"/suggestions/{repeated_starter['suggestion_id']}/skip")
    socks.append(add_piece(account, "socks", label="blue"))
    request(account, "PATCH", f"/items/{socks[-1]['id']}", json={"name": "Nightly socks blue"})
    options = request(
        account,
        "POST",
        "/outfits/suggest-options",
        json={"occasion": "casual", "weather_override": {"temperature": 20, "condition": "clear"}},
    )
    assert len(options) == 3
    assert len({option["id"] for option in options}) == 1
    assert len({option["suggestion_id"] for option in options}) == 3
    assert {frozenset(piece["id"] for piece in option["items"]) for option in options} == {
        *(frozenset({shirt["id"], jeans["id"], shoes["id"], pair["id"]}) for pair in socks[:2]),
        frozenset({shirt["id"], jeans["id"], shoes["id"]}),
    }
    assert [[piece["id"] for piece in option["items"]] for option in options] == [
        [shirt["id"], jeans["id"], shoes["id"], socks[0]["id"]],
        [shirt["id"], jeans["id"], shoes["id"], socks[1]["id"]],
        [shirt["id"], jeans["id"], shoes["id"]],
    ]
    skipped = request(account, "POST", f"/suggestions/{options[0]['suggestion_id']}/skip")
    assert skipped["status"] == "skipped"
    cards = request(
        account, "GET", "/suggestions", params={"date": account.nightly_today.isoformat()}
    )
    assert {card["id"] for card in cards} == {option["suggestion_id"] for option in options[1:]}
    assert request(account, "GET", f"/outfits/{options[0]['id']}")["status"] == "pending"
    alternate_jeans = add_piece(account, "jeans", label="clean-alternative")
    request(account, "POST", f"/items/{jeans['id']}/in-the-wash")
    clean_options = request(
        account,
        "POST",
        "/outfits/suggest-options",
        json={"occasion": "casual", "weather_override": {"temperature": 20, "condition": "clear"}},
    )
    assert clean_options
    for option in clean_options:
        pieces = {piece["id"] for piece in option["items"]}
        assert alternate_jeans["id"] in pieces
        assert jeans["id"] not in pieces
    missing = account.post(
        "/api/v1/outfits/suggest-options",
        json={
            "occasion": "casual",
            "include_items": [str(uuid4())],
            "weather_override": {"temperature": 20, "condition": "clear"},
        },
    )
    assert missing.status_code == 400
    assert "could not be found" in missing.json()["detail"]
    for offset, target in ((1, 1), (2, 3), (3, 2)):
        request(account, "PATCH", "/users/me/preferences", json={"options_per_day": target})
        day = (account.nightly_today + timedelta(days=offset)).isoformat()
        body = {
            "date": day,
            "occasion": "casual",
            "weather_override": {"temperature": 20, "condition": "clear"},
        }
        offered = request(account, "POST", "/outfits/suggest-options", json=body)
        assert len(offered) == target
        cards = request(account, "GET", "/suggestions", params={"date": day})
        assert {card["id"] for card in cards} == {outfit["suggestion_id"] for outfit in offered}
        assert all(card["origin"] == "on_demand" and card["suggested_for"] == day for card in cards)
        if target in (1, 3):
            repeated = request(account, "POST", "/outfits/suggest-options", json=body)
            assert {outfit["suggestion_id"] for outfit in repeated} == {
                card["id"] for card in cards
            }


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_weather_change_refreshes_cached_suggestions(account):
    pieces = {}
    for label, kind in (
        ("tee", "t-shirt"),
        ("shirt", "shirt"),
        ("jeans", "jeans"),
        ("trousers", "trousers"),
        ("shoes", "sneakers"),
    ):
        item = add_piece(account, kind, label=label)
        pieces[label] = request(
            account, "PATCH", f"/items/{item['id']}", json={"name": f"Nightly cache {label}"}
        )["id"]

    def suggest(temperature, occasion="casual", include=()):
        return request(
            account,
            "POST",
            "/outfits/suggest",
            json={
                "occasion": occasion,
                "weather_override": {"temperature": temperature, "condition": "clear"},
                "include_items": [pieces[name] for name in include],
            },
        )

    manual = make_outfit(
        account,
        [{"id": pieces["tee"]}, {"id": pieces["trousers"]}],
    )
    first = suggest(12)
    second = suggest(12)
    hot = suggest(30)
    assert {piece["id"] for piece in first["items"]} == {
        pieces[name] for name in ("tee", "jeans", "shoes")
    }
    assert {piece["id"] for piece in second["items"]} == {
        pieces[name] for name in ("shirt", "jeans", "shoes")
    }
    assert {piece["id"] for piece in hot["items"]} == {
        pieces[name] for name in ("shirt", "trousers", "shoes")
    }
    filtered = request(
        account, "GET", "/outfit-records", params={"view": "all", "source": "scheduled,on_demand"}
    )
    assert {outfit["id"] for outfit in filtered["outfits"]} == {
        first["id"],
        second["id"],
        hot["id"],
    }
    assert manual["id"] not in {outfit["id"] for outfit in filtered["outfits"]}
    request(account, "POST", f"/suggestions/{first['suggestion_id']}/skip")
    formal = suggest(12, "formal")
    assert formal["id"] == first["id"]
    formal_card = next(
        card
        for card in request(
            account,
            "GET",
            "/suggestions",
            params={
                "date_from": account.nightly_today.isoformat(),
                "date_to": account.nightly_today.isoformat(),
            },
        )
        if card["id"] == formal["suggestion_id"]
    )
    assert formal_card["occasion"] == "formal"
    request(account, "POST", f"/outfits/{formal['id']}/skip")
    after_skip = request(
        account,
        "GET",
        "/suggestions",
        params={
            "date_from": account.nightly_today.isoformat(),
            "date_to": account.nightly_today.isoformat(),
        },
    )
    assert (
        next(card for card in after_skip if card["id"] == formal["suggestion_id"])["status"]
        == "skipped"
    )
    formal_again = suggest(12, "formal")
    assert {piece["id"] for piece in formal_again["items"]} == {
        pieces[name] for name in ("tee", "jeans", "shoes")
    }
    pinned = suggest(12, include=("shoes", "tee"))
    assert {piece["id"] for piece in pinned["items"]} == {
        pieces[name] for name in ("tee", "jeans", "shoes")
    }
    pinned_again = suggest(12, include=("tee", "shoes"))
    assert {piece["id"] for piece in pinned_again["items"]} == {
        pieces[name] for name in ("tee", "trousers", "shoes")
    }
    for days_ago in (2, 1):
        request(
            account,
            "POST",
            f"/outfits/{first['id']}/wore",
            json={"date": (account.nightly_today - timedelta(days=days_ago)).isoformat()},
        )
        for name in ("tee", "jeans", "shoes"):
            request(account, "POST", f"/items/{pieces[name]}/still-clean")
    learning = request(account, "GET", "/learning")
    assert any(
        {pair["item1"]["id"], pair["item2"]["id"]} == {pieces["tee"], pieces["jeans"]}
        and pair["times_paired"] == 2
        for pair in learning["best_pairs"]
    )
    learned = request(
        account,
        "POST",
        "/outfits/suggest",
        json={
            "occasion": "casual",
            "mood": "Learned pair",
            "weather_override": {"temperature": 20, "condition": "clear"},
        },
    )
    assert {item["id"] for item in learned["items"]} == {
        pieces[name] for name in ("tee", "jeans", "shoes")
    }


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_not_today_and_reject_shape_next_suggestion(account):
    original = [add_piece(account, kind) for kind in ("t-shirt", "jeans", "sneakers")]
    body = {
        "occasion": "casual",
        "weather_override": {"temperature": 20, "condition": "clear"},
    }
    first = request(account, "POST", "/outfits/suggest", json=body)
    assert {piece["id"] for piece in first["items"]} == {piece["id"] for piece in original}
    request(account, "POST", f"/suggestions/{first['suggestion_id']}/not-today")
    repeated = request(account, "POST", "/outfits/suggest", json=body)
    assert {piece["id"] for piece in repeated["items"]} == {piece["id"] for piece in original}
    replacements = {}
    for kind, name in (
        ("t-shirt", "replacement tee"),
        ("jeans", "replacement jeans"),
        ("sneakers", "replacement shoes"),
    ):
        item = add_piece(account, kind, label=name)
        replacements[name] = item["id"]
        request(account, "PATCH", f"/items/{item['id']}", json={"name": f"Nightly {name}"})
    request(account, "POST", f"/outfits/{repeated['id']}/reject")
    replacement = request(
        account,
        "POST",
        "/outfits/suggest",
        json={
            "occasion": "casual",
            "mood": "After rejection",
            "weather_override": {"temperature": 20, "condition": "clear"},
        },
    )
    assert {piece["id"] for piece in original}.isdisjoint(
        {piece["id"] for piece in replacement["items"]}
    )
    for item_id in (original[0]["id"], replacements["replacement tee"]):
        request(account, "POST", f"/items/{item_id}/archive", json={})
    overshirt = add_piece(account, "overshirt")
    for item_id, name in (
        (overshirt["id"], "overshirt"),
        (replacements["replacement jeans"], "jeans"),
        (replacements["replacement shoes"], "shoes"),
    ):
        request(account, "PATCH", f"/items/{item_id}", json={"name": f"Nightly layer {name}"})
    for pinned in (False, True):
        response = account.post(
            "/api/v1/outfits/suggest-options",
            json=body
            | {
                "mood": "Choose layers overshirt,jeans,shoes",
                "include_items": [overshirt["id"]] if pinned else [],
            },
        )
        assert response.status_code == 503
        assert response.json()["detail"] == "AI did not select any valid items"


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_choose_socks_for_cropped_trousers(account, notification_stub):
    pieces = {}
    for label, kind in (
        ("tee", "t-shirt"),
        ("chinos", "chinos"),
        ("shoes", "sneakers"),
        ("low", "socks"),
        ("ankle", "socks"),
        ("crew", "socks"),
    ):
        item = add_piece(account, kind, label=label)
        pieces[label] = request(
            account, "PATCH", f"/items/{item['id']}", json={"name": f"Nightly sock {label}"}
        )["id"]
    for label, fields in (
        ("chinos", {"notes": "Size: 38x30"}),
        ("shoes", {"subtype": "low-top"}),
        ("low", {"subtype": "no-show"}),
        ("ankle", {"subtype": "ankle"}),
        ("crew", {"subtype": "crew"}),
    ):
        request(account, "PATCH", f"/items/{pieces[label]}", json=fields)
    request(account, "PATCH", "/users/me", json={"body_measurements": {"inseam": 81.3}})
    body = {
        "occasion": "casual",
        "mood": "Sock advice",
        "weather_override": {"temperature": 18, "condition": "clear"},
    }
    repaired = request(account, "POST", "/outfits/suggest-options", json=body)[0]
    assert {item["id"] for item in repaired["items"]} == {
        pieces[label] for label in ("tee", "chinos", "shoes", "crew")
    }
    assert repaired["name"] is None and repaired["reasoning"] is None
    assert repaired["highlights"] == ["Navy chinos keep it calm."]
    assert repaired["style_notes"] == "Half tuck the tee. keep the laces loose."
    request(account, "POST", f"/suggestions/{repaired['suggestion_id']}/skip")

    pinned = request(
        account, "POST", "/outfits/suggest-options", json=body | {"include_items": [pieces["low"]]}
    )[0]
    assert {item["id"] for item in pinned["items"]} == {
        pieces[label] for label in ("tee", "chinos", "shoes", "low")
    }
    request(account, "POST", f"/suggestions/{pinned['suggestion_id']}/skip")
    request(account, "POST", f"/items/{pieces['crew']}/in-the-wash")
    no_alternative = request(account, "POST", "/outfits/suggest-options", json=body)[0]
    assert {item["id"] for item in no_alternative["items"]} == {
        pieces[label] for label in ("tee", "chinos", "shoes", "low")
    }
    assert no_alternative["reasoning"] == "Striped socks steal it"
    reply = httpx.post(
        f"{notification_stub}/reply",
        json={"content": "Cropped navy layers", "failures": 0},
        timeout=30,
        trust_env=False,
    )
    reply.raise_for_status()
    name = request(
        account,
        "POST",
        "/outfits/suggest-name",
        json={"items": [pieces[label] for label in ("tee", "chinos", "shoes")]},
    )
    assert name == {"name": "Cropped navy layers", "source": "ai"}
    for label, kind in (("skirt", "skirt"), ("tights", "tights"), ("extra tights", "tights")):
        pieces[label] = add_piece(account, kind, label=label)["id"]
    for label in ("tee", "skirt", "tights", "extra tights", "shoes"):
        request(
            account, "PATCH", f"/items/{pieces[label]}", json={"name": f"Nightly layer {label}"}
        )
    reply = httpx.post(
        f"{notification_stub}/reply",
        json={"content": "__suggest_dynamic__", "failures": 0},
        timeout=30,
        trust_env=False,
    )
    reply.raise_for_status()
    hot = request(
        account,
        "POST",
        "/outfits/suggest-options",
        json={
            "occasion": "casual",
            "mood": "Choose layers tee,skirt,tights,extra tights,shoes",
            "weather_override": {"temperature": 30, "condition": "clear"},
            "include_items": [pieces["extra tights"]],
        },
    )
    assert {item["id"] for item in hot[0]["items"]} == {
        pieces[label] for label in ("tee", "skirt", "extra tights", "shoes")
    }
    for label in ("cardigan", "shirt"):
        pieces[label] = add_piece(account, label)["id"]
        request(
            account, "PATCH", f"/items/{pieces[label]}", json={"name": f"Nightly layer {label}"}
        )
    request(account, "PATCH", f"/items/{pieces['chinos']}", json={"name": "Nightly layer chinos"})
    layers = request(
        account,
        "POST",
        "/outfits/suggest-options",
        json={
            "occasion": "casual",
            "mood": "Choose layers tee,cardigan,shirt,chinos",
            "weather_override": {"temperature": 20, "condition": "clear"},
        },
    )
    assert {item["id"] for item in layers[0]["items"]} == {
        pieces[label] for label in ("tee", "cardigan", "chinos")
    }
    unknown = add_piece(account, "something-new")
    assert unknown["type"] == "something-new"
    pieces["unknown"] = unknown["id"]
    request(account, "PATCH", f"/items/{pieces['unknown']}", json={"name": "Nightly layer unknown"})
    unusual = request(
        account,
        "POST",
        "/outfits/suggest-options",
        json={
            "occasion": "casual",
            "mood": "Choose layers shirt,chinos,unknown",
            "weather_override": {"temperature": 20, "condition": "clear"},
        },
    )
    assert {item["id"] for item in unusual[0]["items"]} == {
        pieces[label] for label in ("shirt", "chinos", "unknown")
    }


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_choose_between_casual_and_dressy_outfits(account):
    pieces = {}
    for label, kind, formality in (
        ("tee", "t-shirt", "casual"),
        ("sweats", "pants", "very-casual"),
        ("boots", "boots", "smart-casual"),
        ("jeans", "jeans", "casual"),
        ("sneakers", "sneakers", "casual"),
        ("suit", "suit", "formal"),
        ("dress shoes", "boots", "formal"),
        ("coat", "coat", "casual"),
        ("bag", "bag", "very-formal"),
    ):
        item = add_piece(account, kind, label=label)
        pieces[label] = request(
            account,
            "PATCH",
            f"/items/{item['id']}",
            json={"name": f"Nightly dress {label}", "tags": {"formality": formality}},
        )["id"]
    groups = (
        ("tee", "sweats", "boots"),
        ("suit", "dress shoes", "coat"),
        ("tee", "jeans", "bag"),
        ("tee", "jeans", "sneakers"),
    )
    expected = [frozenset(pieces[label] for label in group) for group in groups]
    weather = {"temperature": 20, "condition": "clear"}
    offered = request(
        account,
        "POST",
        "/outfits/suggest-options",
        json={"occasion": "casual", "mood": "Dressiness check", "weather_override": weather},
    )
    assert {frozenset(item["id"] for item in outfit["items"]) for outfit in offered} == set(
        expected[1:]
    )
    only = request(
        account,
        "POST",
        "/outfits/suggest",
        json={"occasion": "casual", "mood": "Only clash", "weather_override": weather},
    )
    assert {item["id"] for item in only["items"]} == expected[0]

    day = (account.nightly_today + timedelta(days=2)).isoformat()
    request(account, "PATCH", "/users/me/preferences", json={"options_per_day": 4})
    authored = [
        request(
            account,
            "POST",
            "/outfits/suggestions",
            expected=201,
            json={
                "items": [pieces[label] for label in group],
                "occasion": "casual",
                "scheduled_for": day,
            },
        )
        for group in groups
    ]
    ordered = request(
        account,
        "POST",
        "/outfits/suggest-options",
        json={"date": day, "occasion": "casual", "weather_override": weather},
    )
    assert {outfit["suggestion_id"] for outfit in ordered} == {
        outfit["suggestion_id"] for outfit in authored
    }
    assert ordered[-1]["suggestion_id"] == authored[0]["suggestion_id"]


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_scheduled_suggestions_appear_in_home_assistant(server, ha_headers):
    with new_account(server, "suggestion_wear_swap_and_undo") as account:
        now = datetime.now(UTC)
        timezone = "Pacific/Kiritimati" if now.hour in (0, 1, 22, 23) else "UTC"
        request(
            account,
            "PATCH",
            "/users/me",
            json={"timezone": timezone, "location_lat": 40.71, "location_lon": -74.01},
        )
        for label, kind in (
            ("tee", "t-shirt"),
            ("shirt", "shirt"),
            ("jeans", "jeans"),
            ("boots", "boots"),
            ("sneakers", "sneakers"),
        ):
            item = add_piece(account, kind, label=label)
            request(account, "PATCH", f"/items/{item['id']}", json={"name": f"Nightly ha {label}"})
        request(account, "PATCH", "/users/me/preferences", json={"options_per_day": 1})
        on_demand = request(
            account,
            "POST",
            "/outfits/suggest",
            json={
                "occasion": "weekend",
                "weather_override": {"temperature": 20, "condition": "clear"},
            },
        )
        assert on_demand["name"] == "Relaxed navy layers"
        assert on_demand["reasoning"] == '"Relaxed navy layers."'
        assert request(account, "GET", f"/outfits/{on_demand['id']}")["name"] == on_demand["name"]
        local_now = datetime.now(ZoneInfo(timezone))
        day = local_now.date().isoformat()
        assert request(account, "GET", "/ha/today", headers=ha_headers) == {
            "ok": True,
            "date": day,
            "outfit_id": None,
            "items": [],
        }
        scheduled_for = local_now + timedelta(minutes=1)
        schedules = []
        try:
            for occasion in ("casual", "work"):
                schedules.append(
                    request(
                        account,
                        "POST",
                        "/notifications/schedules",
                        expected=201,
                        json={
                            "day_of_week": scheduled_for.weekday(),
                            "notification_time": scheduled_for.strftime("%H:%M"),
                            "occasion": occasion,
                            "notify": False,
                            "notify_day_before": False,
                        },
                    )["id"]
                )
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                cards = request(
                    account,
                    "GET",
                    "/suggestions",
                    params={"date_from": day, "date_to": day, "with_outfits": "true"},
                )
                if len(cards) >= 3:
                    break
                Event().wait(0.2)
            else:
                pytest.fail("Scheduled suggestions did not appear")
            assert sorted(card["occasion"] for card in cards if card["origin"] == "scheduled") == [
                "casual",
                "work",
            ]
            assert (
                next(card for card in cards if card["id"] == on_demand["suggestion_id"])["origin"]
                == "on_demand"
            )
            scheduled = [card for card in cards if card["origin"] == "scheduled"]
            selected = scheduled[-1]
            stored = request(account, "GET", f"/outfits/{selected['outfit_id']}")
            assert stored["name"] == "Relaxed navy layers"
            assert selected["outfit"]["reasoning"] == '"Relaxed navy layers."'
            today = request(account, "GET", "/ha/today", headers=ha_headers)
            assert today["outfit_id"] == selected["outfit_id"]
            assert len(today["items"]) == 3
            assert [item["id"] for item in today["items"]] == [
                item["item_id"]
                for item in sorted(selected["proposed_items"], key=lambda item: item["position"])
            ]
            assert all(item["has_photo"] for item in today["items"])
            after = request(
                account, "GET", "/suggestions", params={"date_from": day, "date_to": day}
            )
            statuses = {card["id"]: card["status"] for card in after}
            assert statuses[selected["id"]] == "viewed"
            assert statuses[scheduled[0]["id"]] == "suggested"
            assert statuses[on_demand["suggestion_id"]] == "suggested"
            listed = request(account, "GET", "/suggestions", params={"date": day})
            assert {card["origin"] for card in listed} == {"scheduled", "on_demand"}
        finally:
            for schedule_id in schedules:
                request(account, "DELETE", f"/notifications/schedules/{schedule_id}")


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_pairing_rules_change_a_suggestion(account):
    def piece(kind, label):
        made = add_piece(account, kind, label=label)
        return request(
            account, "PATCH", f"/items/{made['id']}", json={"name": f"Nightly rule {label}"}
        )

    tee = piece("t-shirt", "tee")
    alternate_tee = piece("t-shirt", "alternate")
    jeans = piece("jeans", "jeans")
    pants = piece("pants", "pants")
    shoes = piece("sneakers", "shoes")
    hat = piece("hat", "hat")
    body = {
        "occasion": "casual",
        "mood": "Pair my outfit",
        "weather_override": {"temperature": 20, "condition": "clear"},
    }
    request(account, "POST", f"/items/{pants['id']}/in-the-wash")
    never_type = request(
        account,
        "POST",
        f"/items/{tee['id']}/rules",
        expected=201,
        json={"kind": "never", "target_type": "jeans"},
    )
    swapped = request(account, "POST", "/outfits/suggest-options", json=body)
    assert {item["id"] for item in swapped[0]["items"]} == {
        alternate_tee["id"],
        jeans["id"],
        shoes["id"],
    }
    request(account, "POST", f"/suggestions/{swapped[0]['suggestion_id']}/skip")
    request(account, "DELETE", f"/items/{tee['id']}/rules/{never_type['id']}", expected=204)
    request(account, "POST", f"/items/{pants['id']}/wash", json={})
    never = request(
        account,
        "POST",
        f"/items/{tee['id']}/rules",
        expected=201,
        json={"kind": "never", "target_item_id": jeans["id"]},
    )
    with_hat = request(
        account,
        "POST",
        f"/items/{tee['id']}/rules",
        expected=201,
        json={"kind": "with", "target_item_id": hat["id"]},
    )
    options = request(account, "POST", "/outfits/suggest-options", json=body)
    assert {item["id"] for item in options[0]["items"]} == {
        tee["id"],
        pants["id"],
        shoes["id"],
        hat["id"],
    }
    assert options[0]["reasoning"] is None and options[0]["name"] is None
    assert options[0]["highlights"] == ["White tee, calm mood."]
    assert options[0]["style_notes"] == "Half tuck the tee."
    pinned = request(
        account, "POST", "/outfits/suggest-options", json=body | {"include_items": [jeans["id"]]}
    )
    assert {item["id"] for item in pinned[0]["items"]} == {
        alternate_tee["id"],
        jeans["id"],
        shoes["id"],
    }
    request(account, "POST", f"/suggestions/{pinned[0]['suggestion_id']}/skip")
    request(account, "POST", f"/suggestions/{options[0]['suggestion_id']}/skip")
    request(account, "DELETE", f"/items/{tee['id']}/rules/{with_hat['id']}", expected=204)
    unpinned = request(account, "POST", "/outfits/suggest-options", json=body)
    assert {item["id"] for item in unpinned[0]["items"]} == {
        tee["id"],
        pants["id"],
        shoes["id"],
    }
    request(account, "POST", f"/suggestions/{unpinned[0]['suggestion_id']}/skip")
    request(account, "DELETE", f"/items/{tee['id']}/rules/{never['id']}", expected=204)
    assert request(account, "GET", f"/items/{tee['id']}/rules") == []
    ordinary = request(account, "POST", "/outfits/suggest-options", json=body)
    assert {item["id"] for item in ordinary[0]["items"]} == {tee["id"], jeans["id"], shoes["id"]}
    assert ordinary[0]["reasoning"] == "Jeans done right"
    request(account, "POST", f"/suggestions/{ordinary[0]['suggestion_id']}/skip")
    request(
        account,
        "POST",
        f"/items/{tee['id']}/rules",
        expected=201,
        json={"kind": "with", "target_item_id": hat["id"]},
    )
    added_hat = request(account, "POST", "/outfits/suggest-options", json=body)[0]
    assert {item["id"] for item in added_hat["items"]} == {
        tee["id"],
        jeans["id"],
        shoes["id"],
        hat["id"],
    }
    assert added_hat["reasoning"] == "Jeans done right"


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_choose_layers_for_the_day(account, notification_stub):
    kinds = {
        "dress": "dress",
        "jumpsuit": "jumpsuit",
        "cardigan": "cardigan",
        "hoodie": "hoodie",
        "tee": "t-shirt",
        "overalls": "overalls",
        "overshirt": "overshirt",
        "coat": "coat",
        "jeans": "jeans",
        "shoes": "sneakers",
        "hat": "hat",
        "scarf": "scarf",
        "belt": "belt",
        "watch": "watch",
        "leggings": "leggings",
        "tights": "tights",
        "extra tights": "tights",
        "skirt": "skirt",
        "socks": "socks",
    }
    pieces = {}
    for label, kind in kinds.items():
        made = add_piece(account, kind, label=label)
        pieces[label] = request(
            account, "PATCH", f"/items/{made['id']}", json={"name": f"Nightly layer {label}"}
        )["id"]

    def choose(selected, expected, temperature=20):
        options = request(
            account,
            "POST",
            "/outfits/suggest-options",
            json={
                "occasion": "casual",
                "mood": "Choose layers " + ",".join(selected),
                "weather_override": {"temperature": temperature, "condition": "clear"},
            },
        )
        assert len(options) == 1
        assert {item["id"] for item in options[0]["items"]} == {pieces[label] for label in expected}

    for garment in ("dress", "jumpsuit"):
        for layer in ("cardigan", "hoodie"):
            choose([garment, layer, "shoes"], [garment, layer, "shoes"])
    choose(["overalls", "tee", "shoes"], ["overalls", "tee", "shoes"])
    choose(["overshirt", "tee", "jeans", "coat"], ["overshirt", "tee", "jeans", "coat"])
    choose(
        ["tee", "jeans", "hat", "scarf", "belt", "watch"],
        ["tee", "jeans", "hat", "scarf", "belt", "watch"],
    )
    choose(["tee", "leggings", "shoes", "tights"], ["tee", "leggings", "shoes"], 30)
    choose(
        ["skirt", "tights", "extra tights", "socks", "shoes"],
        ["skirt", "tights", "socks", "shoes"],
    )
    choose(["dress", "tights", "shoes"], ["dress", "tights", "shoes"])

    request(account, "PATCH", "/users/me", json={"location_lat": 40.71, "location_lon": -74.01})
    picture = BytesIO()
    Image.new("RGB", (64, 64), "blue").save(picture, format="JPEG")

    slot = {
        "type": "t-shirt",
        "color": "blue",
        "fit": "regular",
        "pattern": "solid",
        "item_id": pieces["tee"],
        "match_strength": 0.9,
    }
    reply = httpx.post(
        f"{notification_stub}/reply",
        json={
            "content": json.dumps({"slots": [slot], "allowed_item_ids": [pieces["tee"]]}),
            "failures": 0,
        },
        timeout=30,
        trust_env=False,
    )
    reply.raise_for_status()
    look = request(
        account,
        "POST",
        "/inspiration",
        expected=201,
        files={"image": ("look.jpg", picture.getvalue(), "image/jpeg")},
    )
    assert [item["id"] for item in look["items"]] == [pieces["tee"]]
    day = (account.nightly_today + timedelta(days=1)).isoformat()
    authored = request(
        account,
        "POST",
        "/outfits/suggestions",
        expected=201,
        json={
            "items": [item["id"] for item in look["items"]],
            "occasion": "dinner",
            "scheduled_for": day,
        },
    )
    assert authored["id"] == look["outfit_id"]
    cards = request(account, "GET", "/suggestions", params={"date": day})
    assert [(card["outfit_id"], card["occasion"]) for card in cards] == [
        (look["outfit_id"], "dinner")
    ]
    manual = make_outfit(account, [{"id": pieces["dress"]}])
    assert manual["source"] == "manual"
    dress_slot = slot | {"type": "dress", "item_id": pieces["dress"]}
    reply = httpx.post(
        f"{notification_stub}/reply",
        json={
            "content": json.dumps({"slots": [dress_slot], "allowed_item_ids": [pieces["dress"]]}),
            "failures": 0,
        },
        timeout=30,
        trust_env=False,
    )
    reply.raise_for_status()
    matched = request(
        account,
        "POST",
        "/inspiration",
        expected=201,
        files={"image": ("look.jpg", picture.getvalue(), "image/jpeg")},
    )
    assert matched["outfit_id"] == manual["id"]
    today = account.nightly_today.isoformat()
    cards = request(
        account,
        "GET",
        "/suggestions",
        params={"date_from": today, "date_to": today, "with_outfits": "true"},
    )
    imported_card = next(card for card in cards if card["outfit_id"] == manual["id"])
    assert (imported_card["origin"], imported_card["outfit"]["source"]) == (
        "inspiration",
        "external",
    )
    assert request(account, "GET", f"/outfits/{look['outfit_id']}")["source"] == "external"
    plan_day = (account.nightly_today + timedelta(days=2)).isoformat()
    plan = request(
        account,
        "POST",
        "/suggestions/plan",
        expected=201,
        json={"outfit_id": look["outfit_id"], "date": plan_day},
    )
    planned = request(
        account, "GET", "/suggestions", params={"date": plan_day, "with_outfits": "true"}
    )
    assert [(card["id"], card["outfit"]["source"]) for card in planned] == [(plan["id"], "manual")]


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_feedback_and_rules_shape_the_next_suggestion(account):
    shirt = add_piece(account, "shirt")
    shirt = request(
        account,
        "PATCH",
        f"/items/{shirt['id']}",
        json={"name": "Nightly Oxford", "primary_color": "blue"},
    )
    jeans = add_piece(account, "jeans")
    preferred = add_piece(account, "sneakers", label="preferred")
    preferred = request(
        account, "PATCH", f"/items/{preferred['id']}", json={"name": "Nightly preferred shoes"}
    )
    other = add_piece(account, "sneakers", label="other")
    other = request(account, "PATCH", f"/items/{other['id']}", json={"name": "Nightly other shoes"})
    saved = make_outfit(account, [shirt, jeans])
    body = {
        "occasion": "casual",
        "mood": "Check my style notes",
        "weather_override": {"temperature": 20, "condition": "clear"},
    }
    before = request(account, "POST", "/outfits/suggest-options", json=body)
    assert len(before) == 1
    assert {piece["id"] for piece in before[0]["items"]} == {shirt["id"], jeans["id"], other["id"]}
    feedback = request(
        account,
        "POST",
        f"/outfits/{saved['id']}/feedback",
        json={"comment": "You forgot a base shirt"},
    )
    assert feedback["worn_at"] is None
    preferences = request(
        account,
        "PATCH",
        "/users/me/preferences",
        json={"standing_rules": [" Never a polo under an overshirt ", " "]},
    )
    assert preferences["standing_rules"] == ["Never a polo under an overshirt"]
    assert (
        request(account, "GET", "/users/me/preferences")["standing_rules"]
        == preferences["standing_rules"]
    )
    assert not request(account, "GET", "/users/me")["body_measurements"]
    profile = request(
        account,
        "PATCH",
        "/users/me",
        json={"body_measurements": {"dress_size": "8", "shoe_size": "10"}},
    )
    assert profile["body_measurements"] == {"dress_size": "8", "shoe_size": "10"}
    after = request(account, "POST", "/outfits/suggest-options", json=body)
    assert len(after) == 1
    assert {piece["id"] for piece in after[0]["items"]} == {
        shirt["id"],
        jeans["id"],
        preferred["id"],
    }
    for _ in range(2):
        request(
            account,
            "POST",
            f"/outfits/{saved['id']}/reject",
            json={"comment": "Not with these shoes"},
        )
    walking = request(
        account, "POST", "/outfits/suggest-options", json=body | {"mood": "Shoes for a walk"}
    )
    assert {piece["id"] for piece in walking[0]["items"]} == {
        shirt["id"],
        jeans["id"],
        preferred["id"],
    }
    sweater = add_piece(account, "sweater")
    trousers = add_piece(account, "trousers")
    boots = add_piece(account, "boots")
    open_outfit = request(
        account,
        "POST",
        "/outfits/suggestions",
        expected=201,
        json={"items": [sweater["id"], trousers["id"], boots["id"]], "occasion": "casual"},
    )
    for _ in range(2):
        request(
            account,
            "POST",
            f"/outfits/{open_outfit['id']}/reject",
            json={"comment": "Work shoes are too formal"},
        )
    today = account.nightly_today.isoformat()
    history = request(account, "GET", "/suggestions", params={"date_from": today, "date_to": today})
    assert (
        next(card for card in history if card["id"] == open_outfit["suggestion_id"])["status"]
        == "not_today"
    )
    work = request(
        account, "POST", "/outfits/suggest-options", json=body | {"mood": "Shoes for work"}
    )
    assert {piece["id"] for piece in work[0]["items"]} == {
        shirt["id"],
        jeans["id"],
        preferred["id"],
    }
    coat = add_piece(account, "coat")
    hat = add_piece(account, "hat")
    rejected = request(
        account,
        "POST",
        "/outfits/suggestions",
        expected=201,
        json={"items": [coat["id"], hat["id"]], "occasion": "casual"},
    )
    request(
        account,
        "POST",
        f"/suggestions/{rejected['suggestion_id']}/never",
        json={"comment": "  The jeans are too baggy  "},
    )
    evening = request(
        account, "POST", "/outfits/suggest-options", json=body | {"mood": "Shoes for an evening"}
    )
    assert {piece["id"] for piece in evening[0]["items"]} == {
        shirt["id"],
        jeans["id"],
        preferred["id"],
    }
    spare = add_piece(account, "trousers", label="day")
    request(account, "PATCH", f"/items/{spare['id']}", json={"name": "Nightly alternate trousers"})
    request(account, "PATCH", "/users/me", json={"location_lat": 40.71, "location_lon": -74.01})
    before_weather_settings = request(account, "GET", "/users/me/preferences")
    assert before_weather_settings["temperature_unit"] == "celsius"
    assert before_weather_settings["active_start_hour"] is None
    assert before_weather_settings["active_end_hour"] is None
    request(
        account,
        "PATCH",
        "/users/me/preferences",
        json={"active_start_hour": 10, "active_end_hour": 17, "temperature_unit": "fahrenheit"},
    )
    day = (account.nightly_today + timedelta(days=1)).isoformat()
    planned = request(
        account,
        "POST",
        "/outfits/suggest-options",
        json={"date": day, "occasion": "casual", "mood": "  Fahrenheit day  "},
    )
    assert any(preferred["id"] in {piece["id"] for piece in outfit["items"]} for outfit in planned)
    assert len(planned) == 3
    assert all(
        (outfit["weather"]["window_min"], outfit["weather"]["window_max"]) == (14, 20)
        for outfit in planned
    )
    request(account, "PATCH", "/users/me/preferences", json={"temperature_unit": "celsius"})
    celsius_day = (account.nightly_today + timedelta(days=3)).isoformat()
    celsius = request(
        account,
        "POST",
        "/outfits/suggest-options",
        json={"date": celsius_day, "occasion": "casual", "mood": "Celsius day"},
    )
    assert any(preferred["id"] in {piece["id"] for piece in outfit["items"]} for outfit in celsius)
    request(account, "PATCH", "/users/me", json={"location_lat": 40.72})
    fallback_day = (account.nightly_today + timedelta(days=2)).isoformat()
    fallback = request(
        account,
        "POST",
        "/outfits/suggest-options",
        json={"date": fallback_day, "occasion": "casual", "mood": "Whole day weather"},
    )
    assert preferred["id"] in {piece["id"] for piece in fallback[0]["items"]}
    assert (fallback[0]["weather"]["window_min"], fallback[0]["weather"]["window_max"]) == (8, 18)
    assert fallback[0]["weather"]["window_start_hour"] is None
    reset = request(account, "POST", "/users/me/preferences/reset")
    assert reset["standing_rules"] == []


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_plan_trip_and_check_calendar(account):
    shirts = [add_piece(account, "t-shirt", label=f"trip-{index}") for index in range(4)]
    dirty_shirt = add_piece(account, "t-shirt", label="trip-dirty")
    request(account, "POST", f"/items/{dirty_shirt['id']}/in-the-wash")
    jeans = add_piece(account, "jeans", interval=6)
    jacket = add_piece(account, "jacket", interval=999)
    saved = make_outfit(account, [shirts[0], jeans, jacket])
    start = (account.nightly_today + timedelta(days=2)).isoformat()
    end = (account.nightly_today + timedelta(days=5)).isoformat()
    trip = request(
        account,
        "POST",
        "/trips",
        expected=201,
        json={
            "destination": "Redirect City",
            "start_date": start,
            "end_date": end,
            "occasions": ["casual", "work"],
        },
    )
    try:
        assert trip["destination"] == "Redirect City"
        assert [day["date"] for day in trip["days"]] == [
            (account.nightly_today + timedelta(days=offset)).isoformat() for offset in range(2, 6)
        ]
        assert all(day["outfit_id"] and day["suggestion_id"] for day in trip["days"])
        assert saved["id"] in {day["outfit_id"] for day in trip["days"]}
        assert all(day["weather_source"] == "forecast" for day in trip["days"])
        assert all((day["low"], day["high"]) == (18, 18) for day in trip["days"])
        packing = {entry["item_id"]: entry for entry in trip["packing"]}
        assert set(packing) == {*(shirt["id"] for shirt in shirts), jeans["id"], jacket["id"]}
        assert dirty_shirt["id"] not in packing
        assert packing[jeans["id"]]["days_worn"] == 4
        assert [entry["id"] for entry in request(account, "GET", "/trips")] == [trip["id"]]
        calendar = request(
            account,
            "GET",
            "/suggestions",
            params={"date_from": start, "date_to": end, "with_outfits": "true"},
        )
        assert [card["id"] for card in calendar] == [day["suggestion_id"] for day in trip["days"]]
        assert [card["outfit_id"] for card in calendar] == [
            day["outfit_id"] for day in trip["days"]
        ]
        assert [card["occasion"] for card in calendar] == ["casual", "work", "casual", "work"]
        assert all(card["origin"] == "on_demand" for card in calendar)
        for card in calendar:
            assert card["outfit"]["weather"] == {
                "temperature": 18,
                "feels_like": 18,
                "humidity": 50,
                "precipitation_chance": 0,
                "precipitation_mm": 0,
                "wind_speed": 5,
                "condition": "sunny",
                "condition_code": 0,
                "is_day": True,
                "uv_index": 0,
                "timestamp": f"{card['suggested_for']}T00:00:00",
                "temp_min": None,
                "temp_max": None,
                "window_min": 18,
                "window_max": 18,
                "window_start_hour": 10,
                "window_end_hour": 18,
                "window_temperature": 18,
                "window_feels_like": 18,
            }
        assert [card["suggested_for"] for card in calendar] == [day["date"] for day in trip["days"]]
        proposed = [{piece["item_id"] for piece in card["proposed_items"]} for card in calendar]
        assert all(
            len(pieces) == 3 and {jeans["id"], jacket["id"]} <= pieces for pieces in proposed
        )
        assert {next(iter(pieces - {jeans["id"], jacket["id"]})) for pieces in proposed} == {
            shirt["id"] for shirt in shirts
        }
        overlap = account.post(
            "/api/v1/trips",
            json={
                "destination": "Paris",
                "start_date": start,
                "end_date": end,
                "occasions": ["casual"],
            },
        )
        assert overlap.status_code == 409
        assert overlap.json()["detail"] == "Trip dates overlap"
        assert [entry["id"] for entry in request(account, "GET", "/trips")] == [trip["id"]]
        kept_id = next(day["outfit_id"] for day in trip["days"] if day["outfit_id"] != saved["id"])
        request(account, "POST", f"/outfits/{kept_id}/save")
    finally:
        request(account, "DELETE", f"/trips/{trip['id']}", expected=204)
    assert request(account, "GET", "/trips") == []
    assert request(account, "GET", f"/outfits/{kept_id}")["id"] == kept_id
    suggested = request(
        account, "GET", "/outfit-records", params={"view": "all", "source": "scheduled,on_demand"}
    )
    assert suggested["outfits"] == []
    saved_after = request(account, "GET", f"/outfits/{saved['id']}")
    assert saved_after["id"] == saved["id"]
    assert saved_after["scheduled_for"] is None
    assert (
        request(account, "GET", "/suggestions", params={"date_from": start, "date_to": end}) == []
    )


@pytest.mark.no_ai
@pytest.mark.local_only
def test_trip_refuses_invalid_details(account):
    start = account.nightly_today + timedelta(days=2)
    end = start + timedelta(days=3)
    details = {
        "destination": "Paris",
        "start_date": start.isoformat(),
        "end_date": end.isoformat(),
        "occasions": ["casual"],
    }
    for changes in (
        {"destination": "   "},
        {"end_date": (start - timedelta(days=1)).isoformat()},
        {"end_date": (start + timedelta(days=14)).isoformat()},
        {"occasions": []},
        {"occasions": ["bogus"]},
        {"start_date": "broken"},
    ):
        assert account.post("/api/v1/trips", json=details | changes).status_code == 422
    yesterday = (account.nightly_today - timedelta(days=1)).isoformat()
    past = account.post(
        "/api/v1/trips", json=details | {"start_date": yesterday, "end_date": yesterday}
    )
    assert past.status_code == 422
    assert past.json()["detail"] == "Departure must be today or later"
    missing = account.post("/api/v1/trips", json=details | {"destination": "Nightly missing"})
    assert missing.status_code == 422
    assert missing.json()["detail"] == "Destination not found"
    assert request(account, "GET", "/trips") == []


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_finish_a_wardrobe_for_a_trip(account):
    hoodie = add_piece(account, "hoodie")
    jeans = add_piece(account, "jeans")
    day = (account.nightly_today + timedelta(days=2)).isoformat()
    details = {"destination": "Paris", "start_date": day, "end_date": day, "occasions": ["casual"]}
    incomplete = account.post("/api/v1/trips", json=details)
    assert incomplete.status_code == 422
    assert incomplete.json()["detail"] == "Not enough clothes for a complete trip"
    assert request(account, "GET", "/trips") == []
    shirt = add_piece(account, "t-shirt")
    trip = request(account, "POST", "/trips", expected=201, json=details)
    try:
        packing = {item["item_id"] for item in trip["packing"]}
        assert packing == {hoodie["id"], jeans["id"], shirt["id"]}
        assert len(trip["days"]) == 1
    finally:
        request(account, "DELETE", f"/trips/{trip['id']}", expected=204)
