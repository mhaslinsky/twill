import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from threading import Barrier, Event
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest
from conftest import HANG_CEILING
from PIL import Image, ImageDraw


def request(client, method, path, expected=200, **kwargs):
    response = client.request(method, f"/api/v1{path}", **kwargs)
    assert response.status_code == expected, response.text
    return response.json() if response.content else None


@contextmanager
def new_account(server, identifier):
    email = f"nightly-{identifier}@example.com"
    with httpx.Client(base_url=server, timeout=30, trust_env=False) as client:
        client.nightly_today = datetime.now(UTC).date()
        response = client.post(
            "/api/v1/auth/sync",
            json={
                "external_id": f"nightly-{identifier}",
                "email": email,
                "display_name": "Nightly journey",
            },
        )
        if response.status_code != 200:
            pytest.fail(
                f"Could not sign in to nightly account {identifier} (HTTP {response.status_code})"
            )
        user = response.json()
        assert user["email"] == email
        client.headers["Authorization"] = f"Bearer {user['access_token']}"
        try:
            clear_account(client)
            yield client
        finally:
            clear_account(client)


def clear_account(client):
    for path, key, filters in (
        ("/outfits", "outfits", {}),
        ("/items", "items", {"is_archived": "false"}),
        ("/items", "items", {"is_archived": "true"}),
    ):
        while True:
            page = request(client, "GET", path, params=filters)
            rows = page[key]
            if not rows:
                assert page["total"] == 0, page
                break
            for row in rows:
                params = {"undo_wears": "true"} if key == "outfits" else {}
                request(client, "DELETE", f"{path}/{row['id']}", expected=204, params=params)
    assert request(client, "GET", "/wears")["total"] == 0
    for purchase_state in ("considering", "passed"):
        for purchase in request(client, "GET", "/considering", params={"state": purchase_state}):
            request(client, "DELETE", f"/items/{purchase['item']['id']}", expected=204)
    request(client, "POST", "/users/me/preferences/reset")


@pytest.fixture
def account(server, request):
    with new_account(server, request.node.name.removeprefix("test_")) as client:
        yield client


def add_piece(client, item_type, *, label=None, interval=1, quantity=1):
    image = BytesIO()
    digest = sha256(f"{item_type}-{label}".encode()).digest()
    picture = Image.new("RGB", (64, 64), "white")
    drawing = ImageDraw.Draw(picture)
    for index, value in enumerate(digest[:16]):
        column, row = index % 4, index // 4
        drawing.rectangle(
            (column * 16, row * 16, column * 16 + 15, row * 16 + 15), fill=(value, value, value)
        )
    picture.save(image, format="JPEG")
    piece = request(
        client,
        "POST",
        "/items",
        expected=201,
        data={"type": item_type, "name": f"Nightly {item_type}", "skip_ai": "true"},
        files={"image": (f"{uuid4().hex}.jpg", image.getvalue(), "image/jpeg")},
    )
    return request(
        client,
        "PATCH",
        f"/items/{piece['id']}",
        json={"wash_interval": interval, "quantity": quantity},
    )


def make_outfit(client, pieces):
    return request(
        client,
        "POST",
        "/outfits/studio",
        expected=201,
        json={"items": [piece["id"] for piece in pieces], "occasion": "casual"},
    )


def create_outfit(client):
    pieces = [add_piece(client, item_type) for item_type in ("t-shirt", "jeans")]
    outfit = make_outfit(client, pieces)
    return pieces, outfit


def day_before(client, days):
    return (client.nightly_today - timedelta(days=days)).isoformat()


def wear(client, outfit, day, **extra):
    return request(client, "POST", f"/outfits/{outfit['id']}/wore", json={"date": day, **extra})


def state(client, piece):
    return request(client, "GET", f"/items/{piece['id']}")


@pytest.mark.no_ai
def test_wear_and_undo(account):
    standalone = add_piece(account, "hat")
    assert request(account, "GET", f"/items/{standalone['id']}/history") == []
    empty = request(account, "GET", "/outfits", params={"item_id": standalone["id"]})
    assert empty["outfits"] == [] and empty["total"] == 0
    pieces, outfit = create_outfit(account)
    day = day_before(account, 1)
    worn = request(account, "POST", f"/outfits/{outfit['id']}/wore", json={"date": day})
    assert worn["already_logged"] is False
    wears = request(account, "GET", "/wears")
    assert wears["total"] == 1
    assert wears["wears"][0]["local_date"] == day
    assert wears["wears"][0]["outfit"]["id"] == outfit["id"]
    assert request(account, "GET", "/outfits")["total"] == 1
    for piece in pieces:
        seen = state(account, piece)
        assert seen["wear_count"] == 1
        assert seen["wears_since_wash"] == 1
        assert seen["needs_wash"] is True
        assert len(request(account, "GET", f"/items/{piece['id']}/history")) == 1
    again = request(account, "POST", f"/outfits/{outfit['id']}/wore", json={"date": day})
    assert again["already_logged"] is True
    assert request(account, "GET", "/wears")["total"] == 1
    request(account, "POST", f"/wears/{worn['wear_id']}/undo", json={})
    assert request(account, "GET", "/wears")["total"] == 0
    for piece in pieces:
        seen = state(account, piece)
        assert seen["wear_count"] == 0
        assert seen["wears_since_wash"] == 0
        assert seen["needs_wash"] is False
        assert request(account, "GET", f"/items/{piece['id']}/history") == []
    built = request(
        account,
        "POST",
        "/outfits/studio",
        expected=201,
        json={"items": [piece["id"] for piece in pieces], "occasion": "casual", "mark_worn": True},
    )
    assert built["id"] == outfit["id"]
    assert request(account, "GET", "/wears")["total"] == 1
    request(account, "PUT", f"/outfits/{outfit['id']}/rating", json={"rating": 4})
    undone = request(account, "POST", f"/outfits/{outfit['id']}/undo-wear", json={})
    assert undone["status"] == "pending"
    assert request(account, "GET", f"/outfits/{outfit['id']}")["feedback"]["rating"] == 4
    for suffix, body in (("undo-wear", {}), ("feedback", {"comfort_rating": 4})):
        response = account.post(f"/api/v1/outfits/{outfit['id']}/{suffix}", json=body)
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["error_code"] == "NOT_WORN"
    replacement = wear(account, outfit, day_before(account, 0))
    assert replacement["already_logged"] is False


