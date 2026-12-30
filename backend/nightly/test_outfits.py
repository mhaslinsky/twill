import time
from io import BytesIO
from threading import Event

import pytest
from conftest import HANG_CEILING_SECONDS
from PIL import Image
from test_journeys import account as account
from test_journeys import add_piece, request


@pytest.mark.local_only
def test_build_and_save_a_look(account):
    shirt = add_piece(account, "t-shirt")
    jeans = add_piece(account, "jeans")
    shoes = add_piece(account, "sneakers")
    socks = add_piece(account, "socks")
    pieces = [shirt["id"], jeans["id"], shoes["id"]]

    tried = request(account, "POST", "/outfits/try", json={"items": pieces})
    assert tried["only_try"] is True
    assert tried["saved"] is False
    outfit_id = tried["outfit"]["id"]
    assert request(account, "GET", "/outfits")["total"] == 0

    saved = request(
        account,
        "POST",
        "/outfits/studio",
        expected=201,
        json={
            "items": pieces,
            "occasion": "casual",
            "name": "Weekend look",
            "season": "spring",
            "formality": "casual",
            "palette": ["green"],
            "notes": "Good for a walk",
        },
    )
    assert saved["id"] == outfit_id
    assert (
        saved["name"],
        saved["season"],
        saved["formality"],
        saved["palette"],
        saved["notes"],
    ) == (
        "Weekend look",
        "spring",
        "casual",
        ["green"],
        "Good for a walk",
    )
    assert {item["id"] for item in saved["items"]} == set(pieces)
    listed = request(account, "GET", "/outfits")
    assert [outfit["id"] for outfit in listed["outfits"]] == [outfit_id]

    changed = request(
        account,
        "POST",
        "/outfits/studio",
        expected=201,
        json={"items": [*pieces, socks["id"]], "occasion": "casual", "name": "With socks"},
    )
    assert changed["id"] == outfit_id
    assert changed["name"] == "With socks"
    assert {item["id"] for item in changed["items"]} == {*pieces, socks["id"]}
    assert request(account, "GET", "/outfits")["total"] == 1


@pytest.mark.local_only
def test_rate_a_look_before_and_after_wearing_it(account):
    shirt = add_piece(account, "t-shirt")
    jeans = add_piece(account, "jeans")
    shoes = add_piece(account, "sneakers")
    outfit = request(
        account,
        "POST",
        "/outfits/studio",
        expected=201,
        json={
            "items": [shoes["id"], jeans["id"], shirt["id"]],
            "occasion": "casual",
            "name": "Afternoon look",
        },
    )
    assert (outfit["source"], outfit["name"], outfit["occasion"], outfit["scheduled_for"]) == (
        "manual",
        "Afternoon look",
        "casual",
        None,
    )
    assert [item["type"] for item in outfit["items"]] == ["t-shirt", "jeans", "sneakers"]
    assert all(outfit[field] is None for field in ("season", "formality", "palette", "notes"))
    outfit_id = outfit["id"]
    rated = request(account, "PUT", f"/outfits/{outfit_id}/rating", json={"rating": 4})
    assert rated["rating"] == 4
    record = request(account, "GET", f"/outfit-records/{outfit_id}")
    assert (record["rating"], bool(record["rated_at"]), record["wears"]) == (4, True, [])

    worn = request(
        account,
        "POST",
        f"/outfits/{outfit_id}/wore",
        json={"date": account.nightly_today.isoformat()},
    )
    feedback = request(
        account,
        "POST",
        f"/outfits/{outfit_id}/feedback",
        json={"wear_id": worn["wear_id"], "rating": 1, "comfort_rating": 3, "comment": "Too warm"},
    )
    assert (feedback["rating"], feedback["comfort_rating"], feedback["comment"]) == (
        1,
        3,
        "Too warm",
    )
    record = request(account, "GET", f"/outfit-records/{outfit_id}")
    assert record["rating"] == 1
    assert record["never_at"] is None
    assert len(record["wears"]) == 1


@pytest.mark.requires_ai
def test_draw_choose_and_remove_a_picture(account):
    shirt = add_piece(account, "t-shirt")
    jeans = add_piece(account, "jeans")
    outfit = request(
        account,
        "POST",
        "/outfits/studio",
        expected=201,
        json={"items": [shirt["id"], jeans["id"]], "occasion": "casual"},
    )
    outfit_id = outfit["id"]
    photo = BytesIO()
    Image.new("RGB", (600, 800), "red").save(photo, format="JPEG")
    request(
        account,
        "PUT",
        "/users/me/preview-photo",
        files={"image": ("reference.jpg", photo.getvalue(), "image/jpeg")},
    )
    preview_path = f"/outfits/{outfit_id}/preview"
    drawn = request(account, "POST", preview_path, json={})
    assert drawn["medium_url"]
    [record] = request(account, "GET", "/outfit-records")["outfits"]
    assert record["card_image_choice"] == "automatic"
    assert record["card_image_url"] == drawn["medium_url"]
    assert record["card_image_drawn"] is True

    request(account, "PATCH", f"/outfits/{outfit_id}/photo-choice", json={"choice": "preview"})
    [record] = request(account, "GET", "/outfit-records")["outfits"]
    assert record["card_image_choice"] == "preview"
    assert record["card_image_url"] == drawn["medium_url"]
    feedback = request(
        account,
        "POST",
        f"{preview_path}/feedback",
        json={"kind": "comment", "note": "Good fit", "preview_created_at": drawn["created_at"]},
    )
    assert feedback["comment"] == "Good fit"
    assert request(account, "GET", preview_path)["comment"] == "Good fit"
    deadline = time.monotonic() + HANG_CEILING_SECONDS
    while time.monotonic() < deadline:
        preferences = request(account, "GET", "/users/me/preferences")["preview_preferences"]
        if "Good fit" in preferences["lines"]:
            break
        assert preferences["learning"]["failed"] is False, preferences
        Event().wait(0.1)
    else:
        pytest.fail("The worker did not learn the picture comment")
    request(account, "DELETE", preview_path, expected=204)
    record = request(account, "GET", f"/outfit-records/{outfit_id}")
    assert record["card_image_choice"] == "automatic"
    assert record["card_image_drawn"] is False
