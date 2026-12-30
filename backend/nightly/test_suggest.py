from datetime import timedelta

import pytest
from test_journeys import add_piece, make_outfit, request

pytest_plugins = ("test_journeys",)


@pytest.mark.no_ai
@pytest.mark.local_only
def test_plan_change_and_skip(account):
    shirt = add_piece(account, "t-shirt")
    jeans = add_piece(account, "jeans")
    sweater = add_piece(account, "sweater")
    first = make_outfit(account, [shirt, jeans])
    second = make_outfit(account, [sweater, jeans])
    day = (account.nightly_today + timedelta(days=3)).isoformat()
    later = (account.nightly_today + timedelta(days=4)).isoformat()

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
    skipped = request(account, "POST", f"/suggestions/{replacement['id']}/skip")
    assert skipped["status"] == "skipped"
    assert request(account, "GET", "/suggestions", params={"date": day}) == []
    assert [
        card["id"] for card in request(account, "GET", "/suggestions", params={"date": later})
    ] == [later_plan["id"]]
    assert request(account, "GET", f"/outfits/{second['id']}")["id"] == second["id"]


@pytest.mark.no_ai
@pytest.mark.local_only
def test_suggestion_dismiss_and_undo(account):
    shirt = add_piece(account, "t-shirt")
    jeans = add_piece(account, "jeans")
    boots = add_piece(account, "boots")
    day = account.nightly_today.isoformat()
    first = request(
        account,
        "POST",
        "/outfits/suggestions",
        expected=201,
        json={"items": [shirt["id"], jeans["id"]], "occasion": "casual", "scheduled_for": day},
    )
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
    cards = request(account, "GET", "/suggestions", params={"date": day})
    first_card = next(card for card in cards if card["outfit_id"] == first["id"])
    assert {card["outfit_id"] for card in cards} == {first["id"], second["id"]}
    dismissed = request(
        account, "POST", f"/suggestions/{first_card['id']}/not-today", json={"comment": "Too warm"}
    )
    assert dismissed["status"] == "not_today"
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
            "items": [shirt["id"], jeans["id"]],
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


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_choose_between_suggested_socks(account):
    shirt = add_piece(account, "t-shirt")
    jeans = add_piece(account, "jeans")
    shoes = add_piece(account, "sneakers")
    socks = [add_piece(account, "socks", label=label) for label in ("white", "grey")]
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
        *(frozenset({shirt["id"], jeans["id"], shoes["id"], pair["id"]}) for pair in socks),
        frozenset({shirt["id"], jeans["id"], shoes["id"]}),
    }
    skipped = request(account, "POST", f"/suggestions/{options[0]['suggestion_id']}/skip")
    assert skipped["status"] == "skipped"
    cards = request(
        account, "GET", "/suggestions", params={"date": account.nightly_today.isoformat()}
    )
    assert {card["id"] for card in cards} == {option["suggestion_id"] for option in options[1:]}
    assert request(account, "GET", f"/outfits/{options[0]['id']}")["status"] == "pending"
    again = request(
        account,
        "POST",
        "/outfits/suggest-options",
        json={"occasion": "casual", "weather_override": {"temperature": 20, "condition": "clear"}},
    )
    assert {option["id"] for option in again} == {options[0]["id"]}
    assert {option["suggestion_id"] for option in again}.isdisjoint(
        {option["suggestion_id"] for option in options}
    )


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_plan_trip_and_check_calendar(account):
    shirts = [add_piece(account, "t-shirt", label=f"trip-{index}") for index in range(4)]
    dirty_shirt = add_piece(account, "t-shirt", label="trip-dirty")
    request(account, "POST", f"/items/{dirty_shirt['id']}/in-the-wash")
    jeans = add_piece(account, "jeans", interval=6)
    jacket = add_piece(account, "jacket", interval=999)
    start = (account.nightly_today + timedelta(days=2)).isoformat()
    end = (account.nightly_today + timedelta(days=5)).isoformat()
    trip = request(
        account,
        "POST",
        "/trips",
        expected=201,
        json={
            "destination": "Paris",
            "start_date": start,
            "end_date": end,
            "occasions": ["casual", "work"],
        },
    )
    try:
        assert trip["destination"] == "Paris"
        assert [day["date"] for day in trip["days"]] == [
            (account.nightly_today + timedelta(days=offset)).isoformat() for offset in range(2, 6)
        ]
        assert all(day["outfit_id"] and day["suggestion_id"] for day in trip["days"])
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
        assert all(card["outfit"]["weather"]["temperature"] == 18 for card in calendar)
        assert [card["suggested_for"] for card in calendar] == [day["date"] for day in trip["days"]]
        proposed = [{piece["item_id"] for piece in card["proposed_items"]} for card in calendar]
        assert all(
            len(pieces) == 3 and {jeans["id"], jacket["id"]} <= pieces for pieces in proposed
        )
        assert {next(iter(pieces - {jeans["id"], jacket["id"]})) for pieces in proposed} == {
            shirt["id"] for shirt in shirts
        }
    finally:
        request(account, "DELETE", f"/trips/{trip['id']}", expected=204)
    assert request(account, "GET", "/trips") == []
    assert (
        request(account, "GET", "/suggestions", params={"date_from": start, "date_to": end}) == []
    )