@pytest.mark.local_only
def test_standalone_piece_wear(server):
    identifier = uuid4().hex
    with httpx.Client(base_url=server, timeout=30, trust_env=False) as client:
        user = request(
            client,
            "POST",
            "/auth/sync",
            json={
                "external_id": f"nightly-standalone-{identifier}",
                "email": f"nightly-standalone-{identifier}@example.com",
                "display_name": "Nightly journey",
            },
        )
        client.headers["Authorization"] = f"Bearer {user['access_token']}"
        piece = add_piece(client, "hat")
        # The zone whose date differs from UTC's right now, so a server date can't pass as the person's.
        zone = "Etc/GMT+12" if datetime.now(UTC).hour < 12 else "Pacific/Kiritimati"
        request(client, "PATCH", "/users/me", json={"timezone": zone})
        request(client, "POST", f"/items/{piece['id']}/wear", json={})
        day = datetime.now(ZoneInfo(zone)).date().isoformat()
        history = request(client, "GET", f"/items/{piece['id']}/history")
        assert len(history) == 1 and history[0]["worn_at"] == day
        assert "outfit" not in history[0]
        assert request(client, "GET", "/wears")["total"] == 0
        assert state(client, piece)["wear_count"] == 1
        _, outfit = create_outfit(client)
        for days in (1, 2):
            worn_on = (datetime.fromisoformat(day).date() - timedelta(days=days)).isoformat()
            wear(client, outfit, worn_on)
        assert state(client, piece)["wear_count"] == 1
        assert request(client, "GET", "/analytics")["wardrobe"]["total_wears"] == 2


@pytest.mark.no_ai
def test_wash_still_clean_and_undo(account):
    pieces, outfit = create_outfit(account)
    request(account, "PATCH", f"/items/{pieces[0]['id']}", json={"quantity": 3})
    day = day_before(account, 1)
    worn = request(account, "POST", f"/outfits/{outfit['id']}/wore", json={"date": day})
    shirt, jeans = pieces
    washed = request(account, "POST", f"/items/{shirt['id']}/wash", json={})
    assert washed["wear_count"] == 1
    assert washed["clean_count"] == 3
    clean = request(account, "POST", f"/items/{jeans['id']}/still-clean")
    assert clean["wear_count"] == 1
    assert clean["wears_since_wash"] == 1
    assert clean["needs_wash"] is False
    seen = state(account, jeans)
    assert (seen["wear_count"], seen["wears_since_wash"], seen["needs_wash"]) == (1, 1, False)
    assert len(request(account, "GET", f"/items/{shirt['id']}/wash-history")) == 1
    assert request(account, "GET", f"/items/{jeans['id']}/wash-history") == []
    conflict = account.post(f"/api/v1/wears/{worn['wear_id']}/undo", json={})
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"]["error_code"] == "WASH_SINCE_WEAR"
    request(
        account,
        "POST",
        f"/wears/{worn['wear_id']}/undo",
        json={"washed_item_ids": [shirt["id"]]},
    )
    assert request(account, "GET", "/wears")["total"] == 0
    for piece in pieces:
        seen = state(account, piece)
        assert seen["wear_count"] == 0
        assert seen["wears_since_wash"] == 0
        assert seen["needs_wash"] is False
    assert len(request(account, "GET", f"/items/{shirt['id']}/wash-history")) == 1


@pytest.mark.no_ai
def test_copies_and_selected_laundry(account):
    shirt = add_piece(account, "t-shirt", quantity=3, interval=2)
    jeans = add_piece(account, "jeans", interval=2)
    sweater = add_piece(account, "sweater")
    sneakers = add_piece(account, "sneakers", interval=2)
    assert request(account, "GET", f"/items/{shirt['id']}/history") == []
    clean_outfit = request(
        account,
        "POST",
        "/outfits/studio",
        expected=201,
        json={"items": [jeans["id"], sneakers["id"]], "occasion": "casual", "mark_worn": True},
    )
    assert state(account, sneakers)["wears_since_wash"] == 1
    outfit = make_outfit(account, [shirt])
    listed = request(
        account, "GET", "/outfits", params={"item_id": shirt["id"], "owned_only": "true"}
    )
    assert [entry["id"] for entry in listed["outfits"]] == [outfit["id"]]
    for index, remaining in enumerate((3, 2), start=1):
        logged = wear(account, outfit, day_before(account, 5 - index))
        seen = state(account, shirt)
        assert seen["wear_count"] == index
        assert seen["clean_count"] == remaining
        assert seen["needs_wash"] is (remaining == 0)
        if index == 2:
            assert seen["wears_since_wash"] == 0
            assert {shirt["id"]} == {
                item["id"]
                for item in request(account, "GET", "/items", params={"in_wash": "true"})["items"]
            }
            worn = request(account, "GET", "/items", params={"worn_since_wash": "true"})["items"]
            assert [item["id"] for item in worn] == [jeans["id"]]
            assert request(account, "GET", "/items", params={"needs_wash": "true"})["items"] == []
    request(account, "POST", f"/wears/{logged['wear_id']}/undo", json={})
    seen = state(account, shirt)
    assert (seen["clean_count"], seen["wears_since_wash"], seen["wear_count"]) == (3, 1, 1)
    wear(account, outfit, day_before(account, 3))
    request(account, "PATCH", f"/items/{shirt['id']}", json={"wash_interval": 1})
    wear(account, outfit, day_before(account, 2))
    assert state(account, shirt)["clean_count"] == 1
    wear(account, outfit, day_before(account, 1))
    assert state(account, shirt)["clean_count"] == 0
    assert state(account, jeans)["needs_wash"] is False
    assert (
        request(account, "GET", "/outfits", params={"page_size": 1})["outfits"][0]["id"]
        == outfit["id"]
    )
    ready = request(account, "GET", "/outfits", params={"ready_to_wear": "true", "page_size": 1})
    assert ready["total"] == 1
    assert ready["outfits"][0]["id"] == clean_outfit["id"]
    request(account, "POST", f"/items/{sweater['id']}/in-the-wash")
    marked = request(account, "PATCH", f"/items/{sweater['id']}", json={"quantity": 2})
    assert marked["needs_wash"] is True
    washed = request(
        account, "POST", "/items/laundry-done", json={"item_ids": [shirt["id"], jeans["id"]]}
    )
    assert washed["washed_ids"] == [shirt["id"]]
    assert washed["failed"] == []
    seen = state(account, shirt)
    assert (seen["clean_count"], seen["wears_since_wash"], seen["wear_count"]) == (3, 0, 4)
    assert seen["needs_wash"] is False
    assert request(account, "GET", f"/items/{jeans['id']}/wash-history") == []
    assert state(account, sweater)["needs_wash"] is True
    assert request(account, "GET", "/outfits", params={"ready_to_wear": "true"})["total"] == 2
    assert account.get("/api/v1/outfits", params={"ready_to_wear": "invalid"}).status_code == 422
    marked = state(account, sweater)
    assert (marked["wear_count"], marked["needs_wash"]) == (0, True)
    washed_sweater = request(account, "POST", f"/items/{sweater['id']}/wash", json={})
    assert washed_sweater["needs_wash"] is False
    assert washed_sweater["clean_count"] == 2
    assert account.post(f"/api/v1/items/{sweater['id']}/wash", json={}).status_code == 400
    assert account.post("/api/v1/items/laundry-done", json={"item_ids": []}).status_code == 422
    request(account, "POST", f"/items/{sweater['id']}/in-the-wash")
    retyped = request(account, "PATCH", f"/items/{sweater['id']}", json={"type": "glasses"})
    assert (retyped["needs_wash"], retyped["clean_count"]) == (False, 2)
    assert retyped["last_washed_at"] == washed_sweater["last_washed_at"]


@pytest.mark.no_ai
def test_wash_settings_and_never_washed_pieces(account):
    preferences = request(
        account,
        "PATCH",
        "/users/me/preferences",
        json={"wash_intervals": {"t-shirt": 999, "jeans": 2}},
    )
    assert preferences["wash_intervals"] == {"t-shirt": 999, "jeans": 2}
    shirt = add_piece(account, "t-shirt", interval=None)
    jeans = add_piece(account, "jeans", interval=1)
    glasses = add_piece(account, "glasses", interval=None)
    robe = add_piece(account, "robe", interval=None)
    assert state(account, shirt)["effective_wash_interval"] == 999
    assert state(account, jeans)["effective_wash_interval"] == 1
    outfit = make_outfit(account, [shirt, jeans, glasses, robe])
    first = wear(account, outfit, day_before(account, 3))
    assert state(account, shirt)["needs_wash"] is False
    assert state(account, jeans)["needs_wash"] is True
    assert state(account, glasses)["needs_wash"] is False
    assert state(account, glasses)["wears_since_wash"] == 0
    assert state(account, robe)["effective_wash_interval"] == 3
    assert state(account, robe)["needs_wash"] is False
    assert account.post(f"/api/v1/items/{glasses['id']}/wash", json={}).status_code == 422
    assert account.post(f"/api/v1/items/{glasses['id']}/in-the-wash").status_code == 422
    changed = request(account, "PATCH", f"/items/{jeans['id']}", json={"wash_interval": None})
    assert changed["effective_wash_interval"] == 2
    request(
        account, "POST", f"/items/{jeans['id']}/wash", json={"washed_at": day_before(account, 3)}
    )
    wear(account, outfit, day_before(account, 2))
    wear(account, outfit, day_before(account, 1))
    assert state(account, robe)["needs_wash"] is True
    assert request(account, "POST", f"/items/{robe['id']}/wash", json={})["wear_count"] == 3
    assert state(account, jeans)["needs_wash"] is True
    assert state(account, shirt)["wear_count"] == 3
    request(
        account,
        "POST",
        f"/wears/{first['wear_id']}/undo",
        json={"washed_item_ids": [jeans["id"], robe["id"]]},
    )
    assert state(account, glasses)["wear_count"] == 2
    assert state(account, glasses)["wears_since_wash"] == 0
    assert request(account, "GET", f"/items/{glasses['id']}/wash-history") == []
    request(account, "PATCH", "/users/me/preferences", json={"laundry_modes": {"robe": "manual"}})
    assert request(account, "POST", "/users/me/preferences/reset")["laundry_modes"] == {}


@pytest.mark.no_ai
def test_late_wear_does_not_dirty_a_washed_piece(account):
    shirt = add_piece(account, "t-shirt")
    outfit = make_outfit(account, [shirt])
    wear(account, outfit, day_before(account, 3))
    washed = request(
        account, "POST", f"/items/{shirt['id']}/wash", json={"washed_at": day_before(account, 1)}
    )
    assert washed["last_washed_at"] == day_before(account, 1)
    assert washed["needs_wash"] is False
    wear(account, outfit, day_before(account, 5))
    seen = state(account, shirt)
    assert (seen["wear_count"], seen["wears_since_wash"], seen["needs_wash"]) == (2, 0, False)
    assert seen["last_worn_at"] == day_before(account, 3)
    assert seen["last_washed_at"] == day_before(account, 1)
    assert request(account, "GET", "/outfits")["total"] == 1
    filtered = request(
        account,
        "GET",
        "/wears",
        params={"date_from": day_before(account, 4), "date_to": day_before(account, 2)},
    )
    assert [entry["local_date"] for entry in filtered["wears"]] == [day_before(account, 3)]
    earlier = request(account, "GET", "/wears", params={"before": day_before(account, 3)})
    assert [entry["local_date"] for entry in earlier["wears"]] == [day_before(account, 5)]


@pytest.mark.no_ai
def test_wearing_changed_outfit_and_conflicting_days(account):
    shirt = add_piece(account, "t-shirt")
    jeans = add_piece(account, "jeans")
    boots = add_piece(account, "boots")
    outfit = make_outfit(account, [shirt, jeans])
    other = make_outfit(account, [shirt, boots])
    first = wear(account, outfit, day_before(account, 3))
    assert first["already_logged"] is False
    assert wear(account, outfit, day_before(account, 3))["already_logged"] is True
    conflict = account.post(
        f"/api/v1/outfits/{other['id']}/wore", json={"date": day_before(account, 3)}
    )
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["detail"]["error_code"] == "DAY_LOGGED"
    future = account.post(
        f"/api/v1/outfits/{outfit['id']}/wore", json={"date": day_before(account, -1)}
    )
    assert future.status_code == 422, future.text
    hat = add_piece(account, "hat")
    archived_outfit = make_outfit(account, [hat])
    request(account, "POST", f"/items/{hat['id']}/archive", json={})
    archived_wear = account.post(
        f"/api/v1/outfits/{archived_outfit['id']}/wore", json={"date": day_before(account, 2)}
    )
    assert archived_wear.status_code == 403, archived_wear.text
    assert archived_wear.json()["detail"]["error_code"] == "OUTFIT_ITEM_OWNERSHIP"
    invalid_replacement = account.post(
        f"/api/v1/outfits/{outfit['id']}/wore-instead", json={"items": [str(uuid4())]}
    )
    assert invalid_replacement.status_code == 403, invalid_replacement.text
    assert invalid_replacement.json()["detail"]["error_code"] == "OUTFIT_ITEM_OWNERSHIP"
    missing_replacement = account.post(
        f"/api/v1/outfits/{uuid4()}/wore-instead", json={"items": [shirt["id"]]}
    )
    assert missing_replacement.status_code == 404, missing_replacement.text
    assert missing_replacement.json()["detail"]["error_code"] == "OUTFIT_NOT_FOUND"
    changed = wear(account, outfit, day_before(account, 1), item_ids=[shirt["id"], boots["id"]])
    assert changed["already_logged"] is False
    entries = request(account, "GET", "/wears")["wears"]
    assert len(entries) == 2
    by_date = {entry["local_date"]: entry for entry in entries}
    assert {item["id"] for item in by_date[day_before(account, 3)]["outfit"]["items"]} == {
        shirt["id"],
        jeans["id"],
    }
    assert {item["id"] for item in by_date[day_before(account, 1)]["outfit"]["items"]} == {
        shirt["id"],
        boots["id"],
    }
    assert state(account, shirt)["wear_count"] == 2
    assert state(account, jeans)["wear_count"] == state(account, boots)["wear_count"] == 1
    replacement = request(
        account,
        "POST",
        f"/outfits/{outfit['id']}/wore-instead",
        json={
            "items": [shirt["id"], boots["id"]],
            "rating": 4,
            "comment": "Comfortable",
            "scheduled_for": day_before(account, 0),
        },
    )
    assert replacement["id"] == other["id"]
    assert request(account, "GET", f"/outfits/{other['id']}")["feedback"]["rating"] == 4
    request(
        account,
        "POST",
        f"/outfits/{replacement['id']}/feedback",
        json={"wear_id": replacement["wear_id"], "comfort_rating": 4},
    )
    entry = request(
        account,
        "GET",
        "/wears",
        params={"date_from": day_before(account, 0), "date_to": day_before(account, 0)},
    )["wears"][0]
    assert entry["outfit"]["feedback"]["rating"] == 4
    assert entry["outfit"]["feedback"]["comment"] == "Comfortable"
    feedback = request(
        account,
        "GET",
        f"/outfits/{replacement['id']}/feedback",
        params={"wear_id": replacement["wear_id"]},
    )
    assert feedback["comfort_rating"] == 4


@pytest.mark.no_ai
def test_undo_after_wash_and_delete_worn_outfit(account):
    request(
        account, "PATCH", "/users/me/preferences", json={"laundry_modes": {"t-shirt": "manual"}}
    )
    shirt = add_piece(account, "t-shirt")
    outfit = make_outfit(account, [shirt])
    earlier = wear(account, outfit, day_before(account, 3))
    wear(account, outfit, day_before(account, 1))
    seen = state(account, shirt)
    assert (seen["needs_wash"], seen["wears_since_wash"]) == (False, 2)
    request(account, "POST", f"/items/{shirt['id']}/in-the-wash")
    request(account, "POST", f"/items/{shirt['id']}/wash", json={})
    assert len(request(account, "GET", f"/items/{shirt['id']}/wash-history")) == 1
    request(account, "POST", f"/wears/{earlier['wear_id']}/undo", json={"washed_item_ids": []})
    seen = state(account, shirt)
    assert seen["wear_count"] == 1
    assert seen["needs_wash"] is True
    assert seen["last_washed_at"] is None
    assert request(account, "GET", f"/items/{shirt['id']}/wash-history") == []
    assert request(account, "GET", "/wears")["total"] == 1
    refused = account.delete(f"/api/v1/outfits/{outfit['id']}")
    assert refused.status_code == 409, refused.text
    request(
        account, "DELETE", f"/outfits/{outfit['id']}", expected=204, params={"undo_wears": "true"}
    )
    assert account.get(f"/api/v1/outfits/{outfit['id']}").status_code == 404
    assert request(account, "GET", "/wears")["total"] == 0
    assert state(account, shirt)["wear_count"] == 0
    assert request(account, "GET", f"/items/{shirt['id']}/history") == []
    second_shirt = add_piece(account, "t-shirt", label="second")
    first_outfit = make_outfit(account, [shirt])
    both_outfit = make_outfit(account, [shirt, second_shirt])
    second_outfit = make_outfit(account, [second_shirt])
    request(account, "PATCH", "/users/me/preferences", json={"laundry_modes": {"t-shirt": "count"}})
    first_again = wear(account, first_outfit, day_before(account, 5))
    request(account, "POST", f"/items/{shirt['id']}/in-the-wash")
    request(account, "POST", f"/wears/{first_again['wear_id']}/undo", json={})
    marked = state(account, shirt)
    assert (marked["clean_count"], marked["needs_wash"]) == (0, True)
    wear(account, first_outfit, day_before(account, 5))
    assert state(account, shirt)["needs_wash"] is True
    request(
        account, "PATCH", "/users/me/preferences", json={"laundry_modes": {"t-shirt": "manual"}}
    )
    wear(account, both_outfit, day_before(account, 4))
    assert state(account, shirt)["needs_wash"] is True
    assert state(account, second_shirt)["needs_wash"] is False
    request(account, "PATCH", "/users/me/preferences", json={"laundry_modes": {"t-shirt": "count"}})
    assert state(account, second_shirt)["needs_wash"] is False
    wear(account, second_outfit, day_before(account, 3))
    assert state(account, second_shirt)["needs_wash"] is True


@pytest.mark.no_ai
def test_another_account_cannot_change_your_wear_or_laundry(account, server):
    with new_account(server, "privacy-owner") as owner:
        shirt = add_piece(owner, "t-shirt")
        outfit = make_outfit(owner, [shirt])
        logged = wear(owner, outfit, day_before(account, 1))
        assert account.get(f"/api/v1/items/{shirt['id']}").status_code == 404
        assert account.post(f"/api/v1/items/{shirt['id']}/in-the-wash").status_code == 404
        assert (
            account.post(
                f"/api/v1/outfits/{outfit['id']}/wore", json={"date": day_before(account, 2)}
            ).status_code
            == 404
        )
        assert account.post(f"/api/v1/wears/{logged['wear_id']}/undo", json={}).status_code == 404
        assert account.post(f"/api/v1/items/{uuid4()}/in-the-wash").status_code == 404
        assert account.post("/api/v1/items/not-a-uuid/in-the-wash").status_code == 422
        missing = account.post(
            f"/api/v1/outfits/{uuid4()}/wore", json={"date": day_before(account, 2)}
        )
        assert missing.status_code == 404
        assert missing.json()["detail"]["error_code"] == "OUTFIT_NOT_FOUND"
        assert request(account, "GET", "/wears")["total"] == 0
        assert request(owner, "GET", "/wears")["total"] == 1
        assert state(owner, shirt)["wear_count"] == 1


@pytest.mark.requires_ai
@pytest.mark.local_only
def test_suggestion_wear_swap_and_undo(account, ha_headers, notification_stub):
    shirt = add_piece(account, "t-shirt")
    jeans = add_piece(account, "jeans")
    boots = add_piece(account, "boots")
    sneakers = add_piece(account, "sneakers")
    white_socks = add_piece(account, "socks", label="white", quantity=2)
    grey_socks = add_piece(account, "socks", label="grey")
    day = day_before(account, 0)
    first_plan_outfit = make_outfit(account, [shirt, jeans])
    second_plan_outfit = make_outfit(account, [shirt, boots])
    processing = add_piece(account, "hat")
    httpx.post(f"{notification_stub}/hold", timeout=30, trust_env=False).raise_for_status()
    try:
        request(account, "POST", f"/items/{processing['id']}/analyze")
        assert request(account, "GET", f"/items/{processing['id']}")["status"] == "processing"
        refused = account.post(
            "/api/v1/outfits/try", json={"items": [shirt["id"], processing["id"]]}
        )
        assert refused.status_code in (403, 422), refused.text
    finally:
        httpx.post(f"{notification_stub}/release", timeout=30, trust_env=False).raise_for_status()
    deadline = time.monotonic() + HANG_CEILING
    while time.monotonic() < deadline:
        current = request(account, "GET", f"/items/{processing['id']}")
        if current["status"] == "ready":
            break
        assert current["status"] != "error", current
        Event().wait(0.1)
    else:
        pytest.fail("Clothing analysis did not finish")
    request(account, "DELETE", f"/items/{processing['id']}", expected=204)
    picture = BytesIO()
    Image.new("RGB", (64, 64), "purple").save(picture, format="JPEG")
    purchase = request(
        account,
        "POST",
        "/considering/upload",
        expected=201,
        files={"image": ("considering.jpg", picture.getvalue(), "image/jpeg")},
        data={"metadata": json.dumps({"name": "Nightly considering"})},
    )
    considering_id = purchase["item"]["id"]

    def wait_for_piece(item_id):
        deadline = time.monotonic() + HANG_CEILING
        while time.monotonic() < deadline:
            item = request(account, "GET", f"/considering/{item_id}")["item"]
            if item["status"] == "ready":
                return
            assert item["status"] != "error", item
            Event().wait(0.1)
        pytest.fail("Considering item did not become ready")

    wait_for_piece(considering_id)
    refused = account.post("/api/v1/outfits/try", json={"items": [shirt["id"], considering_id]})
    assert refused.status_code in (403, 422), refused.text
    request(account, "PATCH", f"/items/{considering_id}", json={"type": "belt"})
    preview = request(
        account,
        "POST",
        f"/considering/{considering_id}/outfits",
        expected=201,
        json={"companion_ids": [shirt["id"]]},
    )
    plain = request(account, "GET", "/outfits", params={"item_id": shirt["id"]})
    owned = request(
        account, "GET", "/outfits", params={"item_id": shirt["id"], "owned_only": "true"}
    )
    assert preview["id"] in {entry["id"] for entry in plain["outfits"]}
    assert preview["id"] not in {entry["id"] for entry in owned["outfits"]}
    assert {entry["id"] for entry in owned["outfits"]} == {
        first_plan_outfit["id"],
        second_plan_outfit["id"],
    }
    assert owned["total"] == 2

    base = make_outfit(account, [jeans, boots])
    before = request(account, "GET", "/outfits")["total"]
    second_image = BytesIO()
    patterned = Image.new("RGB", (64, 64), "white")
    ImageDraw.Draw(patterned).rectangle((0, 0, 31, 63), fill="black")
    patterned.save(second_image, format="JPEG")
    second = request(
        account,
        "POST",
        "/considering/upload",
        expected=201,
        files={"image": ("other-belt.jpg", second_image.getvalue(), "image/jpeg")},
        data={"metadata": json.dumps({"name": "Other belt"})},
    )["item"]["id"]
    wait_for_piece(second)
    request(account, "PATCH", f"/items/{second}", json={"type": "belt"})
    belt_previews = [
        request(
            account,
            "POST",
            f"/considering/{item_id}/outfits",
            expected=201,
            json={"companion_ids": [jeans["id"], boots["id"]]},
        )
        for item_id in (considering_id, considering_id, second)
    ]
    assert belt_previews[0]["id"] == belt_previews[1]["id"] != belt_previews[2]["id"]
    for look, belt_id in ((belt_previews[0], considering_id), (belt_previews[2], second)):
        assert {piece["id"] for piece in look["items"]} == {jeans["id"], boots["id"], belt_id}
    assert request(account, "GET", "/outfits")["total"] == before + 2
    for look in (belt_previews[0], belt_previews[2], base):
        request(account, "DELETE", f"/outfits/{look['id']}", expected=204)
    request(account, "DELETE", f"/items/{second}", expected=204)

    ready = request(account, "GET", "/outfits", params={"ready_to_wear": "true"})
    assert preview["id"] not in {entry["id"] for entry in ready["outfits"]}
    assert first_plan_outfit["id"] in {entry["id"] for entry in ready["outfits"]}
    request(account, "PATCH", f"/items/{considering_id}", json={"type": "shirt"})
    yesterday = day_before(account, 1)
    for shelf_state in ("considering", "passed"):
        if shelf_state == "passed":
            request(
                account, "POST", f"/considering/{considering_id}/passed", json={"reason": "fit"}
            )
        shelf_option = request(
            account,
            "POST",
            "/outfits/suggestions",
            expected=201,
            json={"items": [considering_id], "occasion": "casual", "scheduled_for": yesterday},
        )
        assert shelf_option["id"]
        assert (
            request(
                account,
                "POST",
                "/outfits/suggest-options",
                json={"date": yesterday, "occasion": "casual"},
            )
            == []
        )
    request(account, "DELETE", f"/outfits/{preview['id']}", expected=204)
    request(account, "DELETE", f"/items/{considering_id}", expected=204)
    offered = request(
        account,
        "POST",
        "/outfits/suggestions",
        expected=201,
        json={"items": [shirt["id"], jeans["id"]], "occasion": "casual", "scheduled_for": day},
    )
    assert offered["id"] == first_plan_outfit["id"]
    offered_card = request(account, "GET", "/suggestions", params={"date": day})[0]
    first_plan = request(
        account,
        "POST",
        "/suggestions/plan",
        expected=201,
        json={"outfit_id": first_plan_outfit["id"], "date": day},
    )
    request(
        account,
        "POST",
        "/suggestions/plan",
        expected=201,
        json={"outfit_id": second_plan_outfit["id"], "date": day},
    )
    planned_wear = request(account, "POST", f"/suggestions/{first_plan['id']}/wear", json={})
    assert request(account, "GET", "/suggestions", params={"date": day}) == []
    all_cards = request(account, "GET", "/suggestions", params={"date_from": day, "date_to": day})
    assert (
        next(card for card in all_cards if card["id"] == offered_card["id"])["status"] == "skipped"
    )
    request(account, "POST", f"/wears/{planned_wear['wear_id']}/undo", json={})
    plans = request(account, "GET", "/suggestions", params={"date": day})
    assert [plan["id"] for plan in plans] == [first_plan["id"]]
    planned_wear = wear(account, first_plan_outfit, day)
    request(account, "POST", f"/wears/{planned_wear['wear_id']}/undo", json={})
    plans = request(account, "GET", "/suggestions", params={"date": day})
    assert [plan["id"] for plan in plans] == [first_plan["id"]]
    request(account, "DELETE", f"/outfits/{first_plan_outfit['id']}", expected=204)
    request(account, "DELETE", f"/outfits/{second_plan_outfit['id']}", expected=204)
    built = []
    for worn_on in (day_before(account, 1), day):
        built.append(
            request(
                account,
                "POST",
                "/outfits/studio",
                expected=201,
                json={
                    "items": [shirt["id"], jeans["id"]],
                    "occasion": "casual",
                    "mark_worn": True,
                    "scheduled_for": worn_on,
                },
            )
        )
    assert built[0]["id"] == built[1]["id"]
    assert request(account, "GET", "/wears")["total"] == 2
    request(
        account, "DELETE", f"/outfits/{built[0]['id']}", expected=204, params={"undo_wears": "true"}
    )
    suggestions = []
    for pieces in ([shirt, jeans, sneakers, white_socks], [shirt, jeans, boots]):
        outfit = request(
            account,
            "POST",
            "/outfits/suggestions",
            expected=201,
            json={
                "items": [piece["id"] for piece in pieces],
                "occasion": "casual",
                "scheduled_for": day,
            },
        )
        suggestions.append(outfit["id"])
    cards = request(account, "GET", "/suggestions", params={"date": day})
    selected = next(card for card in cards if card["outfit_id"] == suggestions[0])
    other = next(card for card in cards if card["outfit_id"] == suggestions[1])
    request(account, "POST", f"/suggestions/{selected['id']}/not-today", json={})
    dismissed = request(account, "GET", "/suggestions", params={"date_from": day, "date_to": day})
    assert next(card for card in dismissed if card["id"] == selected["id"])["status"] == "not_today"
    logged = request(account, "POST", f"/suggestions/{selected['id']}/wear", json={})
    assert logged["suggestion"]["status"] == "worn"
    assert logged["outfit_id"] == suggestions[0]
    entry = request(account, "GET", "/wears")["wears"][0]
    assert entry["suggestion_id"] == selected["id"]
    assert entry["swapped_suggestion_id"] is None
    assert not entry["outfit"]["feedback"]["wore_instead_items"]
    assert entry["outfit"]["is_replacement"] is False
    assert entry["outfit"]["occasion"] == "casual"
    assert {piece["id"] for piece in entry["outfit"]["items"]} == {
        shirt["id"],
        jeans["id"],
        sneakers["id"],
        white_socks["id"],
    }
    request(account, "POST", f"/wears/{logged['wear_id']}/undo", json={})
    cards = request(account, "GET", "/suggestions", params={"date": day})
    assert {card["id"] for card in cards} == {selected["id"], other["id"]}
    swapped = request(
        account,
        "POST",
        f"/suggestions/{selected['id']}/wear",
        json={"item_ids": [shirt["id"], jeans["id"], boots["id"], white_socks["id"]]},
    )
    assert swapped["suggestion"]["status"] == "swapped"
    assert swapped["outfit_id"] == suggestions[1]
    entry = request(account, "GET", "/wears")["wears"][0]
    assert entry["outfit"]["is_replacement"] is True
    assert entry["suggestion_id"] == other["id"]
    assert entry["swapped_suggestion_id"] == selected["id"]
    assert {piece["id"] for piece in entry["outfit"]["items"]} == {
        shirt["id"],
        jeans["id"],
        boots["id"],
        white_socks["id"],
    }
    assert state(account, sneakers)["wear_count"] == 0
    assert state(account, boots)["wear_count"] == 1
    request(account, "POST", f"/wears/{swapped['wear_id']}/undo", json={})
    assert state(account, boots)["wear_count"] == 0
    assert request(account, "GET", "/wears")["total"] == 0

    sock_swap = request(
        account,
        "POST",
        f"/suggestions/{selected['id']}/wear",
        json={"item_ids": [shirt["id"], jeans["id"], sneakers["id"], grey_socks["id"]]},
    )
    assert sock_swap["suggestion"]["status"] == "worn"
    assert sock_swap["outfit_id"] == suggestions[0]
    assert state(account, grey_socks)["wear_count"] == 1
    assert state(account, white_socks)["wear_count"] == 0
    listed = request(account, "GET", "/outfits", params={"item_id": grey_socks["id"]})
    assert [outfit["id"] for outfit in listed["outfits"]] == [suggestions[0]]
    request(account, "POST", f"/wears/{sock_swap['wear_id']}/undo", json={})

    sibling_outfit = request(
        account,
        "POST",
        "/outfits/suggestions",
        expected=201,
        json={
            "items": [shirt["id"], jeans["id"], sneakers["id"], grey_socks["id"]],
            "occasion": "casual",
            "scheduled_for": day,
        },
    )
    assert sibling_outfit["id"] == suggestions[0]
    sibling_cards = request(account, "GET", "/suggestions", params={"date": day})
    sibling = next(
        card
        for card in sibling_cards
        if card["outfit_id"] == suggestions[0] and card["id"] != selected["id"]
    )
    named = request(account, "POST", f"/suggestions/{selected['id']}/wear", json={})
    entry = request(account, "GET", "/wears")["wears"][0]
    assert entry["suggestion_id"] == selected["id"]
    dated_cards = request(account, "GET", "/suggestions", params={"date_from": day, "date_to": day})
    assert next(card for card in dated_cards if card["id"] == sibling["id"])["status"] == "skipped"
    request(account, "POST", f"/wears/{named['wear_id']}/undo", json={})

    request(account, "POST", f"/suggestions/{selected['id']}/never", json={})
    proposal = {
        "items": [shirt["id"], jeans["id"], sneakers["id"], white_socks["id"]],
        "occasion": "casual",
        "scheduled_for": day,
    }
    refused = account.post("/api/v1/outfits/suggestions", json=proposal)
    assert refused.status_code == 409, refused.text
    request(account, "POST", f"/suggestions/{selected['id']}/wear", json={})
    assert request(account, "GET", "/wears")["total"] == 1
    cards = request(account, "GET", "/suggestions", params={"date_from": day, "date_to": day})
    assert {card["status"] for card in cards} == {"worn", "skipped"}
    request(account, "POST", "/outfits/suggestions", expected=201, json=proposal)
    request(account, "POST", f"/items/{shirt['id']}/in-the-wash")
    washed = request(account, "POST", "/items/laundry-done", json={"item_ids": [shirt["id"]]})
    assert washed == {"washed_ids": [shirt["id"]], "failed": []}
    page_wash = state(account, shirt)
    request(account, "POST", f"/items/{boots['id']}/in-the-wash")
    archived = add_piece(account, "jacket")
    request(account, "POST", f"/items/{archived['id']}/in-the-wash")
    request(account, "POST", f"/items/{archived['id']}/archive", json={})
    laundry = request(account, "POST", "/ha/laundry-done", headers=ha_headers, json={})
    assert laundry == {"ok": True, "washed": 2}
    ha_wash = state(account, jeans)
    for field in ("clean_count", "wears_since_wash", "needs_wash", "last_washed_at"):
        assert page_wash[field] == ha_wash[field]
    for piece in (shirt, jeans):
        seen = state(account, piece)
        assert (seen["clean_count"], seen["wears_since_wash"], seen["needs_wash"]) == (1, 0, False)
    assert state(account, white_socks)["clean_count"] == 2
    assert state(account, boots)["needs_wash"] is True
    assert state(account, archived)["needs_wash"] is True

    original = request(account, "GET", "/wears")["wears"][0]
    photo = BytesIO()
    Image.new("RGB", (80, 80), "blue").save(photo, format="JPEG")

    def confirm_photo():
        return request(
            account,
            "POST",
            "/selfie/confirm-photo",
            data={
                "request_id": str(uuid4()),
                "item_ids": json.dumps(
                    [shirt["id"], jeans["id"], sneakers["id"], white_socks["id"]]
                ),
            },
            files={"image": ("selfie.jpg", photo.getvalue(), "image/jpeg")},
        )

    existing = confirm_photo()
    assert existing["wear_id"] == original["wear_id"]
    assert request(account, "GET", "/wears")["total"] == 1
    request(
        account,
        "POST",
        f"/wears/{original['wear_id']}/undo",
        json={"washed_item_ids": [shirt["id"], jeans["id"], white_socks["id"]]},
    )
    photographed = confirm_photo()
    assert photographed["selfie_photo"]
    assert request(account, "GET", "/wears")["wears"][0]["wear_id"] == photographed["wear_id"]
    assert request(account, "GET", "/outfits", params={"is_lookbook": "true"})["total"] == 0
    request(account, "POST", f"/wears/{photographed['wear_id']}/undo", json={})
    confirmed = request(
        account,
        "POST",
        "/selfie/confirm",
        json={"request_id": str(uuid4()), "item_ids": [shirt["id"], jeans["id"]]},
    )
    assert confirmed["wear_id"]
    assert request(account, "GET", "/outfits", params={"is_lookbook": "true"})["total"] == 0


@pytest.mark.no_ai
def test_two_accounts_can_run_journeys_together(server):
    ready = Barrier(2, timeout=30)

    def journey(run):
        with new_account(server, f"parallel-{run.__name__.removeprefix('test_')}") as client:
            ready.wait()
            run(client)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(journey, run)
            for run in (test_wear_and_undo, test_wash_still_clean_and_undo)
        ]
        for future in futures:
            future.result()
